"""Anbindungen an Navidrome, Prowlarr, SABnzbd (alle per Containername im proxy-net) und ihre Verbindungsprüfung."""
import hashlib
import logging
import re
import secrets

import httpx

from . import db, scheduler
from .config import settings
from .i18n import tr

log = logging.getLogger("saugstube.services")
TIMEOUT = httpx.Timeout(15.0, connect=5.0)


class ServiceError(RuntimeError):
    pass


def _check_status(r: httpx.Response, who: str) -> None:
    """Statt raise_for_status: dessen Text enthaelt die volle URL samt apikey/Token und landete so in Meldungen,
    Ereignislog und /api/downloads."""
    if not r.is_success:
        raise ServiceError(f"{who}: HTTP {r.status_code}")


# --- Navidrome (Subsonic-API, Token-Anmeldung; native API nur fuer Playlist-Pfade) -----------
class Navidrome:
    def __init__(self, url: str | None = None, user: str | None = None, password: str | None = None) -> None:
        self.url = (url or settings.navidrome_url).rstrip("/")
        self.user = user if user is not None else settings.navidrome_user
        self.password = password if password is not None else settings.navidrome_password

    @property
    def configured(self) -> bool:
        """Credentials set and Navidrome not switched off by MUSIC_SERVER (jellyfin, plex, none)."""
        return bool(self.user and self.password) and settings.music_server_env in ("", "navidrome")

    def _params(self, **extra) -> dict:
        salt = secrets.token_hex(6)
        return {"u": self.user, "t": hashlib.md5((self.password + salt).encode()).hexdigest(), "s": salt,
                "v": "1.16.1", "c": "saugstube", "f": "json", **extra}

    async def call(self, method: str, **params) -> dict:
        async with httpx.AsyncClient(timeout=TIMEOUT) as c:
            r = await c.get(f"{self.url}/rest/{method}", params=self._params(**params))
        _check_status(r, f"Navidrome {method}")
        body = r.json().get("subsonic-response", {})
        if body.get("status") != "ok":
            raise ServiceError(f"Navidrome {method}: {body.get('error', {}).get('message', tr('Fehler'))}")
        return body

    async def ping(self) -> str:
        body = await self.call("ping")
        return body.get("serverVersion") or body.get("version") or "?"

    async def start_scan(self, full: bool = False) -> None:
        await self.call("startScan", fullScan="true" if full else "false")

    async def _native(self, client: httpx.AsyncClient) -> dict:
        r = await client.post(f"{self.url}/auth/login", json={"username": self.user, "password": self.password})
        r.raise_for_status()
        return {"x-nd-authorization": f"Bearer {r.json()['token']}"}

    async def native_playlists(self) -> list[dict]:
        """Playlists mit Dateipfad (.m3u/.nsp) ueber die native API; die Subsonic-API kennt den Pfad nicht."""
        async with httpx.AsyncClient(timeout=TIMEOUT) as c:
            h = await self._native(c)
            r = await c.get(f"{self.url}/api/playlist", params={"_start": 0, "_end": 1000}, headers=h)
            r.raise_for_status()
            return r.json()

    async def find_song(self, relpath: str, title: str) -> dict | None:
        """Song zu einer Datei (Pfad relativ zum Musikordner): search3 nach dem Titel, dann den echten Pfad ueber die
        native API pruefen (die Subsonic-API meldet je nach Einstellung einen erfundenen Pfad "Kuenstler/Album/NN - Titel").
        Ergebnis: Subsonic-Song (id, starred, userRating) oder None."""
        q = " ".join(re.findall(r"[^\W_]+", title or ""))[:100]
        if not q:
            return None
        body = await self.call("search3", query=q, songCount=50, artistCount=0, albumCount=0)
        songs = (body.get("searchResult3") or {}).get("song") or []
        want = relpath.strip("/")

        def same(path: str | None) -> bool:
            path = (path or "").replace("\\", "/")
            return path == want or path.endswith("/" + want)
        for song in songs:
            if same(song.get("path")):
                return song
        if not songs:
            return None
        async with httpx.AsyncClient(timeout=TIMEOUT) as c:
            h = await self._native(c)
            for song in songs[:20]:
                r = await c.get(f"{self.url}/api/song/{song['id']}", headers=h)
                if r.status_code == 200 and same(r.json().get("path")):
                    return song
        return None

    async def star(self, song_id: str) -> None:
        await self.call("star", id=song_id)

    async def set_rating(self, song_id: str, rating: int) -> None:
        await self.call("setRating", id=song_id, rating=str(rating))

    async def delete_playlist(self, playlist_id: str) -> None:
        async with httpx.AsyncClient(timeout=TIMEOUT) as c:
            h = await self._native(c)
            r = await c.delete(f"{self.url}/api/playlist/{playlist_id}", headers=h)
            if r.status_code >= 400:
                raise ServiceError(tr("Navidrome: Playlist nicht gelöscht (HTTP {0}, Besitzer oder Admin nötig)", r.status_code))


