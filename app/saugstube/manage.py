"""Aenderungen aus der Oberflaeche: Playlists anlegen/umbenennen/pausieren/entfernen, Titel per eigenem Link laden oder ausblenden.

Alles, was Dateien anfasst, laeuft unter sync.LOCK. Laeuft gerade ein Sync, wird die Aktion abgelehnt (UserError mit Grund),
statt minutenlang zu warten.
"""
import asyncio
import logging
import os
import re
from urllib.parse import urlparse

from . import db, library, listsrc, scheduler, sync, ytdlp
from .config import settings
from .i18n import tr

log = logging.getLogger("saugstube.manage")
NAME_RE = re.compile(r"^[^/\\\x00-\x1f]{1,60}$")


class UserError(ValueError):
    """Fehler mit einem Satz fuer die Oberflaeche."""


def _busy() -> None:
    if sync.LOCK.locked() or scheduler.is_running("sync"):
        raise UserError(tr("Der Sync läuft gerade. Bitte nach dem Lauf erneut versuchen."))


def check_name(name: str) -> str:
    name = (name or "").strip()
    if not NAME_RE.match(name) or name.startswith(".") or name in (".", ".."):
        raise UserError(tr("Name: 1–60 Zeichen, ohne / und \\, nicht mit Punkt beginnend."))
    return name


def check_source_url(url: str) -> str:
    url = (url or "").strip()
    host = (urlparse(url).hostname or "").lower()
    if not url.startswith(("https://", "http://")) or not host:
        raise UserError(tr("Bitte einen vollständigen Link (https://…) angeben."))
    return url


def check_playlist_url(url: str) -> str:
    if (url or "").strip().startswith("spotify:"):
        url = "https://open.spotify.com/" + url.strip().split(":", 1)[1].replace(":", "/")
    url = check_source_url(url)
    host = (urlparse(url).hostname or "").lower()
    if listsrc.kind(url):
        return url
    if not (host.endswith("soundcloud.com") or host.endswith("youtube.com") or host == "youtu.be"):
        raise UserError(tr("Playlists gehen von SoundCloud, YouTube, Spotify oder Deezer (Likes, Sets, Playlists, Alben)."))
    return url


def _after_change() -> None:
    """Navidrome im Hintergrund auffrischen (Scan, verwaiste Playlists), ohne die Antwort aufzuhalten."""
    asyncio.get_running_loop().create_task(sync.refresh_music_server())


async def add_playlist(name: str, url: str, own: bool = False) -> int:
    """own=True: a playlist without a source (only imported or added tracks)."""
    name, url = check_name(name), ("" if own else check_playlist_url(url))
    if db.one("SELECT 1 FROM playlists WHERE name=? COLLATE NOCASE", (name,)):
        raise UserError(tr("Eine Playlist „{0}“ gibt es schon.", name))
    if (settings.playlists_dir / name).exists() or (settings.playlists_dir / f"{name}.m3u").exists():
        raise UserError(tr("Unter Playlists/ gibt es schon „{0}“ (Ordner oder .m3u).", name))
    pid = db.ex("INSERT INTO playlists(name,url,created) VALUES(?,?,?)", (name, url, db.now_iso()))
    db.event("playlist", tr("Playlist „{0}“ hinzugefügt", name))
    scheduler.trigger("sync")
    return pid


async def set_enabled(pid: int, enabled: bool) -> str:
    pl = _pl(pid)
    db.ex("UPDATE playlists SET enabled=? WHERE id=?", (1 if enabled else 0, pid))
    db.event("playlist", tr("Playlist „{0}“ fortgesetzt", pl['name']) if enabled else tr("Playlist „{0}“ pausiert", pl['name']))
    return pl["name"]


def _pl(pid: int):
    pl = db.one("SELECT * FROM playlists WHERE id=?", (pid,))
    if not pl:
        raise UserError(tr("Playlist nicht gefunden."))
    return pl


