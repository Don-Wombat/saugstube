"""Stern und Bewertung in Navidrome beim Ersetzen mitnehmen (Upgrade und Rueckgaengig).

Navidrome haengt Stern, Bewertung und Wiedergabezahl an die Datei. Eine ersetzte Datei ist fuer Navidrome ein neuer Song.
Ablauf: read() vor dem Ersetzen (Navidrome kennt die alte Datei noch), queue() danach; die versteckte Aufgabe "navidrome-marks"
wartet, bis Navidrome die neue Datei nach seinem Scan kennt, und setzt dort Stern und Bewertung (hoechstens MARK_HOURS lang).
Gilt fuer den Navidrome-Benutzer aus NAVIDROME_USER (Stern und Bewertung sind je Benutzer). Wiedergabezahlen lassen sich
ueber die API nicht setzen: "scrobble" zaehlt nur einzeln hoch und reicht jeden Aufruf an Last.fm/ListenBrainz weiter.
"""
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import db, library, scheduler, services
from .config import settings
from .i18n import tr

log = logging.getLogger("saugstube.navidrome_marks")
MARK_HOURS = 6


def _title(relpath: str) -> str:
    try:
        return library.tags(settings.music_dir / relpath)[1] or Path(relpath).stem
    except Exception:  # noqa: BLE001
        return Path(relpath).stem


async def read(relpath: str | None) -> tuple[bool, int] | None:
    """(Stern, Bewertung 0-5) der Datei in Navidrome; None = nichts gesetzt, unbekannt oder Navidrome nicht erreichbar."""
    if not relpath or not services.navidrome.configured:
        return None
    try:
        song = await services.navidrome.find_song(relpath, _title(relpath))
    except Exception as e:  # noqa: BLE001 - Ersetzen darf daran nicht scheitern
        log.warning("Navidrome: Stern/Bewertung von %s nicht lesbar: %s", relpath, e)
        return None
    if not song:
        return None
    starred, rating = bool(song.get("starred")), int(song.get("userRating") or 0)
    return (starred, rating) if starred or rating else None


def queue(track_id: int | None, from_file: str, to_file: str, marks: tuple[bool, int] | None) -> None:
    if not marks:
        return
    now = datetime.now(timezone.utc)
    db.ex("INSERT INTO nd_marks(track_id,from_file,to_file,starred,rating,created,deadline) VALUES(?,?,?,?,?,?,?)",
          (track_id, from_file, to_file, int(marks[0]), marks[1], db.iso(now), db.iso(now + timedelta(hours=MARK_HOURS))))
    scheduler.trigger("navidrome-marks")


def describe(starred: bool, rating: int) -> str:
    return tr(" und ").join(x for x in (tr("Stern") if starred else "", tr("{0} von 5 Sternen", rating) if rating else "") if x)


async def apply(ctx=None) -> str:
    rows = db.q("SELECT * FROM nd_marks WHERE status='pending' ORDER BY id")
    if not rows:
        return tr("nichts zu tun")
    if not services.navidrome.configured:
        return tr("Navidrome nicht eingerichtet")
    done = 0
    for m in rows:
        try:
            song = await services.navidrome.find_song(m["to_file"], _title(m["to_file"]))
            if song:
                if m["starred"] and not song.get("starred"):
                    await services.navidrome.star(song["id"])
                if m["rating"] and int(song.get("userRating") or 0) != m["rating"]:
                    await services.navidrome.set_rating(song["id"], m["rating"])
        except Exception as e:  # noqa: BLE001 - Navidrome kurz weg: beim naechsten Lauf erneut
            log.warning("Navidrome: Stern/Bewertung fuer %s: %s", m["to_file"], e)
            song = None
        what = describe(bool(m["starred"]), m["rating"])
        if song:
            db.ex("UPDATE nd_marks SET status='done', message=? WHERE id=?", (tr("{0} übertragen", what), m["id"]))
            db.event("navidrome", tr("{0} auf {1} übertragen", what, Path(m['to_file']).name))
            done += 1
        elif m["deadline"] < db.now_iso():
            db.ex("UPDATE nd_marks SET status='failed', message='Navidrome kennt die neue Datei nicht' WHERE id=?", (m["id"],))
            db.event("navidrome", tr("{0} nicht übertragen: Navidrome kennt {1} nach {2} h noch nicht", what, m['to_file'], MARK_HOURS), "warn")
    left = len(rows) - done
    return tr("{0} übertragen", done) + (tr(", {0} warten auf den Navidrome-Scan", left) if left else "")


scheduler.register(scheduler.Job("navidrome-marks", "Stern/Bewertung übertragen", apply, every=120, first_delay=120, hidden=True))