navidrome = Navidrome()


# --- Prowlarr (Suche in den Usenet-Indexern) --------------------------------------------------------
MUSIC_CATEGORIES = (3000, 3010, 3040)   # Audio, MP3, Lossless


async def prowlarr_search(query: str, categories=MUSIC_CATEGORIES, limit: int = 100) -> list[dict]:
    """Nur Usenet-Treffer (Download ueber SABnzbd). Felder: guid, title, size, indexer, publishDate, downloadUrl, grabs.
    categories leer/None: alle Kategorien (Bereich Usenet)."""
    if not settings.prowlarr_api_key:
        raise ServiceError(tr("PROWLARR_API_KEY fehlt"))
    params = [("query", query), ("type", "search"), ("limit", str(limit))] + [("categories", str(c)) for c in categories or ()]
    async with httpx.AsyncClient(timeout=httpx.Timeout(90.0, connect=5.0)) as c:
        r = await c.get(f"{settings.prowlarr_url.rstrip('/')}/api/v1/search", params=params, headers={"X-Api-Key": settings.prowlarr_api_key})
    r.raise_for_status()
    out = []
    for x in r.json():
        if x.get("protocol") != "usenet" or not x.get("downloadUrl"):
            continue
        out.append({k: x.get(k) for k in ("guid", "title", "size", "indexer", "publishDate", "downloadUrl", "grabs", "categories")})
    return out


_blocked_cache: tuple[float, dict] | None = None
BLOCKED_TTL = 60.0


async def prowlarr_blocked() -> dict | None:
    """Welche aktiven Usenet-Indexer liefern gerade nichts? Prowlarr ueberspringt Indexer mit erreichtem Abfragelimit
    (Einstellung "Query Limit") und nach Fehlern pausierte Indexer stillschweigend; die Suche antwortet dann leer, als gaebe
    es keine Treffer. Ergebnis {"total": n, "blocked": [Name (Grund), ...]}; None = nicht pruefbar (z. B. Prowlarr weg).
    Hoechstens einmal je BLOCKED_TTL Sekunden gefragt."""
    global _blocked_cache
    import time
    from datetime import datetime, timedelta, timezone
    now = time.monotonic()
    if _blocked_cache and _blocked_cache[0] > now:
        return _blocked_cache[1]
    base, h = settings.prowlarr_url.rstrip("/"), {"X-Api-Key": settings.prowlarr_api_key}
    utc = datetime.now(timezone.utc)
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as c:
            r = await c.get(f"{base}/api/v1/indexer", headers=h)
            r.raise_for_status()
            idx = [x for x in r.json() if x.get("enable") and x.get("protocol") == "usenet"]
            r = await c.get(f"{base}/api/v1/indexerstatus", headers=h)
            status = {x.get("indexerId"): x for x in (r.json() if r.status_code == 200 else [])}
            stats: dict[int, dict] = {}
            limited = {x["id"]: x for x in idx if _limit(x)[0]}
            for unit in {_limit(x)[1] for x in limited.values()}:
                start = utc - (timedelta(hours=1) if unit == 1 else timedelta(days=1))
                r = await c.get(f"{base}/api/v1/indexerstats", headers=h,
                                params={"startDate": start.strftime("%Y-%m-%dT%H:%M:%SZ"), "endDate": utc.strftime("%Y-%m-%dT%H:%M:%SZ")})
                if r.status_code == 200:
                    for x in r.json().get("indexers") or []:
                        if x.get("indexerId") in limited and _limit(limited[x["indexerId"]])[1] == unit:
                            stats[x["indexerId"]] = x
    except (httpx.HTTPError, ValueError) as e:
        log.warning("Prowlarr: Indexer-Zustand nicht lesbar: %s", e)
        return None
    blocked = []
    for x in idx:
        st = status.get(x["id"]) or {}
        till = st.get("disabledTill")
        if till and till[:19] > utc.strftime("%Y-%m-%dT%H:%M:%S"):
            blocked.append(tr("{0} (pausiert nach Fehlern)", x.get('name')))
            continue
        limit, unit = _limit(x)
        used = stats.get(x["id"]) or {}
        n = int(used.get("numberOfQueries") or 0) + int(used.get("numberOfRssQueries") or 0)
        if limit and n >= limit:
            blocked.append(f"{x.get('name')} (Abfragelimit {limit}/{'Stunde' if unit == 1 else 'Tag'} erreicht)")
    out = {"total": len(idx), "blocked": blocked}
    _blocked_cache = (now + BLOCKED_TTL, out)
    return out


