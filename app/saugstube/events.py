"""Ereignisse statt Polling (UI-Rework Schritt 2/3, docs/UI-REWORK.md 3.1).

Jede geoeffnete Seite haelt eine Verbindung zu /events (Server-Sent Events) und nennt die Themen der Bereiche, die sie zeigt
(?t=jobs,downloads). Ein einziger Waechter berechnet je Thema einen kleinen Fingerabdruck (DB-Abfrage, bei Radarr/Sonarr/
Jellyfin ein gedrosselter API-Abruf) und meldet nur, wenn er sich aendert. Der Browser holt dann genau diese Bereiche neu
(Morphing). Kein Takt im Browser, keine Abfrage ohne Aenderung, und ohne offene Seite fragt der Waechter nichts ab.

Die Nachricht nennt nur das Thema, nicht das HTML: die Bereiche haben ihre Endpunkte schon (hx-get), und so bleibt das
Rendern an einer Stelle. Fachmodule melden Aenderungen zusaetzlich direkt mit publish(thema), dann ohne Wartezeit.

Hinter NPM: der Kopf X-Accel-Buffering: no schaltet die Pufferung von nginx fuer diese Antwort ab (keine Zusatzeinstellung).
"""
import asyncio
import hashlib
import inspect
import json
import logging
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from . import db

log = logging.getLogger("saugstube.events")
router = APIRouter()
TICK = 1.0            # Takt des Waechters (Sekunden)
HEARTBEAT = 20.0      # Kommentarzeile, damit Proxys die Verbindung nicht schliessen
LIFETIME = 600.0      # danach schliesst der Server, EventSource verbindet selbst neu (raeumt verwaiste Verbindungen ab)


@dataclass
class Topic:
    name: str
    fn: Callable[[], Any]
    every: float = TICK
    last: str | None = None
    at: float = 0.0


@dataclass(eq=False)   # Identitaet statt Feldvergleich: als Element einer Menge nutzbar
class Sub:
    topics: set[str]
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=100))


TOPICS: dict[str, Topic] = {}
SUBS: set[Sub] = set()
_watcher: asyncio.Task | None = None


def topic(name: str, every: float = TICK):
    """Fingerabdruck-Funktion fuer ein Thema registrieren (sync oder async, Rueckgabe JSON-faehig)."""
    def deco(fn):
        TOPICS[name] = Topic(name, fn, every)
        return fn
    return deco


def publish(*names: str) -> None:
    """Thema geaendert: alle Seiten, die es zeigen, holen es neu. Aus jedem Thread/Task aufrufbar (nur Event-Loop-Thread)."""
    for s in list(SUBS):
        for n in names:
            if n in s.topics:
                try:
                    s.queue.put_nowait(n)
                except asyncio.QueueFull:
                    pass


def _plain(v: Any) -> Any:
    if isinstance(v, sqlite3.Row):
        return tuple(v)
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    if isinstance(v, dict):
        return {k: _plain(x) for k, x in v.items()}
    return v


def _digest(value: Any) -> str:
    return hashlib.sha1(json.dumps(_plain(value), sort_keys=True, default=str).encode()).hexdigest()


async def check(now: float | None = None) -> list[str]:
    """Einmal alle beobachteten Themen pruefen; gibt die geaenderten zurueck (fuer Tests auch direkt aufrufbar)."""
    now = time.monotonic() if now is None else now
    wanted = set().union(*(s.topics for s in SUBS)) if SUBS else set()
    changed = []
    for name in wanted:
        t = TOPICS.get(name)
        if not t or now - t.at < t.every:
            continue
        t.at = now
        try:
            v = t.fn()
            if inspect.isawaitable(v):
                v = await asyncio.wait_for(v, 5)
        except Exception as e:  # noqa: BLE001 - ein Thema darf scheitern (Radarr weg), die anderen laufen weiter
            v = {"error": type(e).__name__}
        d = _digest(v)
        if t.last is not None and d != t.last:
            changed.append(name)
        t.last = d
    if changed:
        publish(*changed)
    return changed


async def _watch() -> None:
    while SUBS:
        try:
            await check()
        except Exception:  # noqa: BLE001
            log.exception("Ereignis-Waechter")
        await asyncio.sleep(TICK)