async def rename_playlist(pid: int, new: str) -> str:
    pl = _pl(pid)
    new = check_name(new)
    old = pl["name"]
    if new == old:
        return old
    if db.one("SELECT 1 FROM playlists WHERE name=? COLLATE NOCASE AND id<>?", (new, pid)):
        raise UserError(tr("Eine Playlist „{0}“ gibt es schon.", new))
    _busy()
    async with sync.LOCK:
        src, dst = settings.playlists_dir / old, settings.playlists_dir / new
        if dst.exists() and not (src.exists() and os.path.samefile(src, dst)):
            raise UserError(tr("Unter Playlists/ gibt es schon „{0}“.", new))
        if (settings.playlists_dir / f"{new}.m3u").exists():   # fremde .m3u (z. B. von Hand gepflegt) nicht ueberschreiben
            raise UserError(tr("Unter Playlists/ gibt es schon „{0}“.", f"{new}.m3u"))
        if src.exists():
            os.rename(src, dst)
        prefix_old, prefix_new = f"{settings.playlists_name}/{old}/", f"{settings.playlists_name}/{new}/"
        db.ex("UPDATE playlists SET name=? WHERE id=?", (new, pid))
        db.ex("UPDATE tracks SET file=? || substr(file, ?) WHERE playlist_id=? AND file LIKE ?",
              (prefix_new, len(prefix_old) + 1, pid, prefix_old + "%"))   # nur Titel dieser Playlist, Platzhalter im Namen sind harmlos
        # Papierkorb und Upgrade-Rueckgaengig stellen sonst in den alten Ordner zurueck (zweiter Ordner in Navidrome)
        db.ex("""UPDATE trash SET orig_path=? || substr(orig_path, ?) WHERE restored IS NULL AND orig_path LIKE ?
                 AND track_id IN (SELECT id FROM tracks WHERE playlist_id=?)""", (prefix_new, len(prefix_old) + 1, prefix_old + "%", pid))
        db.ex("""UPDATE upgrades SET old_file=? || substr(old_file, ?) WHERE status='replaced' AND old_file LIKE ?
                 AND track_id IN (SELECT id FROM tracks WHERE playlist_id=?)""", (prefix_new, len(prefix_old) + 1, prefix_old + "%", pid))
        # wartende Stern-/Bewertungs-Uebernahme sucht die neue Datei unter ihrem Pfad
        db.ex("""UPDATE nd_marks SET to_file=? || substr(to_file, ?) WHERE status='pending' AND to_file LIKE ?
                 AND track_id IN (SELECT id FROM tracks WHERE playlist_id=?)""", (prefix_new, len(prefix_old) + 1, prefix_old + "%", pid))
        await asyncio.to_thread(sync._retag_playlist, pid, new)
        await asyncio.to_thread(sync._write_m3u, pid, new)
        old_m3u = settings.playlists_dir / f"{old}.m3u"
        if old_m3u.exists():
            old_m3u.unlink()
        sync.forget_in_navidrome(f"{old}.m3u")
    db.event("playlist", tr("Playlist „{0}“ in „{1}“ umbenannt", old, new))
    _after_change()
    return new


async def delete_playlist(pid: int) -> tuple[str, int]:
    """Playlist entfernen: alle Dateien in den Papierkorb (14 Tage wiederherstellbar), .m3u weg, Eintrag in Navidrome loeschen."""
    pl = _pl(pid)
    _busy()
    # Offene Upgrades schliessen wie beim Entfernen eines Titels: sonst loescht die Kaskade nur die Zeilen, Staging-Ordner
    # und laufende SABnzbd-Downloads blieben unverwaltet liegen
    if db.one("""SELECT 1 FROM upgrades u JOIN tracks t ON t.id=u.track_id WHERE t.playlist_id=? AND u.status='replacing'""", (pid,)):
        raise UserError(tr("Ein Titel der Playlist wird gerade ersetzt. Bitte danach erneut versuchen."))
    for r in db.q("""SELECT DISTINCT u.track_id FROM upgrades u JOIN tracks t ON t.id=u.track_id
                      WHERE t.playlist_id=? AND u.status IN ('ready','downloading','checking')""", (pid,)):
        await _close_upgrades(r["track_id"])
    n = 0
    async with sync.LOCK:
        for t in db.q("SELECT id, file FROM tracks WHERE playlist_id=? AND file IS NOT NULL", (pid,)):
            if not library.is_playlist_file(t["file"]):
                continue   # Datei gehoert zu einem Album: bleibt liegen
            if await asyncio.to_thread(library.to_trash, t["file"], tr("Playlist {0} entfernt", pl['name']), t["id"]):
                n += 1
        folder = settings.playlists_dir / pl["name"]
        if folder.is_dir():
            for leftover in list(folder.iterdir()):   # Reste (Cover, halbe Downloads) ebenfalls in den Papierkorb
                await asyncio.to_thread(library.to_trash, library.rel(leftover), tr("Playlist {0} entfernt", pl['name']))
            try:
                folder.rmdir()
            except OSError:
                pass
        m3u = settings.playlists_dir / f"{pl['name']}.m3u"
        if m3u.exists():
            m3u.unlink()
        sync.forget_in_navidrome(f"{pl['name']}.m3u")
        db.ex("DELETE FROM playlists WHERE id=?", (pid,))
        db.kv_del(f"shrink:{pid}")   # zurueckgehaltener Stand der Notbremse
    db.event("playlist", tr("Playlist „{0}“ entfernt, {1} Datei(en) im Papierkorb", pl['name'], n))
    _after_change()
    return pl["name"], n