def _limit(indexer: dict) -> tuple[int, int]:
    """(Abfragelimit, Einheit 0 = Tag / 1 = Stunde) aus den Feldern eines Prowlarr-Indexers; 0 = kein Limit."""
    f = {x.get("name"): x.get("value") for x in indexer.get("fields") or []}
    try:
        return int(f.get("baseSettings.queryLimit") or 0), int(f.get("baseSettings.limitsUnit") or 0)
    except (TypeError, ValueError):
        return 0, 0


# --- SABnzbd ----------------------------------------------------------------------------------------
async def _sab(mode: str, **params) -> dict:
    if not settings.sabnzbd_api_key:
        raise ServiceError(tr("SABNZBD_API_KEY fehlt"))
    async with httpx.AsyncClient(timeout=TIMEOUT) as c:
        r = await c.get(f"{settings.sabnzbd_url.rstrip('/')}/api",
                        params={"mode": mode, "output": "json", "apikey": settings.sabnzbd_api_key, **params})
    _check_status(r, "SABnzbd")
    body = r.json()
    if isinstance(body, dict) and body.get("error"):
        raise ServiceError(f"SABnzbd: {body['error']}")
    return body


async def sab_add_url(url: str, name: str) -> str:
    """NZB-Link (von Prowlarr) an SABnzbd geben, Kategorie saugstube. Gibt die nzo_id zurueck."""
    body = await _sab("addurl", name=url, nzbname=name[:200], cat=settings.sabnzbd_category)
    ids = body.get("nzo_ids") or []
    if not body.get("status") or not ids:
        raise ServiceError(tr("SABnzbd hat den Download nicht angenommen"))
    return ids[0]


async def sab_add_file(path, name: str) -> str:
    """Hochgeladene NZB-Datei an SABnzbd geben (Kategorie saugstube). Gibt die nzo_id zurueck."""
    if not settings.sabnzbd_api_key:
        raise ServiceError(tr("SABNZBD_API_KEY fehlt"))
    from pathlib import Path
    data = Path(path).read_bytes()
    async with httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=5.0)) as c:
        r = await c.post(f"{settings.sabnzbd_url.rstrip('/')}/api",
                         params={"mode": "addfile", "output": "json", "apikey": settings.sabnzbd_api_key, "cat": settings.sabnzbd_category,
                                 "nzbname": name[:200]},
                         files={"name": (Path(path).name, data, "application/x-nzb")})
    _check_status(r, "SABnzbd")
    body = r.json()
    if isinstance(body, dict) and body.get("error"):
        raise ServiceError(f"SABnzbd: {body['error']}")
    ids = body.get("nzo_ids") or []
    if not body.get("status") or not ids:
        raise ServiceError(tr("SABnzbd hat die NZB-Datei nicht angenommen"))
    return ids[0]


async def sab_queue() -> dict[str, dict]:
    body = await _sab("queue", category=settings.sabnzbd_category, limit="200")
    return {s["nzo_id"]: s for s in (body.get("queue") or {}).get("slots") or []}


