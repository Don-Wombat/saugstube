"""Usenet-Downloads: Treffer aus Prowlarr an SABnzbd geben, Fortschritt verfolgen, fertige Releases importieren.

Ablauf: start() legt eine Zeile in downloads an; die versteckte Aufgabe "downloads" (alle 20 s, sofort nach dem Start)
fragt Warteschlange und Verlauf der Kategorie saugstube ab. Ist ein Download fertig, wird er je nach Art verarbeitet:
  add      -> ganzes Album nach Saugstube-Alben/, gesuchter Titel als 'lokal' in die Ziel-Playlist
  upgrade  -> upgrades.on_download_complete() (Phase 4: Pruefen, Hoerproben, Freigabe)
Der SABnzbd-Ordner wird nach dem Import entfernt (die Dateien liegen dann in der Bibliothek bzw. im Staging).
Pfade aus der SABnzbd-API passen 1:1, weil beide dem Medienordner als /media sehen.
"""
import asyncio
import logging
import secrets
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import albums, db, library, scheduler, services, sync, upmatch
from .config import settings
from .i18n import tr

log = logging.getLogger("saugstube.downloads")
ACTIVE = ("queued", "downloading", "importing")
_results: dict[str, tuple[float, dict]] = {}   # Token -> (Ablauf, Prowlarr-Treffer); die NZB-URL mit API-Key bleibt auf dem Server
RESULT_TTL = 3600
_on_upgrade = None   # wird von upgrades.py gesetzt (vermeidet Import-Kreis)
_on_upgrade_failed = None   # dito: naechsten Kandidaten fuer diese Titel suchen
_on_album = None   # dito: Album-Mitnahme (upgrades.take_along) fuer ein neu importiertes Album
_on_manual = None  # von usenet.py gesetzt: fertigen Download des Bereichs Usenet in den Zielordner verschieben
_already_moved = None  # von usenet.py gesetzt: Zielpfad, wenn der Download schon verschoben wurde (sonst None)


class DownloadError(ValueError):
    pass


def remember(results: list[dict]) -> list[dict]:
    """Prowlarr-Treffer fuer die Oberflaeche: jedem Treffer ein Token geben, die Download-URL nur serverseitig halten."""
    now = time.monotonic()
    for k in [k for k, (exp, _) in _results.items() if exp < now]:
        del _results[k]
    out = []
    for r in results:
        tok = secrets.token_urlsafe(12)
        _results[tok] = (now + RESULT_TTL, r)
        fmt, level = upmatch.release_format(r["title"], r.get("categories"))
        out.append({**{k: v for k, v in r.items() if k != "downloadUrl"}, "token": tok, "fmt": fmt, "level": level})
    return out


def lookup(token: str) -> dict:
    hit = _results.get(token or "")
    if not hit or hit[0] < time.monotonic():
        raise DownloadError(tr("Treffer abgelaufen, bitte erneut suchen."))
    return hit[1]


async def start(token: str, kind: str = "add", playlist_id: int | None = None, track_id: int | None = None,
                want_artist: str = "", want_title: str = "", want_duration: float | None = None) -> int:
    r = lookup(token)
    # _starting: zweite Anfrage waehrend der Uebergabe an SABnzbd (Zeile gibt es erst danach) nicht doppelt laden
    if r["title"] in _starting or db.one("SELECT 1 FROM downloads WHERE title=? AND status IN ('queued','downloading','importing')", (r["title"],)):
        raise DownloadError(tr("Dieses Release wird schon geladen."))
    _starting.add(r["title"])
    try:
        return await _start(r, kind, playlist_id, track_id, want_artist, want_title, want_duration)
    finally:
        _starting.discard(r["title"])


_starting: set[str] = set()


async def _start(r: dict, kind, playlist_id, track_id, want_artist, want_title, want_duration) -> int:
    nzo = await services.sab_add_url(r["downloadUrl"], r["title"])
    fmt, _ = upmatch.release_format(r["title"], r.get("categories"))
    now = db.now_iso()
    did = db.ex("""INSERT INTO downloads(nzo_id,kind,title,size,fmt,playlist_id,track_id,want_artist,want_title,want_duration,status,created,updated,indexer)
                   VALUES(?,?,?,?,?,?,?,?,?,?,'queued',?,?,?)""",
                (nzo, kind, r["title"], r.get("size"), fmt, playlist_id, track_id, want_artist, want_title, want_duration, now, now, r.get("indexer")))
    db.event("download", tr("An SABnzbd übergeben: {0}", r['title']))
    scheduler.trigger("downloads")
    return did