async def load_link(track_id: int, url: str) -> str:
    """Titel ohne Quelle ueber einen eigenen Link laden (YouTube, SoundCloud oder alles, was yt-dlp kennt)."""
    url = check_source_url(url)
    t = db.one("SELECT t.*, p.name AS pl FROM tracks t JOIN playlists p ON p.id=t.playlist_id WHERE t.id=?", (track_id,))
    if not t:
        raise UserError(tr("Titel nicht gefunden."))
    _busy()
    async with sync.LOCK:
        dest = settings.playlists_dir / t["pl"]
        dest.mkdir(parents=True, exist_ok=True)
        d = await ytdlp.download(url, dest, t["pl"])
        if not d.ok:
            raise UserError(f"Nicht ladbar: {d.error}")
        await asyncio.to_thread(sync._mark_ok, track_id, d.filepath, "link", url)
        await asyncio.to_thread(sync._retag_playlist, t["playlist_id"], t["pl"])
        await asyncio.to_thread(sync._write_m3u, t["playlist_id"], t["pl"])
    db.event("link", tr("{0}: „{1}“ über eigenen Link geladen", t['pl'], t['title'] or t['source_id']))
    _after_change()
    return os.path.basename(d.filepath)


def set_hidden(track_id: int, hidden: bool) -> None:
    db.ex("UPDATE tracks SET hidden=? WHERE id=?", (1 if hidden else 0, track_id))


def _check_text(value: str, what: str) -> str:
    value = re.sub(r"\s+", " ", value or "").strip()
    if not value or len(value) > 200:
        raise UserError(f"{what}: 1–200 Zeichen.")
    return value


