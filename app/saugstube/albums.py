"""Fertige Usenet-Releases einlesen und als ganzes Album ablegen (Entscheidung 3 des Nutzers).

Ziel: Saugstube-Alben/<Albumkuenstler>/<Album> (<Jahr>)/<NN> - <Titel>.<ext>
- FLAC (und andere verlustfreie Formate) -> Opus 256 kbit/s (Entscheidung 2), Tags und eingebettetes Cover bleiben erhalten.
- MP3 und andere verlustbehaftete Formate werden unveraendert kopiert.
- Ein Cover-Bild aus dem Release (cover/folder/front.jpg, sonst das groesste Bild) kommt als cover.jpg dazu (Navidrome nutzt es).
Alles wird erst unter einem temporaeren Namen geschrieben und dann per os.replace an seinen Platz gebracht.
"""
import base64
import difflib
import logging
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import mutagen
from mutagen.flac import FLAC, Picture

from .config import settings
from .i18n import tr

log = logging.getLogger("saugstube.albums")
AUDIO_IN = (".flac", ".mp3", ".m4a", ".ogg", ".opus", ".wav", ".aiff", ".aif", ".alac", ".ape", ".wv")
LOSSLESS = (".flac", ".wav", ".aiff", ".aif", ".alac", ".ape", ".wv")
IMAGES = (".jpg", ".jpeg", ".png")
BAD_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


class ImportError_(RuntimeError):
    pass


def safe(name: str, fallback: str = "Unbekannt", limit: int = 120) -> str:
    name = BAD_CHARS.sub("_", (name or "").strip()).strip(" .")
    return (name or fallback)[:limit].rstrip(" .") or fallback


def release_format(title: str) -> tuple[str | None, int]:
    """Format aus dem Release-Namen raten: (Anzeige, Stufe des Qualitaets-Strangs)."""
    t = (title or "").lower()
    if re.search(r"flac|lossless|\balac\b|\bwav\b|24[ -]?bit|16[ -]?bit|hi-?res", t):
        return "FLAC", 4
    if re.search(r"\b320\b|320 ?kbps|cbr ?320", t):
        return "MP3 320", 3
    if re.search(r"\bv0\b|\bvbr\b", t):
        return "MP3 V0", 2
    if "mp3" in t:
        return "MP3", 2
    return None, 0


@dataclass
class Track:
    src: Path
    artist: str = ""
    albumartist: str = ""
    album: str = ""
    year: str = ""
    title: str = ""
    number: int = 0
    disc: int = 0
    length: float = 0.0
    dest: Path | None = None


@dataclass
class Release:
    album_dir: Path
    artist: str
    album: str
    year: str
    tracks: list[Track] = field(default_factory=list)
    fmt: str = ""
    replaced: dict[str, str] = field(default_factory=dict)   # import_release: Zielpfad (relativ) -> Papierkorb-Pfad der ersetzten Datei


def _first(tags, *keys) -> str:
    for k in keys:
        v = tags.get(k) if tags else None
        if v:
            return str(v[0]).strip()
    return ""


def _num(v: str) -> int:
    m = re.match(r"\d+", v or "")
    return int(m.group()) if m else 0


def read_track(path: Path) -> Track | None:
    try:
        f = mutagen.File(path, easy=True)
    except Exception:  # noqa: BLE001
        return None
    if f is None:
        return None
    tags = f.tags or {}
    t = Track(path, artist=_first(tags, "artist"), albumartist=_first(tags, "albumartist", "album_artist", "artist"),
              album=_first(tags, "album"), year=_first(tags, "date", "originaldate", "year")[:4], title=_first(tags, "title") or path.stem,
              number=_num(_first(tags, "tracknumber")), disc=_num(_first(tags, "discnumber")),
              length=float(getattr(f.info, "length", 0) or 0))
    return t