async def sab_history(limit: int = 200) -> dict[str, dict]:
    body = await _sab("history", category=settings.sabnzbd_category, limit=str(limit))
    return {s["nzo_id"]: s for s in (body.get("history") or {}).get("slots") or []}


async def sab_delete(nzo_id: str, history: bool = True, del_files: bool = False) -> None:
    """Aus Warteschlange bzw. Verlauf entfernen. Fertige Dateien raeumt Saugstube selbst weg; bei fehlgeschlagenen Jobs
    loescht SABnzbd die unvollstaendigen Reste (del_files)."""
    if history:
        await _sab("history", name="delete", value=nzo_id, **({"del_files": "1"} if del_files else {}))
    else:
        await _sab("queue", name="delete", value=nzo_id, del_files="1")


# --- Pruefung ---------------------------------------------------------------------------------
async def _check_navidrome() -> str:
    if not navidrome.configured:
        raise ServiceError(tr("NAVIDROME_USER/NAVIDROME_PASSWORD fehlen"))
    version = await navidrome.ping()
    # startScan und das Loeschen der alten Smart Playlists (gehoeren dem ersten Admin) brauchen Admin-Rechte
    user = (await navidrome.call("getUser", username=navidrome.user)).get("user") or {}
    if not user.get("adminRole"):
        raise ServiceError(tr("{0} ist kein Admin", navidrome.user))
    return f"Navidrome {version}"


async def _check_prowlarr() -> str:
    if not settings.prowlarr_api_key:
        raise ServiceError(tr("PROWLARR_API_KEY fehlt"))
    async with httpx.AsyncClient(timeout=TIMEOUT) as c:
        r = await c.get(f"{settings.prowlarr_url.rstrip('/')}/api/v1/system/status", headers={"X-Api-Key": settings.prowlarr_api_key})
    if r.status_code == 401:
        raise ServiceError(tr("API-Key falsch (401)"))
    r.raise_for_status()
    return f"Prowlarr {r.json().get('version', '?')}"


async def _check_sabnzbd() -> str:
    if not settings.sabnzbd_api_key:
        raise ServiceError(tr("SABNZBD_API_KEY fehlt"))
    async with httpx.AsyncClient(timeout=TIMEOUT) as c:
        r = await c.get(f"{settings.sabnzbd_url.rstrip('/')}/api", params={"mode": "get_cats", "output": "json", "apikey": settings.sabnzbd_api_key})
    _check_status(r, "SABnzbd")
    body = r.json()
    if body.get("error"):
        raise ServiceError(str(body["error"]))
    if settings.sabnzbd_category not in (body.get("categories") or []):
        raise ServiceError(tr("Kategorie {0} fehlt", settings.sabnzbd_category))
    return tr("Kategorie {0} vorhanden", settings.sabnzbd_category)


async def _check_arr(kind: str) -> str | dict:
    """Erreichbarkeit, dazu die AltMount-Zuordnung (Tag "stream"): Fehlt sie, erreichbar mit Warnung statt Fehler."""
    from . import arr
    a = arr.get(kind)
    if not a.configured:
        raise ServiceError(tr("{0}: API-Key fehlt", a.name))
    try:
        detail = f"{a.name} {await a.status()}"
    except arr.ArrError as e:
        raise ServiceError(str(e)) from None
    try:
        warn = await a.stream_problems(settings.stream_tag)
    except arr.ArrError as e:
        log.warning("%s: AltMount-Zuordnung nicht prüfbar: %s", a.name, e)
        return {"detail": detail, "warn": None}   # unbekannt: check_all behaelt den letzten Stand
    return {"detail": detail, "warn": " · ".join(warn)} if warn else detail


async def _check_jellyfin() -> str:
    from . import jellyfin
    if not jellyfin.configured():
        raise ServiceError(tr("JELLYFIN_API_KEY fehlt"))
    try:
        return f"Jellyfin {await jellyfin.version()}"
    except jellyfin.JellyfinError as e:
        raise ServiceError(str(e)) from None


async def _check_tmdb() -> str:
    from . import tmdb
    if not tmdb.configured():
        raise ServiceError(tr("TMDB_TOKEN fehlt"))
    try:
        await tmdb.get("/configuration")
        return tr("TMDB erreichbar")
    except tmdb.TmdbError as e:
        raise ServiceError(str(e)) from None