async def edit_track(track_id: int, title: str, artist: str, playlist_id: int) -> dict:
    """Titel, Kuenstler und Playlist eines Songs aendern. Tags werden in die Datei geschrieben (Kopie + os.replace), beim
    Playlist-Wechsel wandert die Datei in den Ordner der neuen Playlist (Album-Tag = Playlistname). Navidrome 0.64.2 behaelt
    dabei Wiedergabezahl, Stern und ID (2026-11-07 im dind geprueft).

    Stammt der Titel aus der Quelle der alten Playlist (SoundCloud-Likes, YouTube-Playlist), bleibt dort ein Eintrag 'moved'
    stehen, damit der Sync ihn nicht erneut laedt; in der neuen Playlist ist der Song 'lokal' (vor dem Aufraeumen geschuetzt)."""
    title, artist = _check_text(title, tr("Titel")), _check_text(artist, tr("Künstler"))
    t = db.one("SELECT t.*, p.name AS pl FROM tracks t JOIN playlists p ON p.id=t.playlist_id WHERE t.id=?", (track_id,))
    if not t or t["status"] != "ok" or not t["file"]:
        raise UserError("Nur vorhandene Songs lassen sich bearbeiten.")
    target = db.one("SELECT * FROM playlists WHERE id=?", (playlist_id,))
    if not target:
        raise UserError(tr("Ziel-Playlist nicht gefunden."))
    move = target["id"] != t["playlist_id"]
    if move and db.one("SELECT 1 FROM tracks WHERE playlist_id=? AND source_id=? AND status<>'removed'", (target["id"], t["source_id"])):
        raise UserError(tr("Den Song gibt es in „{0}“ schon.", target['name']))
    _busy()
    if move and db.one("SELECT 1 FROM upgrades WHERE track_id=? AND status='replacing'", (track_id,)):
        raise UserError(tr("Der Titel wird gerade ersetzt. Bitte danach erneut versuchen."))
    changes = []
    async with sync.LOCK:
        cur = db.one("SELECT file, status, playlist_id FROM tracks WHERE id=?", (track_id,))   # Ersetzen/Rueckgaengig dazwischen?
        if not cur or cur["status"] != "ok" or cur["file"] != t["file"] or cur["playlist_id"] != t["playlist_id"]:
            raise UserError(tr("Der Song hat sich inzwischen geändert, bitte erneut versuchen."))
        path = library.absolute(t["file"])
        if await asyncio.to_thread(library.set_tags, path, artist, title):
            changes.append("Tags")
        new_rel, new_id = t["file"], track_id
        if move:
            # Alter, aufgeraeumter Eintrag desselben Titels im Ziel ('removed'): weg damit, sonst scheitert das Verschieben
            # an UNIQUE(playlist_id, source_id), nachdem die Datei schon umgezogen ist
            db.ex("DELETE FROM tracks WHERE playlist_id=? AND source_id=? AND status='removed'", (target["id"], t["source_id"]))
            if library.is_playlist_file(t["file"]):
                dest_dir = settings.playlists_dir / target["name"]
                dest_dir.mkdir(parents=True, exist_ok=True)
                dest = dest_dir / path.name
                if dest.exists():
                    raise UserError(tr("In „{0}“ liegt schon eine Datei {1}.", target['name'], path.name))
                os.rename(path, dest)
                new_rel = library.rel(dest)
            # sonst: Datei aus einem Album, sie bleibt dort; nur der Eintrag wechselt die Playlist
            now = db.now_iso()
            from_source = t["source"] in ("soundcloud", "youtube", *listsrc.SOURCES) and not t["lokal"]
            if from_source:
                # alter Eintrag bleibt als 'moved' in der Quell-Playlist (kein erneuter Download), neuer Eintrag lokal im Ziel
                new_id = db.ex("""INSERT INTO tracks(playlist_id,source,source_id,url,title,artist,channel,duration,status,file,format,bitrate,
                                  via,alt_id,lokal,edited,size,added,updated)
                                  SELECT ?,source,source_id,url,?,?,channel,duration,'ok',?,format,bitrate,via,alt_id,1,1,size,?,?
                                  FROM tracks WHERE id=?""", (target["id"], title, artist, new_rel, now, now, track_id))
                db.ex("UPDATE tracks SET status='moved', file=NULL, reason=?, updated=? WHERE id=?",
                      (tr("verschoben nach {0}", target['name']), now, track_id))
                # offene Upgrade-Vorschlaege gehen mit (am alten Eintrag ohne Datei liefe "Ersetzen" ins Leere)
                db.ex("UPDATE upgrades SET track_id=? WHERE track_id=? AND status IN ('downloading','ready','checking')", (new_id, track_id))
                # laufende Downloads dazu: der fertige Download sucht den Titel ueber downloads.track_id
                db.ex("UPDATE downloads SET track_id=? WHERE track_id=? AND status IN ('queued','downloading','importing')", (new_id, track_id))
            else:
                db.ex("UPDATE tracks SET playlist_id=?, file=?, position=NULL, updated=? WHERE id=?", (target["id"], new_rel, now, track_id))
            db.ex("UPDATE nd_marks SET track_id=?, to_file=? WHERE status='pending' AND track_id=? AND to_file=?",
                  (new_id, new_rel, track_id, t["file"]))   # Stern/Bewertung folgen der Datei
            changes.append(tr("nach „{0}“ verschoben", target['name']))
        db.ex("UPDATE tracks SET title=?, artist=?, edited=1, updated=? WHERE id=?", (title, artist, db.now_iso(), new_id))
        for pid, name in {(t["playlist_id"], t["pl"]), (target["id"], target["name"])}:
            await asyncio.to_thread(sync._retag_playlist, pid, name)
            await asyncio.to_thread(sync._write_m3u, pid, name)
    if changes:
        db.event("bearbeitet", tr("„{0} – {1}“: {2}", artist, title, ', '.join(changes)))
        _after_change()
    return {"id": new_id, "changes": changes}