def find_audio(folder: Path) -> list[Path]:
    return sorted(p for p in folder.rglob("*") if p.is_file() and p.suffix.lower() in AUDIO_IN
                  and not _is_sample(p, folder) and not p.name.startswith("."))


def _is_sample(p: Path, root: Path) -> bool:
    """Scene-Sample (Ordner "Sample(s)" oder Name "...-sample"), nicht jeder Titel mit "sample" im Namen ("Sample in a Jar")."""
    if any(part.lower() in ("sample", "samples") for part in p.relative_to(root).parts[:-1]):
        return True
    return bool(re.search(r"(?i)(^|[-_.])sample$|^sample[-_.]", p.stem))


def plan_release(src: Path) -> Release:
    files = find_audio(src)
    if not files:
        raise ImportError_(f"Keine Audiodateien in {src.name}")
    tracks = [t for t in (read_track(p) for p in files) if t]
    if not tracks:
        raise ImportError_(tr("Audiodateien in {0} nicht lesbar", src.name))
    # Albumkuenstler/Album: haeufigster Wert, sonst aus dem Ordnernamen
    def common(attr):
        vals = [getattr(t, attr) for t in tracks if getattr(t, attr)]
        return max(set(vals), key=vals.count) if vals else ""
    artist, album, year = common("albumartist"), common("album"), common("year")
    if not album:
        m = re.match(r"(.+?) - (.+?)(?: \((\d{4})\))?(?:[ \[(].*)?$", src.name)
        artist, album, year = (artist or (m.group(1) if m else "")), (m.group(2) if m else src.name), (year or (m.group(3) if m else "") or "")
    folder = safe(album) + (f" ({year})" if year else "")
    album_dir = settings.albums_dir / safe(artist, "Various Artists") / folder
    multi_disc = len({t.disc for t in tracks if t.disc}) > 1
    lossless = any(t.src.suffix.lower() in LOSSLESS for t in tracks)
    for i, t in enumerate(sorted(tracks, key=lambda x: (x.disc, x.number, x.src.name)), start=1):
        n = t.number or i
        prefix = f"{t.disc}-{n:02d}" if multi_disc and t.disc else f"{n:02d}"
        ext = ".opus" if t.src.suffix.lower() in LOSSLESS else t.src.suffix.lower()
        t.dest = album_dir / f"{prefix} - {safe(t.title, t.src.stem, 150)}{ext}"
    return Release(album_dir, artist or "Various Artists", album, year, tracks, tr("Opus 256 (aus FLAC)") if lossless else tracks[0].src.suffix[1:].upper())


def _flac_pictures(src: Path) -> list[Picture]:
    try:
        return list(FLAC(src).pictures) if src.suffix.lower() == ".flac" else []
    except Exception:  # noqa: BLE001
        return []


def convert_to_opus(src: Path, dest: Path) -> None:
    tmp = dest.with_name(f".{dest.name}.tmp")
    cmd = ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", str(src), "-map", "0:a:0", "-c:a", "libopus",
           "-b:a", "256k", "-vbr", "on", "-map_metadata", "0", "-f", "ogg", str(tmp)]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    if r.returncode:
        tmp.unlink(missing_ok=True)
        raise ImportError_(f"ffmpeg: {r.stderr.strip()[-300:] or tr('Fehler')}")
    pics = _flac_pictures(src)
    if pics:   # Cover in Ogg Opus: METADATA_BLOCK_PICTURE (base64 eines FLAC-Bildblocks)
        o = mutagen.File(tmp)
        if o is not None:
            o["metadata_block_picture"] = [base64.b64encode(p.write()).decode("ascii") for p in pics[:1]]
            o.save()
    os.replace(tmp, dest)


def _cover(src_dir: Path) -> Path | None:
    imgs = [p for p in src_dir.rglob("*") if p.is_file() and p.suffix.lower() in IMAGES]
    for name in ("cover", "folder", "front"):
        for p in imgs:
            if p.stem.lower() == name:
                return p
    return max(imgs, key=lambda p: p.stat().st_size) if imgs else None