def active() -> list[dict]:
    return [dict(r) for r in db.q(f"""SELECT d.*, p.name AS playlist FROM downloads d LEFT JOIN playlists p ON p.id=d.playlist_id
                                      WHERE d.kind<>'manual' AND (d.status IN {ACTIVE} OR (d.status<>'cancelled' AND d.finished >= ?)
                                         OR (d.status='cancelled' AND d.finished >= ?))
                                      ORDER BY d.id DESC LIMIT 30""",
                                 (db.iso(datetime.now(timezone.utc) - timedelta(hours=24)),
                                  # abgebrochene 15 min mit ihrem Zustand an ihrem Platz (ruhige Seite), dann weg
                                  db.iso(datetime.now(timezone.utc) - timedelta(minutes=15))))]


def _set(did: int, **kw) -> None:
    kw["updated"] = db.now_iso()
    db.ex(f"UPDATE downloads SET {', '.join(f'{k}=?' for k in kw)} WHERE id=?", (*kw.values(), did))


def _safe_storage(path: str) -> Path:
    p = Path(path).resolve()
    media = settings.media_dir.resolve()
    if not str(p).startswith(str(media) + "/") or len(p.relative_to(media).parts) < 2:
        raise DownloadError(tr("Download-Pfad {0} liegt nicht unter {1} (Mount oder SABNZBD_PATH_MAP prüfen)", path, settings.media_dir))
    if not p.exists():
        raise DownloadError(tr("Download-Pfad {0} nicht gefunden", path))
    return p


async def cleanup_source(d: dict, storage: Path) -> None:
    """SABnzbd-Ordner und Verlaufseintrag entfernen."""
    try:
        if storage.is_dir():
            await asyncio.to_thread(shutil.rmtree, storage)
        elif storage.is_file():
            storage.unlink()
    except OSError as e:
        log.warning("Download-Ordner nicht entfernt: %s: %s", storage, e)
    try:
        await services.sab_delete(d["nzo_id"], history=True)
    except Exception as e:  # noqa: BLE001
        log.warning("SABnzbd-Verlauf nicht bereinigt: %s", e)


def register_album(rel: albums.Release, download_id: int | None) -> int:
    path = library.rel(rel.album_dir)
    db.ex("""INSERT INTO albums(path,artist,album,year,files,fmt,download_id,added) VALUES(?,?,?,?,?,?,?,?)
             ON CONFLICT(path) DO UPDATE SET files=excluded.files""",
          (path, rel.artist, rel.album, rel.year, len(rel.tracks), rel.fmt, download_id, db.now_iso()))
    for relpath in rel.replaced:   # Datei an Ort und Stelle durch ein besseres Release ersetzt: Titel, die darauf zeigen, nachziehen
        p = library.absolute(relpath)
        fmt, br = library.info(p)
        length, size = library.facts(p)
        db.ex("UPDATE tracks SET format=?, bitrate=?, size=?, duration=COALESCE(?,duration), fingerprint=NULL, updated=? WHERE file=?",
              (fmt, br, size, length, db.now_iso(), relpath))
    return db.one("SELECT id FROM albums WHERE path=?", (path,))["id"]


def add_album_track(playlist_id: int, t: albums.Track, nzo: str) -> int:
    """Gesuchten Titel als 'lokal' in die Playlist eintragen; der Eintrag zeigt auf die Datei im Album (keine Kopie)."""
    rel = library.rel(t.dest)
    fmt, br = library.info(t.dest)
    length, size = library.facts(t.dest)
    a, ti = library.tags(t.dest)
    now = db.now_iso()
    return db.ex("""INSERT INTO tracks(playlist_id,source,source_id,title,artist,duration,status,file,format,bitrate,size,via,lokal,added,updated)
                    VALUES(?,'usenet',?,?,?,?,'ok',?,?,?,?,'original',1,?,?)
                    ON CONFLICT(playlist_id,source_id) DO UPDATE SET file=excluded.file, status='ok', updated=excluded.updated""",
                 (playlist_id, f"usenet:{rel}", ti or t.title, a or t.artist, length, rel, fmt, br, size, now, now))