async def add_media(url: str, playlist_id: int) -> dict:
    """Einzelnen Titel (YouTube, SoundCloud oder anderer Link, den yt-dlp kennt) in eine Playlist laden. Der Song ist 'lokal':
    er steht nicht in der Quelle der Playlist und wird deshalb nie automatisch aufgeraeumt."""
    url = check_source_url(url)
    pl = db.one("SELECT * FROM playlists WHERE id=?", (playlist_id,))
    if not pl:
        raise UserError(tr("Bitte eine Ziel-Playlist wählen."))
    _busy()
    async with sync.LOCK:
        dest = settings.playlists_dir / pl["name"]
        dest.mkdir(parents=True, exist_ok=True)
        d = await ytdlp.download(url, dest, pl["name"])
        if not d.ok:
            raise UserError(f"Nicht ladbar: {d.error}")
        sid = d.id or os.path.basename(d.filepath)
        if db.one("SELECT 1 FROM tracks WHERE playlist_id=? AND source_id=? AND status='ok'", (playlist_id, sid)):
            raise UserError(tr("Den Titel gibt es in „{0}“ schon.", pl['name']))
        now = db.now_iso()
        tid = db.ex("""INSERT INTO tracks(playlist_id,source,source_id,url,status,lokal,added,updated) VALUES(?,?,?,?,'pending',1,?,?)
                       ON CONFLICT(playlist_id,source_id) DO UPDATE SET url=excluded.url, lokal=1, updated=excluded.updated""",
                    (playlist_id, ytdlp.source_of(url) if ("youtu" in url or "soundcloud.com" in url) else "link", sid, url, now, now))
        tid = db.one("SELECT id FROM tracks WHERE playlist_id=? AND source_id=?", (playlist_id, sid))["id"]
        await asyncio.to_thread(sync._mark_ok, tid, d.filepath)
        await asyncio.to_thread(sync._retag_playlist, playlist_id, pl["name"])
        await asyncio.to_thread(sync._write_m3u, playlist_id, pl["name"])
    t = db.one("SELECT * FROM tracks WHERE id=?", (tid,))
    db.event("hinzugefügt", tr("{0}: „{1} – {2}“ hinzugefügt", pl['name'], t['artist'], t['title']))
    _after_change()
    return dict(t)


async def _close_upgrades(track_id: int, why: str = "Titel entfernt") -> None:
    """Offene Upgrade-Vorschlaege eines Titels schliessen (Staging aufraeumen, laufenden Download abbrechen)."""
    from . import downloads, upgrades
    # 'checking' (Album-Mitnahme prueft gerade): schliessen, _take_from schreibt dann nichts mehr hinein
    db.ex("UPDATE upgrades SET status='rejected', message=?, decided=? WHERE track_id=? AND status='checking'",
          (why, db.now_iso(), track_id))
    for u in db.q("SELECT * FROM upgrades WHERE track_id=? AND status IN ('ready','downloading')", (track_id,)):
        try:
            if u["status"] == "ready":
                await upgrades.reject(u["id"])
            elif u["download_id"]:
                await downloads.cancel(u["download_id"])
        except (ValueError, downloads.DownloadError):
            pass
        db.ex("UPDATE upgrades SET status='rejected', message=?, decided=? WHERE id=? AND status IN ('ready','downloading')",
              (why, db.now_iso(), u["id"]))