def _better_than_existing(t: Track) -> bool:
    """Liegt am Ziel schon eine Datei (anderes Release desselben Albums), ist die neue Quelle dann besser? Nur eine hoehere
    Qualitaetsstufe zaehlt (V0 -> 320, MP3 -> FLAC); gleich gut oder schlechter: die vorhandene bleibt (erneuter Import harmlos).
    FLAC wird ohnehin zu Opus 256 wie die vorhandene .opus, dort nie ersetzen."""
    from . import library, quality
    if t.dest.suffix == ".opus" and t.src.suffix.lower() in LOSSLESS:
        return False
    return quality.level(*library.info(t.src)) > quality.level(*library.info(t.dest))


def import_release(src: Path) -> Release:
    """Release einlesen und ablegen. Vorhandene Zieldateien bleiben, ausser die neue Quelle ist eine Qualitaetsstufe besser:
    dann kommt die alte in den Papierkorb (rel.replaced), sonst zeigte ein Upgrade still auf die alte, schlechtere Datei und das
    Staging mit der besseren wurde geloescht (Review 2026-12-24)."""
    from . import library
    rel = plan_release(src)
    rel.album_dir.mkdir(parents=True, exist_ok=True)
    for t in rel.tracks:
        if t.dest.exists():
            if not _better_than_existing(t):
                continue
            relpath = library.rel(t.dest)
            trashed = library.to_trash(relpath, f"ersetzt durch besseres Release {src.name}"[:300])
            if trashed:
                rel.replaced[relpath] = trashed
        if t.dest.suffix == ".opus" and t.src.suffix.lower() in LOSSLESS:
            convert_to_opus(t.src, t.dest)
        else:
            tmp = t.dest.with_name(f".{t.dest.name}.tmp")
            shutil.copy2(t.src, tmp)
            os.replace(tmp, t.dest)
    cover = _cover(src)
    if cover and not (rel.album_dir / "cover.jpg").exists() and cover.suffix.lower() in (".jpg", ".jpeg"):
        tmp = rel.album_dir / ".cover.jpg.tmp"
        shutil.copy2(cover, tmp)
        os.replace(tmp, rel.album_dir / "cover.jpg")
    return rel


def _norm(s: str) -> str:
    s = re.sub(r"(?i)\s*[\(\[][^\)\]]*(official|video|audio|lyrics?|visuali[sz]er|4k|hq|hd|free ?d(own)?l(oad)?|remaster(ed)?[^\)\]]*)[^\)\]]*[\)\]]", "", s or "")
    return re.sub(r"[\W_]+", " ", s).strip().lower()


def match_track(tracks: list[Track], title: str, duration: float | None = None, artist: str = "") -> Track | None:
    """Gesuchten Titel im Release finden: Titel-Aehnlichkeit, Laenge (+-10 s bzw. 5 %) als Bestaetigung."""
    want = _norm(title)
    if artist:
        want = _norm(re.sub(rf"(?<!\w){re.escape(artist)}(?!\w)", "", title, flags=re.I)) or want
    best, best_score = None, 0.0
    for t in tracks:
        score = difflib.SequenceMatcher(None, want, _norm(t.title)).ratio()
        nt = _norm(t.title)
        if want and nt and (want in nt or (len(nt) >= 4 and nt in want)):   # "stolen dance" in "milky chance stolen dance"
            score = max(score, 0.85)
        if score < 0.6:
            continue   # die Laenge bestaetigt nur: "Love Takes Over" passte sonst ueber die Laenge zu "Your Love Is My Drug"
        if duration and t.length:
            ok = abs(t.length - duration) <= max(10.0, duration * 0.05)
            score += 0.15 if ok else -0.3
        if score > best_score:
            best, best_score = t, score
    return best if best_score >= 0.6 else None