async def _finish_add(d: dict, storage: Path) -> str:
    async with sync.LOCK:
        rel = await asyncio.to_thread(albums.import_release, storage)
        aid = register_album(rel, d["id"])
        msg = tr("Album „{0}“ ({1} Titel, {2}) unter {3}", rel.album, len(rel.tracks), rel.fmt, library.rel(rel.album_dir))
        pl = db.one("SELECT * FROM playlists WHERE id=?", (d["playlist_id"],)) if d["playlist_id"] else None
        if pl and d["want_title"]:
            hit = albums.match_track(rel.tracks, d["want_title"], d["want_duration"], d["want_artist"] or "")
            if hit:
                await asyncio.to_thread(add_album_track, pl["id"], hit, d["nzo_id"])
                await asyncio.to_thread(sync._write_m3u, pl["id"], pl["name"])
                msg += tr("; „{0}“ in {1}", hit.title, pl['name'])
            else:
                msg += tr("; „{0}“ im Release nicht gefunden", d['want_title'])
    _set(d["id"], album_id=aid)
    await cleanup_source(d, storage)
    if _on_album:
        _on_album(rel.album_dir, d["title"])
    return msg


async def _complete(d: dict, storage_path: str) -> None:
    _set(d["id"], status="importing", progress=None, storage=storage_path, message=tr("Import läuft"))
    try:
        moved = _already_moved(d) if d["kind"] == "manual" and _already_moved else None
        storage = moved or _safe_storage(storage_path)   # schon verschoben (Neustart): Quelle gibt es nicht mehr
        if d["kind"] == "upgrade" and _on_upgrade:
            msg = await _on_upgrade(d, storage)
        elif d["kind"] == "manual" and _on_manual:
            msg = await _on_manual(d, storage)
        else:
            msg = await _finish_add(d, storage)
        _set(d["id"], status="done", message=msg, finished=db.now_iso())
        db.event("download", msg)
        if d["kind"] == "add":
            await sync.refresh_music_server()
    except (DownloadError, albums.ImportError_, OSError) as e:
        _set(d["id"], status="failed", message=str(e)[:300], finished=db.now_iso())
        db.event("download", f"Import fehlgeschlagen: {d['title']}: {e}", "warn")
    except Exception as e:  # noqa: BLE001 - sonst bliebe der Download fuer immer auf "importing" (poll ueberspringt ihn)
        log.exception("Import von %s abgebrochen", d["title"])
        _set(d["id"], status="failed", message=tr("Import abgebrochen ({0}: {1})", type(e).__name__, e)[:300], finished=db.now_iso())
        db.event("download", tr("Import abgebrochen: {0}: {1}: {2}", d['title'], type(e).__name__, e)[:500], "error")


async def poll(ctx: scheduler.Ctx) -> str:
    rows = [dict(r) for r in db.q(f"SELECT * FROM downloads WHERE status IN {ACTIVE} ORDER BY id")]
    if not rows:
        release_failed_upgrades()   # auch ohne aktiven Download: ein abgebrochener Kandidat haengt sonst auf "downloading"
        return tr("nichts zu tun")
    try:
        queue, hist = await services.sab_queue(), await services.sab_history()
    except Exception as e:  # noqa: BLE001 - SABnzbd kurz weg: beim naechsten Mal wieder
        return tr("SABnzbd nicht erreichbar: {0}", e)
    for d in rows:
        # neu lesen: waehrend der Abfragen und laengerer Importe frueherer Zeilen kann die Zeile abgebrochen worden sein
        cur = db.one("SELECT status FROM downloads WHERE id=?", (d["id"],))
        if not cur or cur["status"] not in ("queued", "downloading"):
            continue
        q, h = queue.get(d["nzo_id"]), hist.get(d["nzo_id"])
        if q:
            pct = float(q.get("percentage") or 0) / 100
            _set(d["id"], status="downloading", progress=pct, message=tr("{0} · noch {1}", q.get('status', ''), q.get('timeleft', '?')))
        elif h and h.get("status") == "Completed":
            await _complete(d, settings.sab_path(h.get("storage") or ""))
        elif h and h.get("status") == "Failed":
            _set(d["id"], status="failed", message=_fail_text(h.get("fail_message")), finished=db.now_iso())
            db.event("download", f"SABnzbd: {d['title']}: {_fail_text(h.get('fail_message'))}", "warn")
            try:   # unvollstaendige Reste und Verlaufseintrag weg (belegen sonst Platz in SABnzbd)
                await services.sab_delete(d["nzo_id"], history=True, del_files=True)
            except Exception as e:  # noqa: BLE001
                log.warning("SABnzbd: fehlgeschlagenen Job nicht entfernt: %s", e)
        elif h:
            _set(d["id"], status="downloading", progress=1.0, message=h.get("status") or "Nachbearbeitung")
        elif d["created"] < db.iso(datetime.now(timezone.utc) - timedelta(minutes=3)):   # weder Warteschlange noch Verlauf (z. B. in SABnzbd geloescht)
            _set(d["id"], status="failed", message=tr("bei SABnzbd nicht mehr vorhanden"), finished=db.now_iso())
    release_failed_upgrades()
    n = db.one(f"SELECT COUNT(*) AS n FROM downloads WHERE status IN {ACTIVE}")["n"]
    return f"{n} aktiv"


