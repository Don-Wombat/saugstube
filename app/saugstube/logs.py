"""Seite Logs: gruppierte Live-Logs von Saugstube und den Diensten drumherum.

Zwei Arten je Dienst:
- Programm-Log ohne Docker-Socket: Saugstube haelt seine eigenen Meldungen im Speicher (letzte 1000), Radarr/Sonarr
  (/api/v3/log), Prowlarr (/api/v1/log) und SABnzbd (Warnungen) liefern ihre Logs ueber die API.
- Container-Ausgabe (stdout/stderr) ueber den homelab-watchdog: GET /api/logs/<container> mit eigenem Token
  (WATCHDOG_LOGS_TOKEN, Entscheidung 2026-12-04 statt Docker-Socket-Proxy, der die Umgebungsvariablen aller Container
  freigaebe). Nur eine feste Liste (CONTAINERS, im Watchdog nochmals begrenzt), Geheimnisse schwaerzt der Watchdog.
  Der Text ist fremder Inhalt: nur anzeigen (Jinja escaped), nie auswerten.
"""
import collections
import logging
import time
from datetime import datetime, timezone

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from . import arr, db
from .config import settings
from .web import render
from .i18n import tr

router = APIRouter()
LEVELS = {"debug": 10, "trace": 5, "info": 20, "warn": 30, "warning": 30, "error": 40, "fatal": 50, "critical": 50}
_buffer: collections.deque = collections.deque(maxlen=1000)
_cache: dict[str, tuple[float, list[dict]]] = {}


def _quiet_access(record: logging.LogRecord) -> bool:
    """Zugriffszeile weglassen? Ja fuer erfolgreiche GETs (Seitenaufrufe und alles Nachladen), nein fuer Aktionen (POST)
    und Fehler (Status >= 400). uvicorn: args = (client, method, path, http_version, status)."""
    args = record.args if isinstance(record.args, tuple) else ()
    if len(args) >= 5:
        method, status = str(args[1]), args[4]
    else:   # Fallback ueber den Text: '... "GET /x HTTP/1.1" 200'
        msg = record.getMessage()
        method = "GET" if '"GET ' in msg else "?"
        try:
            status = int(msg.rsplit(" ", 1)[-1])
        except ValueError:
            status = 0
    try:
        status = int(status)
    except (TypeError, ValueError):
        status = 0
    return method in ("GET", "HEAD") and 0 < status < 400


class BufferHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001
            msg = str(record.msg)
        if record.name == "uvicorn.access" and _quiet_access(record):
            return   # erfolgreiche GETs (Seiten, Nachladen, Healthcheck) wuerden den Puffer in Minuten fuellen
        if record.exc_info:
            msg += "\n" + logging.Formatter().formatException(record.exc_info).splitlines()[-1]
        _buffer.append({"ts": datetime.fromtimestamp(record.created, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "level": record.levelname.lower(), "logger": record.name, "msg": msg[:2000]})


def install() -> None:
    h = BufferHandler(level=logging.INFO)
    logging.getLogger().addHandler(h)
    for name in ("uvicorn.error", "uvicorn.access"):
        logging.getLogger(name).addHandler(h)


def _norm_arr(rec: dict) -> dict:
    return {"ts": (rec.get("time") or "")[:19] + "Z", "level": (rec.get("level") or "info").lower(), "logger": rec.get("logger") or "",
            "msg": (rec.get("message") or "") + (("\n" + rec["exception"].splitlines()[0]) if rec.get("exception") else "")}


async def _arr_logs(kind: str, version: str) -> list[dict]:
    a = arr.get(kind) if kind in ("movie", "series") else None
    base, key = ((a.base, a.key) if a else (settings.prowlarr_url.rstrip("/"), settings.prowlarr_api_key))
    async with httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=3.0)) as c:
        r = await c.get(f"{base}/api/{version}/log", headers={"X-Api-Key": key},
                        params={"page": 1, "pageSize": 100, "sortKey": "time", "sortDirection": "descending"})
    r.raise_for_status()
    return [_norm_arr(x) for x in (r.json().get("records") or [])]


