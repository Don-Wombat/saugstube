"""Dateien im Musikordner: Tags vereinheitlichen, Audio-Angaben lesen, .m3u schreiben, Papierkorb.

Regel: Dateien, die Navidrome liest, nie halb schreiben (temporaere Datei + os.replace).
"""
import logging
import os
import re
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import mutagen
from mutagen.flac import FLAC
from mutagen.id3 import TALB, TPE2
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis

from . import db
from .config import settings
from .i18n import tr

log = logging.getLogger("saugstube.library")
AA = "Various Artists"
ID_RE = re.compile(r"\[([^\]\[]+)\]\.[A-Za-z0-9]+$")
PARTIAL = (".part", ".ytdl", ".temp", ".tmp")
AUDIO = (".opus", ".m4a", ".mp3", ".flac", ".ogg", ".webm", ".aac", ".wav")


def rel(path: str | Path) -> str:
    """Pfad relativ zum Musikordner (so steht er in der DB)."""
    return os.path.relpath(Path(path), settings.music_dir)


def absolute(relpath: str) -> Path:
    p = (settings.music_dir / relpath).resolve()
    if not str(p).startswith(str(settings.music_dir.resolve()) + os.sep):
        raise ValueError(tr("Pfad ausserhalb des Musikordners: {0}", relpath))
    return p


def id_from_name(name: str) -> str | None:
    """'<Kuenstler> - <Titel> [ID].ext' -> ID (auch IDs mit fuehrendem '-')."""
    m = ID_RE.search(name)
    return m.group(1) if m else None


def audio_files(folder: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    return sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in AUDIO and not p.name.endswith(PARTIAL))


def facts(path: Path) -> tuple[float | None, int | None]:
    """(Laenge in s, Groesse in Byte) einer Datei."""
    try:
        size = path.stat().st_size
    except OSError:
        return None, None
    try:
        f = mutagen.File(path)
        length = round(f.info.length, 1) if f is not None and getattr(f.info, "length", 0) else None
    except Exception:  # noqa: BLE001
        length = None
    return length, size


def _save(f, path: Path) -> None:
    """Geaenderte Tags speichern, ohne die Datei halb geschrieben stehen zu lassen: in eine Kopie schreiben, dann os.replace."""
    tmp = path.with_name(f".{path.name}.tmp")
    shutil.copy2(path, tmp)
    try:
        f.save(str(tmp))
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def is_playlist_file(relpath: str | None) -> bool:
    """Liegt die Datei im eigenen Playlist-Ordner? Nur solche Dateien gehoeren der Playlist allein. Titel koennen auch auf
    eine Datei in einem Album zeigen (Upgrade ueber ein Album, Usenet-Album): die bleibt beim Aufraeumen, Entfernen und
    Verschieben an ihrem Platz, sonst fehlte dem Album in Navidrome ein Titel."""
    return bool(relpath) and relpath.startswith(settings.playlists_name + "/")


def set_tags(path: Path, artist: str, title: str) -> bool:
    """Kuenstler/Titel schreiben, ohne die Datei halb geschrieben stehen zu lassen: Kopie bearbeiten, dann os.replace.
    True = geaendert."""
    if tags(path) == (artist, title):
        return False
    tmp = path.with_name(f".{path.name}.tmp")
    shutil.copy2(path, tmp)
    try:
        f = mutagen.File(tmp, easy=True)
        if f is None:
            raise ValueError(f"Kein Audio: {path.name}")
        if f.tags is None:
            f.add_tags()
        f.tags["artist"], f.tags["title"] = [artist], [title]
        f.save()
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return True


