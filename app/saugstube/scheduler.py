"""Hintergrundaufgaben (asyncio): feste Intervalle, Start von Hand, Abbruch, Fortschritt.

Jede Aufgabe laeuft hoechstens einmal gleichzeitig. Zustand und naechster Lauf stehen in der Tabelle jobs, damit ein Neustart
nicht alles sofort neu startet (ausser Aufgaben mit at_start, z. B. die yt-dlp-Installation).

Neue Aufgabe: register(Job(...)) beim Import des Fachmoduls; die Funktion bekommt ein Ctx und gibt eine kurze Ergebnismeldung zurueck.
"""
import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable

from . import db, events
from .i18n import tr

log = logging.getLogger("saugstube.scheduler")


class Ctx:
    def __init__(self, name: str) -> None:
        self.name = name

    def progress(self, fraction: float | None, message: str | None = None) -> None:
        """Fortschritt 0..1 (None = unbestimmt) und Zwischenstand fuer die Oberflaeche."""
        db.ex("UPDATE jobs SET progress=?, message=COALESCE(?, message) WHERE name=?",
              (None if fraction is None else max(0.0, min(1.0, fraction)), message, self.name))


@dataclass
class Job:
    name: str
    title: str
    func: Callable[[Ctx], Awaitable[str | None]]
    every: int | None = None          # Sekunden zwischen zwei Laeufen; None = nur von Hand
    at_start: bool = False            # beim Start der App sofort einmal laufen
    first_delay: int = 60             # erster Lauf ohne gespeicherten Termin
    hidden: bool = False              # nicht in der Aufgaben-Karte (Hilfsaufgaben mit eigener Anzeige, z. B. Downloads)
    _wake: asyncio.Event | None = field(default=None, repr=False)
    _task: asyncio.Task | None = field(default=None, repr=False)
    _cancel: bool = field(default=False, repr=False)
    _resched: bool = field(default=False, repr=False)
    _triggered: bool = field(default=False, repr=False)


JOBS: dict[str, Job] = {}


def register(job: Job) -> Job:
    JOBS[job.name] = job
    db.ex("INSERT INTO jobs(name) VALUES(?) ON CONFLICT(name) DO NOTHING", (job.name,))
    return job


def _parse(ts: str | None) -> datetime | None:
    try:
        return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) if ts else None
    except ValueError:
        return None


def state() -> list[dict]:
    rows = {r["name"]: dict(r) for r in db.q("SELECT * FROM jobs")}
    return [dict(rows.get(j.name, {}), name=j.name, title=tr(j.title), every=j.every, running=is_running(j.name), hidden=j.hidden)
            for j in JOBS.values()]


def is_running(name: str) -> bool:
    j = JOBS.get(name)
    return bool(j and j._task and not j._task.done())


async def run(job: Job) -> str:
    """Einen Lauf ausfuehren und Zustand schreiben. Gibt den Endzustand zurueck."""
    if is_running(job.name):
        return "running"
    db.ex("UPDATE jobs SET status='running', started=?, finished=NULL, progress=NULL, message=NULL WHERE name=?", (db.now_iso(), job.name))
    job._cancel = False
    job._task = asyncio.create_task(job.func(Ctx(job.name)), name=f"job:{job.name}")
    events.publish("jobs")   # sofort melden, nicht erst beim naechsten Takt des Waechters
    try:
        msg = await job._task
        status, level = "ok", "info"
    except asyncio.CancelledError:
        msg, status, level = tr("von Hand abgebrochen"), "cancelled", "warn"
        if not job._cancel:   # nicht von Hand: die App faehrt herunter
            job._task.cancel()
            db.ex("UPDATE jobs SET status=?, finished=?, message=? WHERE name=?", ("cancelled", db.now_iso(), tr("beim Beenden abgebrochen"), job.name))
            raise
    except Exception as e:  # noqa: BLE001 - jede Aufgabe darf scheitern, ohne den Scheduler zu beenden
        log.exception("Aufgabe %s fehlgeschlagen", job.name)
        msg, status, level = f"{type(e).__name__}: {e}"[:500], "error", "error"
    db.ex("UPDATE jobs SET status=?, finished=?, progress=NULL, message=? WHERE name=?", (status, db.now_iso(), msg, job.name))
    events.publish("jobs", "overview", "upgrades")
    if status != "ok":
        db.event(f"job:{job.name}", f"{tr(job.title)}: {msg}", level)
    return status


async def _loop(job: Job) -> None:
    row = db.one("SELECT next_run FROM jobs WHERE name=?", (job.name,))
    now = datetime.now(timezone.utc)
    if job.at_start:
        nxt = now
    elif job.every is None:
        nxt = None   # nur von Hand (trigger): nicht nach jedem Neustart von selbst laufen
    else:
        nxt = (_parse(row["next_run"]) if row else None) or now + timedelta(seconds=job.first_delay)
    while True:
        wait = (nxt - datetime.now(timezone.utc)).total_seconds() if nxt else None
        db.ex("UPDATE jobs SET next_run=? WHERE name=?", (db.iso(nxt) if nxt else None, job.name))
        try:
            await asyncio.wait_for(job._wake.wait(), timeout=max(0.0, wait) if wait is not None else None)
        except asyncio.TimeoutError:
            pass
        job._wake.clear()
        triggered, job._triggered = job._triggered, False
        if job._resched:   # interval changed (settings page): new date from the last run, no run now
            job._resched = False
            row = db.one("SELECT finished FROM jobs WHERE name=?", (job.name,))
            last = _parse(row["finished"]) if row else None
            nxt = max((last or datetime.now(timezone.utc)) + timedelta(seconds=job.every), datetime.now(timezone.utc) + timedelta(seconds=60)) \
                if job.every else None
            if not triggered:   # a "run now" that came in at the same time still runs
                continue
        await run(job)
        nxt = datetime.now(timezone.utc) + timedelta(seconds=job.every) if job.every else None


def start(tasks: list[asyncio.Task]) -> None:
    # Was beim letzten Beenden lief, ist nicht fertig geworden
    db.ex("UPDATE jobs SET status='cancelled', message='durch Neustart unterbrochen', progress=NULL WHERE status='running'")
    for job in JOBS.values():
        job._wake = asyncio.Event()
        tasks.append(asyncio.create_task(_loop(job), name=f"loop:{job.name}"))


def trigger(name: str) -> bool:
    """Lauf jetzt anstossen (False: unbekannt, Scheduler aus oder laeuft schon)."""
    job = JOBS.get(name)
    if not job or job._wake is None or is_running(name):
        return False
    job._triggered = True
    job._wake.set()
    return True


def set_interval(name: str, every: int) -> None:
    """New interval for a job; the next date is counted from its last run (at the earliest in a minute)."""
    job = JOBS.get(name)
    if not job or job.every == every:
        return
    job.every = every
    if job._wake is not None and not is_running(name):
        job._resched = True
        job._wake.set()


def cancel(name: str) -> bool:
    job = JOBS.get(name)
    if not job or not is_running(name):
        return False
    job._cancel = True
    job._task.cancel()
    return True