async def delete_track(track_id: int, why: str = "Duplikat", refresh: bool = True) -> str:
    """Einen Eintrag entfernen (z. B. ein Duplikat). Die Datei kommt in den Papierkorb, ausser ein anderer Eintrag nutzt sie
    noch (gemeinsame Album-Datei). Der Eintrag bleibt als 'deleted' stehen (auch lokale): so kann das Wiederherstellen aus
    dem Papierkorb ihn wieder verknuepfen, und der Sync laedt Titel aus der Quelle nicht neu. Offene Upgrade-Vorschlaege
    des Titels werden geschlossen (sonst liefe ein spaeteres "Ersetzen" auf einen geloeschten Titel)."""
    t = db.one("SELECT t.*, p.name AS pl FROM tracks t JOIN playlists p ON p.id=t.playlist_id WHERE t.id=?", (track_id,))
    if not t or t["status"] != "ok":
        raise UserError(tr("Nur vorhandene Titel lassen sich entfernen."))
    _busy()
    if db.one("SELECT 1 FROM upgrades WHERE track_id=? AND status='replacing'", (track_id,)):
        raise UserError(tr("Der Titel wird gerade ersetzt. Bitte danach erneut versuchen."))
    await _close_upgrades(track_id)
    async with sync.LOCK:
        # neu lesen: waehrend des Wartens kann Ersetzen/Rueckgaengig die Datei getauscht haben (mit dem alten Pfad bliebe
        # die jetzige Datei unverwaltet liegen)
        cur = db.one("SELECT file, status FROM tracks WHERE id=?", (track_id,))
        if not cur or cur["status"] != "ok" or cur["file"] != t["file"]:
            raise UserError(tr("Der Titel hat sich inzwischen geändert, bitte erneut versuchen."))
        shared = t["file"] and (not library.is_playlist_file(t["file"])   # Datei aus einem Album: bleibt dort
                                or db.one("SELECT 1 FROM tracks WHERE file=? AND id<>? AND status='ok'", (t["file"], track_id)))
        trashed = None
        if t["file"] and not shared:
            trashed = await asyncio.to_thread(library.to_trash, t["file"], tr("entfernt aus {0} ({1})", t['pl'], why), track_id)
        db.ex("UPDATE tracks SET status='deleted', file=NULL, reason='von Hand entfernt', updated=? WHERE id=?", (db.now_iso(), track_id))
        await asyncio.to_thread(sync._write_m3u, t["playlist_id"], t["pl"])
    data = db.kv_get("duplicates") or {}
    groups = [[i for i in g if i != track_id] for g in data.get("groups") or []]
    db.kv_set("duplicates", {**data, "groups": [g for g in groups if len(g) > 1]})
    db.event("entfernt", tr("{0}: „{1} – {2}“ entfernt", t['pl'], t['artist'], t['title']) + (tr(" (Datei bleibt: Album oder anderer Eintrag nutzt sie)") if shared else ""))
    if refresh:   # refresh=False: der Aufrufer loescht mehrere und frischt Navidrome danach einmal auf
        _after_change()
    return tr("„{0} – {1}“ aus {2} entfernt", t['artist'], t['title'], t['pl']) + (
        tr(", Datei im Papierkorb.") if trashed else tr(" (Datei bleibt: Album oder anderer Eintrag nutzt sie).") if shared else tr(" (Datei fehlte schon)."))


async def import_list(text: str, playlist_id: int, new_name: str = "") -> dict:
    """Pasted or uploaded track list (one "Artist - Title" per line or a CSV export) into a playlist. The tracks are 'lokal'
    (never cleaned up by the sync) and are found on YouTube during the next sync, which starts right away."""
    items, skipped = listsrc.parse_list(text)
    if not items:
        raise UserError(tr("Keine Titel erkannt. Eine Zeile je Titel („Künstler - Titel“) oder eine CSV mit Spalten für Titel und Künstler."))
    if new_name.strip():
        playlist_id = await add_playlist(new_name, "", own=True)
    pl = db.one("SELECT * FROM playlists WHERE id=?", (playlist_id,))
    if not pl:
        raise UserError(tr("Bitte eine Ziel-Playlist wählen."))
    now = db.now_iso()
    start = (db.one("SELECT MAX(position) AS m FROM tracks WHERE playlist_id=?", (playlist_id,))["m"] or 0) + 1
    added = dup = 0
    for i, it in enumerate(items):
        if db.one("SELECT 1 FROM tracks WHERE playlist_id=? AND source_id=?", (playlist_id, it["id"])):
            dup += 1
            continue
        db.ex("""INSERT INTO tracks(playlist_id,source,source_id,url,title,artist,channel,duration,position,status,lokal,added,updated)
                 VALUES(?,?,?,NULL,?,?,?,?,?,'pending',1,?,?)""",
              (playlist_id, "liste", it["id"], it["title"], it["artist"], it["artist"], it["duration"], start + i, now, now))
        added += 1
    db.event("playlist", tr("{0}: {1} Titel aus einer Liste übernommen", pl["name"], added))
    if added:
        scheduler.trigger("sync")
    return {"name": pl["name"], "id": playlist_id, "added": added, "dup": dup, "skipped": skipped}