def info(path: Path) -> tuple[str | None, int | None]:
    """(Format, Bitrate in kbit/s) fuer den Qualitaets-Strang."""
    try:
        f = mutagen.File(path)
    except Exception:  # noqa: BLE001
        return None, None
    if f is None:
        return None, None
    fmt = {"OggOpus": "opus", "MP4": "aac", "MP3": "mp3", "FLAC": "flac", "OggVorbis": "vorbis",
           "WAVE": "wav", "AIFF": "aiff", "WavPack": "wavpack", "MonkeysAudio": "ape"}.get(type(f).__name__, type(f).__name__.lower())
    if fmt == "aac" and getattr(f.info, "codec", "").startswith("alac"):
        fmt = "alac"
    br = getattr(f.info, "bitrate", 0) or 0
    if not br and getattr(f.info, "length", 0):   # Opus: mutagen kennt keine Bitrate, aus Groesse und Laenge schaetzen
        br = int(path.stat().st_size * 8 / f.info.length)
    return fmt, round(br / 1000) if br else None


def _norm(s: str) -> str:
    s = re.sub(r"(?i)\s*(-\s*topic|vevo|official|music)\s*$", "", s or "")
    return re.sub(r"[\W_]+", "", s).lower()


def tags(path: Path) -> tuple[str, str]:
    """(Kuenstler, Titel) aus der Datei."""
    try:
        f = mutagen.File(path, easy=True)
    except Exception:  # noqa: BLE001
        return "", ""
    if f is None or f.tags is None:
        return "", ""
    return (f.tags.get("artist") or [""])[0], (f.tags.get("title") or [""])[0]


def fix_swapped(path: Path, channel: str) -> bool:
    """Videos im Schema 'Titel - Kuenstler' bekommen Kuenstler und Titel vertauscht (Teil vor ' - ' gilt als Kuenstler).
    Ist der Titel der Kanalname und der Kuenstler nicht, tauschen. True = getauscht."""
    if not channel:
        return False
    f = mutagen.File(path, easy=True)
    if f is None or f.tags is None:
        return False
    a, t = (f.tags.get("artist") or [""])[0], (f.tags.get("title") or [""])[0]
    if a and t and _norm(t) == _norm(channel) and _norm(a) != _norm(channel):
        f.tags["artist"], f.tags["title"] = [t], [a]
        _save(f, path)
        return True
    return False


def retag(path: Path, album: str, album_artist: str = AA) -> bool:
    """Album, Album-Kuenstler setzen, Datum entfernen (sonst wird in Navidrome jeder Song ein eigenes Album). True = geaendert."""
    f = mutagen.File(path)
    if f is None:
        return False
    dirty = False
    if isinstance(f, MP4):
        if f.tags is None:
            f.add_tags()
        t = f.tags
        for k, v in (("\xa9alb", album), ("aART", album_artist)):
            if t.get(k) != [v]:
                t[k] = [v]
                dirty = True
        if "\xa9day" in t:
            del t["\xa9day"]
            dirty = True
    elif isinstance(f, (OggOpus, OggVorbis, FLAC)):
        if f.tags is None:
            f.add_tags()
        t = f.tags
        for k, v in (("album", album), ("albumartist", album_artist)):
            if t.get(k) != [v]:
                t[k] = [v]
                dirty = True
        for k in ("album_artist", "date", "year", "originaldate", "releasedate"):
            if k in t:
                del t[k]
                dirty = True
    elif isinstance(f, MP3):
        if f.tags is None:
            f.add_tags()
        t = f.tags
        if str(t.get("TALB", "")) != album:
            t.add(TALB(encoding=3, text=album))
            dirty = True
        if str(t.get("TPE2", "")) != album_artist:
            t.add(TPE2(encoding=3, text=album_artist))
            dirty = True
        for k in ("TDRC", "TYER", "TDRL", "TDOR", "TORY", "TDAT"):
            if k in t:
                t.delall(k)
                dirty = True
    if dirty:
        _save(f, path)
    return dirty


def write_atomic(path: Path, text: str) -> bool:
    """Nur schreiben, wenn sich etwas aendert; ueber temporaere Datei + os.replace. True = geaendert."""
    try:
        if path.read_text(encoding="utf-8") == text:
            return False
    except FileNotFoundError:
        pass
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
    return True