async def _check_lidarr() -> str:
    from . import lidarr
    try:
        return f"Lidarr {await lidarr.version()}"
    except lidarr.LidarrError as e:
        raise ServiceError(str(e)) from None


async def _check_plex() -> str:
    from . import plex
    try:
        return f"Plex {await plex.version()}"
    except plex.PlexError as e:
        raise ServiceError(str(e)) from None


async def _check_container_logs() -> str:
    from . import logs
    if not settings.watchdog_logs_token:
        raise ServiceError(tr("WATCHDOG_LOGS_TOKEN fehlt"))
    try:
        rows = await logs._container_logs("saugstube")
    except logs.LogsError as e:
        raise ServiceError(str(e)) from None
    return f"homelab-watchdog liefert Container-Logs ({len(rows)} Zeilen)"


CHECKS = {"Navidrome": _check_navidrome, "Prowlarr": _check_prowlarr, "SABnzbd": _check_sabnzbd,
          "Radarr": lambda: _check_arr("movie"), "Sonarr": lambda: _check_arr("series"), "Jellyfin": _check_jellyfin,
          "TMDB": _check_tmdb, "Container-Logs": _check_container_logs, "Plex": _check_plex,
          "Lidarr": _check_lidarr}


def _checks() -> dict:
    """Only what the connection list shows (Navidrome/Plex depend on MUSIC_SERVER)."""
    shown = {c["name"] for c in settings.connections()}
    return {n: f for n, f in CHECKS.items() if n in shown}


async def check_all() -> dict:
    result = {}
    old = db.kv_get("connections") or {}
    for name, fn in _checks().items():
        try:
            v = await fn()   # Text, oder {"detail", "warn"}: erreichbar, aber falsch eingerichtet (z. B. AltMount ohne Tag)
            r = {"ok": True, **(v if isinstance(v, dict) else {"detail": v})}
            if "warn" in r and r["warn"] is None:   # Einrichtung diesmal nicht pruefbar: weder Entwarnung noch neue Warnung
                r["warn"] = (old.get(name) or {}).get("warn", "")
            result[name] = r
        except Exception as e:   # noqa: BLE001  eine unerwartete Antwort (None.get ...) darf die anderen Pruefungen nicht abbrechen
            if not isinstance(e, (httpx.HTTPError, ServiceError, ValueError, KeyError)):
                log.warning("Verbindungsprüfung %s: %r", name, e)
            msg = str(e) or type(e).__name__
            if isinstance(e, httpx.ConnectError):
                msg = tr("nicht erreichbar")
            result[name] = {"ok": False, "detail": msg[:200]}
    configured = {c["name"] for c in settings.connections() if c["ok"]}
    for name, r in result.items():
        if (old.get(name) or {}).get("ok") != r["ok"] and (r["ok"] or name in configured):   # "fehlt in .env" ist kein Ereignis
            db.event("verbindung", f"{name}: {tr('erreichbar') if r['ok'] else r['detail']}", "info" if r["ok"] else "warn")
        if r["ok"] and (old.get(name) or {}).get("warn", "") != r.get("warn", ""):
            db.event("verbindung", f"{name}: {r.get('warn') or tr('Einrichtung wieder in Ordnung')}", "warn" if r.get("warn") else "info")
    db.kv_set("connections", {**result, "_checked": db.now_iso()})
    return result


async def _job(ctx: scheduler.Ctx) -> str:
    r = await check_all()
    configured = {c["name"] for c in settings.connections() if c["ok"]}
    bad = [n for n, v in r.items() if not v["ok"] and n in configured]   # nicht eingerichtete zeigt die Uebersicht als "fehlt"
    warn = [n for n, v in r.items() if v["ok"] and v.get("warn")]
    if bad or warn:
        return "Probleme: " + ", ".join([f"{n} ({r[n]['detail']})" for n in bad] + [f"{n} ({r[n]['warn']})" for n in warn])
    return tr("alle erreichbar") if configured else tr("nichts eingerichtet")


scheduler.register(scheduler.Job("verbindungen", "Verbindungen prüfen", _job, every=3600, at_start=True))