def _ensure_watcher() -> None:
    global _watcher
    if _watcher is None or _watcher.done():
        for t in TOPICS.values():   # nach einer Pause neu einlesen, sonst meldet der erste Takt veraltete Unterschiede
            t.last, t.at = None, 0.0
        _watcher = asyncio.create_task(_watch(), name="events:watch")


@router.get("/events")
async def events(request: Request):
    names = {n for n in (request.query_params.get("t") or "").split(",") if n in TOPICS}
    sub = Sub(names)

    async def stream():
        start = time.monotonic()
        # erst hier anmelden: trennt der Browser, bevor der Generator laeuft, laeuft auch sein finally nie (die Anmeldung
        # bliebe stehen und der Waechter fragte ohne offene Seite weiter Datenbank und Dienste ab)
        SUBS.add(sub)
        _ensure_watcher()
        try:
            yield "retry: 3000\n: verbunden\n\n"
            while time.monotonic() - start < LIFETIME:
                try:
                    n = await asyncio.wait_for(sub.queue.get(), HEARTBEAT)
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
                    continue
                batch = {n}
                while not sub.queue.empty():
                    batch.add(sub.queue.get_nowait())
                for name in sorted(batch):
                    yield f"event: refresh\ndata: {name}\n\n"
        finally:
            SUBS.discard(sub)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


# --- Themen ------------------------------------------------------------------------------------------
@topic("jobs")
def _jobs():
    from . import scheduler
    return [db.q("SELECT name, status, progress, message, started, finished, next_run FROM jobs ORDER BY name"),
            sorted(n for n in scheduler.JOBS if scheduler.is_running(n))]


@topic("overview")
def _overview():
    # Uebersicht neu, wenn eine Aufgabe endet oder ein Abgleich Playlists/Kennzahlen aendert (nicht bei jedem Fortschritt)
    from . import scheduler
    return [db.q("SELECT name, finished FROM jobs ORDER BY name"), sorted(n for n in scheduler.JOBS if scheduler.is_running(n)),
            db.one("SELECT COUNT(*) AS n, MAX(id) AS m FROM events")]


@topic("downloads")
def _downloads():
    return db.q("SELECT id, status, progress, message FROM downloads WHERE status NOT IN ('done','failed','cancelled') "
                "OR updated > strftime('%Y-%m-%dT%H:%M:%SZ','now','-1 hour') ORDER BY id")


@topic("upgrades")
def _upgrades():
    # Fortschritt der ladenden Kandidaten (aus downloads) und des Scans gehoeren dazu: beides zeigt die Seite an
    return [db.q("SELECT u.id, u.status, u.message, d.status, d.progress, d.message FROM upgrades u "
                 "LEFT JOIN downloads d ON d.id=u.download_id AND u.status='downloading' "
                 "WHERE u.status IN ('downloading','ready','replacing') "
                 "OR u.decided > strftime('%Y-%m-%dT%H:%M:%SZ','now','-1 hour') ORDER BY u.id"),
            db.one("SELECT status, progress, message FROM jobs WHERE name='upgrade-scan'")]


@topic("video", every=5.0)
async def _video():
    from . import arr, video
    out = {}
    for kind in ("movie", "series"):
        if arr.get(kind).configured:
            out[kind] = [(q["title"], q["status"], q["state"], round(q["progress"] or 0, 2)) for q in await video.queue(kind)]
    return out


@topic("stage", every=4.0)
def _stage():
    # Stufen einer frischen Anfrage (Suche, Download, Import) haengen an Radarr/Sonarr-Verlauf und -Befehlen; der Fingerabdruck
    # waere so teuer wie die Abfrage selbst. Solange ein Stufen-Anzeiger offen ist, darum alle 4 s ein Anstoss.
    return int(time.monotonic() // 4)


@topic("jellyfin", every=3.0)
async def _jellyfin():
    from . import jellyfin
    if not jellyfin.configured():
        return None
    st = await jellyfin.status()
    return [st.get("running"), st.get("pct"), st.get("last_end")]


@topic("logs", every=2.0)
def _logs():
    from . import logs
    last = logs._buffer[-1] if logs._buffer else {}
    return [len(logs._buffer), last.get("ts"), last.get("msg"), int(time.time() // 15)]   # Fremd-Logs: alle 15 s