def m3u_text(tracks: list[dict], m3u_dir: Path) -> str:
    """Eintraege relativ zum Ordner der .m3u (Navidrome loest sie in seinem Mount auf, auch '../Saugstube-Alben/...')."""
    lines = ["#EXTM3U"]
    for t in tracks:
        if not t.get("file"):
            continue
        name = " - ".join(x for x in (t.get("artist"), t.get("title")) if x) or Path(t["file"]).stem
        lines.append(f"#EXTINF:{int(t['duration'] or -1)},{name.replace(chr(10), ' ')}")
        lines.append(os.path.relpath(settings.music_dir / t["file"], m3u_dir))
    return "\n".join(lines) + "\n"


def write_m3u(playlist: str, tracks: list[dict]) -> bool:
    d = settings.playlists_dir
    return write_atomic(d / f"{playlist}.m3u", m3u_text(tracks, d))


# --- Papierkorb -----------------------------------------------------------------------
def to_trash(relpath: str, reason: str, track_id: int | None = None) -> str | None:
    """Datei in den Papierkorb verschieben (gleicher Mount: mv). Gibt den Papierkorb-Pfad (relativ) zurueck."""
    src = absolute(relpath)
    if not src.exists():
        return None
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    inner = Path(relpath).relative_to(settings.playlists_name) if relpath.startswith(settings.playlists_name + "/") else Path(relpath)
    dest, n = settings.trash_dir / stamp / inner, 1
    while dest.exists():   # derselbe Pfad zweimal in einer Sekunde (Album-Datei ersetzt, gleich darauf Rueckgaengig): nie ueberschreiben
        n += 1
        dest = settings.trash_dir / f"{stamp}-{n}" / inner
    dest.parent.mkdir(parents=True, exist_ok=True)
    (settings.trash_dir / ".ndignore").touch(exist_ok=True)   # doppelt haelt besser: Navidrome uebergeht den Ordner sicher
    shutil.move(str(src), str(dest))
    purge = db.iso(datetime.now(timezone.utc) + timedelta(days=settings.trash_days))
    db.ex("INSERT INTO trash(track_id,orig_path,trash_path,reason,deleted,purge_after) VALUES(?,?,?,?,?,?)",
          (track_id, relpath, rel(dest), reason, db.now_iso(), purge))
    return rel(dest)


def restore(trash_id: int) -> str:
    row = db.one("SELECT * FROM trash WHERE id=? AND restored IS NULL", (trash_id,))
    if not row:
        raise ValueError(tr("Eintrag nicht im Papierkorb"))
    src, dest = absolute(row["trash_path"]), absolute(row["orig_path"])
    if not src.exists():   # vorher roher OSError samt vollem Pfad in der Zeile (Klick-Audit 2026-12-25)
        raise ValueError(tr("Datei fehlt im Papierkorb (von Hand gelöscht?)"))
    if dest.exists():
        raise ValueError(tr("Am alten Platz liegt schon eine Datei: {0}", row['orig_path']))
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dest))
    db.ex("UPDATE trash SET restored=? WHERE id=?", (db.now_iso(), trash_id))
    return row["orig_path"]


def purge_trash() -> int:
    n = 0
    for row in db.q("SELECT * FROM trash WHERE restored IS NULL AND purge_after <= ?", (db.now_iso(),)):
        try:
            absolute(row["trash_path"]).unlink(missing_ok=True)
        except (OSError, ValueError) as e:
            log.warning("Papierkorb: %s nicht geloescht: %s", row["trash_path"], e)
            continue
        db.ex("DELETE FROM trash WHERE id=?", (row["id"],))
        n += 1
    # leere Zeitstempel-Ordner wegraeumen
    if settings.trash_dir.is_dir():
        for d in sorted(settings.trash_dir.rglob("*"), key=lambda p: len(p.parts), reverse=True):
            if d.is_dir() and not any(d.iterdir()):
                d.rmdir()
    return n