async def _sab_logs() -> list[dict]:
    async with httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=3.0)) as c:
        r = await c.get(f"{settings.sabnzbd_url.rstrip('/')}/api", params={"mode": "warnings", "output": "json", "apikey": settings.sabnzbd_api_key})
    if not r.is_success:   # nicht raise_for_status: dessen Text enthaelt die URL samt apikey
        raise LogsError(f"SABnzbd: HTTP {r.status_code}")
    out = []
    for w in r.json().get("warnings") or []:
        if isinstance(w, dict):
            ts = datetime.fromtimestamp(w.get("time") or 0, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            out.append({"ts": ts, "level": (w.get("type") or "warning").lower(), "logger": "SABnzbd", "msg": w.get("text") or ""})
        else:
            out.append({"ts": "", "level": "warning", "logger": "SABnzbd", "msg": str(w)})
    return sorted(out, key=lambda x: x["ts"], reverse=True)


class LogsError(RuntimeError):
    pass


async def _container_logs(name: str) -> list[dict]:
    """Container-Ausgabe ueber den Watchdog, neueste zuerst (wie die Programm-Logs)."""
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=3.0)) as c:
            r = await c.get(f"{settings.watchdog_url.rstrip('/')}/api/logs/{name}", params={"lines": 300},
                            headers={"Authorization": f"Bearer {settings.watchdog_logs_token}"})
    except httpx.HTTPError as e:
        raise LogsError(tr("Watchdog nicht erreichbar ({0})", type(e).__name__)) from None
    if r.status_code == 401:
        raise LogsError(tr("Watchdog: Token falsch (WATCHDOG_LOGS_TOKEN muss in beiden .env gleich sein)"))
    if r.status_code == 404:
        raise LogsError(tr("Watchdog: Logs-API aus oder Container nicht freigegeben"))
    if r.status_code == 429:
        raise LogsError(tr("Watchdog: zu viele Fehlversuche, kurz warten"))
    try:
        body = r.json()
    except ValueError:
        body = None
    if r.status_code >= 400:
        msg = (body.get("error") or body.get("detail")) if isinstance(body, dict) else None
        if not isinstance(msg, str):   # FastAPI 422: detail ist eine Liste, keine lesbare Meldung
            msg = None
        raise LogsError(f"Watchdog: {msg[:200] if msg else f'HTTP {r.status_code}'}")
    if not isinstance(body, dict) or not isinstance(body.get("lines") or [], list):
        raise LogsError(tr("Watchdog: unerwartete Antwort"))
    rows = [{"ts": (x.get("ts") or "")[:19] + "Z" if x.get("ts") else "", "level": x.get("level") or "",
             "logger": "", "msg": (x.get("text") or "")[:2000]} for x in (body.get("lines") or []) if isinstance(x, dict)]
    rows.reverse()
    return rows


# Container, deren Ausgabe der Watchdog freigibt (LOGS_CONTAINERS dort); Name = Containername
CONTAINERS = {"saugstube": "Saugstube", "radarr": "Radarr", "sonarr": "Sonarr", "prowlarr": "Prowlarr", "sabnzbd": "SABnzbd",
              "navidrome": "Navidrome", "jellyfin": "Jellyfin", "altmount": "AltMount", "lidarr": "Lidarr"}
ARTEN = {"programm": "Programm-Log", "container": "Container-Ausgabe"}

SOURCES = {   # Programm-Logs: Schluessel -> (Anzeigename, eingerichtet?, Abruf)
    "saugstube": ("Saugstube", lambda: True, None),
    "radarr": ("Radarr", lambda: bool(settings.radarr_api_key), lambda: _arr_logs("movie", "v3")),
    "sonarr": ("Sonarr", lambda: bool(settings.sonarr_api_key), lambda: _arr_logs("series", "v3")),
    "prowlarr": ("Prowlarr", lambda: bool(settings.prowlarr_api_key), lambda: _arr_logs("prowlarr", "v1")),
    "sabnzbd": ("SABnzbd", lambda: bool(settings.sabnzbd_api_key), _sab_logs),
}


def containers_on() -> bool:
    return bool(settings.watchdog_logs_token)


def services() -> list[tuple[str, str]]:
    """Reiter: Dienste mit Programm-Log (eingerichtet) und, mit Watchdog-Token, alle freigegebenen Container."""
    out = [(k, v[0]) for k, v in SOURCES.items() if v[1]()]
    if containers_on():
        out += [(k, v) for k, v in CONTAINERS.items() if k not in dict(out)]
    return out


def arten(src: str) -> list[str]:
    a = []
    if src in SOURCES and SOURCES[src][1]():
        a.append("programm")
    if containers_on() and src in CONTAINERS:
        a.append("container")
    return a


async def entries(src: str, art: str = "programm") -> tuple[list[dict], str | None]:
    if art == "programm" and src == "saugstube":
        return list(reversed(_buffer)), None
    name = SOURCES[src][0] if art == "programm" else CONTAINERS[src]
    key = f"{art}:{src}"
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < 4:
        return hit[1], None
    try:
        rows = await (SOURCES[src][2]() if art == "programm" else _container_logs(src))
    except LogsError as e:
        return (hit[1] if hit else []), str(e)[:200]
    except (httpx.HTTPError, ValueError, KeyError) as e:
        return (hit[1] if hit else []), tr("{0} nicht erreichbar: {1}", name, e)[:200]
    _cache[key] = (time.monotonic(), rows)
    return rows, None


async def _ctx(src: str, level: str, art: str = "") -> dict:
    avail = services()
    if src not in dict(avail):
        src = "saugstube"
    modes = arten(src)
    if art not in modes:
        art = modes[0] if modes else "programm"
    rows, err = await entries(src, art)
    minimum = LEVELS.get(level, 0)
    rows = [r for r in rows if LEVELS.get(r["level"], 20) >= minimum][:300]
    return {"sources": avail, "src": src, "level": level, "rows": rows, "error": err, "stand": db.now_iso(),
            "art": art, "arten": [(a, ARTEN[a]) for a in modes]}


@router.get("/logs", response_class=HTMLResponse)
async def logs_page(request: Request):
    qp = request.query_params
    return render(request, "logs.html", **await _ctx(qp.get("src") or "saugstube", qp.get("level") or "", qp.get("art") or ""))


@router.get("/_logs", response_class=HTMLResponse)
async def logs_partial(request: Request):
    qp = request.query_params
    return render(request, "_logs.html", **await _ctx(qp.get("src") or "saugstube", qp.get("level") or "", qp.get("art") or ""))