def incomplete(msg: str | None) -> bool:
    """Artikel fehlen im Usenet (DMCA, Laufzeit): bei einem anderen Indexer kann dasselbe Release vollstaendig sein."""
    m = (msg or "").lower()
    return any(k in m for k in ("not-complete", "not complete", "nicht fertiggestellt", "unvollständig", "reparatur fehlgeschlagen",
                                "repair failed", "nicht genug reparatur"))


def _fail_text(msg: str | None) -> str:
    """SABnzbd-Meldung kuerzen und erklaeren (die haeufigste: Artikel fehlen auf dem Server)."""
    msg = (msg or "fehlgeschlagen").strip()
    if "not-complete" in msg or "nicht fertiggestellt" in msg.lower() or "not complete" in msg.lower():
        return tr("unvollständig im Usenet (Teile fehlen, z. B. gelöscht): SABnzbd hat abgebrochen")
    return msg[:300]


def recover() -> int:
    """Nach einem Neustart: Downloads, die mitten im Import standen, erneut verarbeiten lassen (der Import ist wiederholbar;
    vorher hingen sie dauerhaft auf "Import läuft", weil die Abfrage diesen Zustand ueberspringt)."""
    return db.changed("UPDATE downloads SET status='downloading', message='Import nach Neustart erneut' WHERE status='importing'")


def release_failed_upgrades() -> int:
    """Upgrade-Kandidaten, deren Download fehlschlug oder abgebrochen wurde: als 'failed' markieren (geben das Staging frei,
    stehen unter "Erledigt") und den Titel wieder faellig machen, damit der naechste Scan ein anderes Release versucht.
    Reines SQL, damit downloads.py nicht von upgrades.py abhaengt."""
    stale = db.iso(datetime.now(timezone.utc) - timedelta(minutes=10))
    rows = db.q("""SELECT u.id, u.track_id, u.release, CASE WHEN d.status='done' THEN 'Prüfung nach dem Download abgebrochen' ELSE d.message END AS message
                   FROM upgrades u JOIN downloads d ON d.id=u.download_id
                   WHERE u.status='downloading' AND (d.status IN ('failed','cancelled') OR (d.status='done' AND d.updated < ?))""", (stale,))
    for r in rows:
        db.ex("UPDATE upgrades SET status='failed', message=?, decided=? WHERE id=?", (r["message"] or "Download fehlgeschlagen", db.now_iso(), r["id"]))
        db.ex("UPDATE tracks SET upgrade_checked=NULL, upgrade_note=? WHERE id=?",
              (f"Verworfen: {r['release']} – {_fail_text(r['message'])}"[:500], r["track_id"]))
    if rows and _on_upgrade_failed:
        try:
            _on_upgrade_failed([r["track_id"] for r in rows])
        except RuntimeError:   # ohne laufende Event-Loop (Tests, Skripte): der naechste Scan uebernimmt
            pass
    return len(rows)


async def cancel(did: int) -> None:
    d = db.one("SELECT * FROM downloads WHERE id=?", (did,))
    if not d or d["status"] not in ("queued", "downloading"):
        raise DownloadError(tr("Download läuft nicht (mehr)."))
    try:
        await services.sab_delete(d["nzo_id"], history=False)
    except Exception as e:  # noqa: BLE001
        log.warning("SABnzbd: Abbruch nicht bestätigt: %s", e)
    _set(did, status="cancelled", message=tr("abgebrochen"), finished=db.now_iso())
    if d["status"] == "downloading":
        # schon in der Nachbearbeitung (Verifying/Extracting): steht im Verlauf, nicht in der Warteschlange; Dateien
        # und Eintrag blieben sonst liegen (cancelled-Zeilen schaut poll nie wieder an)
        try:
            await services.sab_delete(d["nzo_id"], history=True, del_files=True)
        except Exception as e:  # noqa: BLE001
            log.info("SABnzbd: kein Verlaufseintrag zum Abbruch: %s", e)


scheduler.register(scheduler.Job("downloads", "Downloads verfolgen", poll, every=20, at_start=True, hidden=True))
