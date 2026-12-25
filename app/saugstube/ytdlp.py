"""yt-dlp-Aufrufe: Playlist flach auflisten, einzelne Titel laden, Metadaten holen, YouTube-Suche, Ersatz bewerten.

Erfahrungen mit yt-dlp (nicht neu herausfinden):
- Nur die oberste Ebene laden (--flat-playlist), Eintraege, die selbst Playlists sind (SoundCloud /sets/, YouTube list=),
  verwerfen. In den SoundCloud-Likes stecken gelikte Sets, gewollt sind nur einzeln gelikte Tracks.
- Album = Playlistname, Album-Kuenstler "Various Artists", kein Datum: sonst bildet Navidrome je Song ein Album.
- Kuenstler = native Angabe > Teil vor " - " > Uploader; Titel ohne "(Official Music Video)", "[FREE DL]" usw.
- IDs beginnen bei YouTube oft mit "-": immer als eigenes Argument nach den Optionen bzw. als URL uebergeben.
"""
import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass

from .config import settings
from .tools import ytdlp_bin
from .i18n import tr

log = logging.getLogger("saugstube.ytdlp")
NESTED = re.compile(r"(/sets/|[?&]list=)")
JUNK_RE = r"(?i)\s*[\(\[][^\)\]]*(official|video|audio|lyrics?|visuali[sz]er|4k|hq|hd|free ?d(own)?l(oad)?)[^\)\]]*[\)\]]"
JUNK = re.compile(JUNK_RE)
# Andere Fassungen, die die Ersatzsuche verwirft (ausser das Original ist selbst so eine)
BAD = [r"\blive\b", r"\bcover\b", r"karaoke", r"instrumental", r"sped ?up", r"slowed", r"nightcore",
       r"reverb", r"\b8d\b", r"reaction", r"session", r"acoustic", r"tutorial", r"\bremix\b",
       r"top of the pops", r"\bconcert\b", r"\bunplugged\b", r"\bmashup\b"]
STOP = {"feat", "the", "and", "remix", "mix", "original", "edit"}


class YtdlpError(RuntimeError):
    pass


@dataclass
class Entry:
    id: str
    url: str
    title: str = ""
    artist: str = ""
    duration: float | None = None
    source: str = "youtube"


def source_of(url: str) -> str:
    return "soundcloud" if "soundcloud.com" in (url or "") else "youtube"


def _none(v) -> bool:
    return v in ("", "NA", "None", None)


def _env() -> dict:
    cache = settings.data_dir / "cache"
    # Container runs without a home folder: yt-dlp's caches go to the data volume
    return dict(os.environ, HOME="/tmp", XDG_CACHE_HOME=str(cache))


def _base() -> list[str]:
    # JavaScript for YouTube's challenges runs in Node.js (the image has no deno: its bundled libraries carry known
    # vulnerabilities). yt-dlp only enables deno by default, so name the runtime.
    args = ["--no-warnings", "--cache-dir", str(settings.data_dir / "cache" / "yt-dlp"), "--js-runtimes", "node"]
    if settings.cookies_file.is_file() and settings.cookies_file.stat().st_size:
        args += ["--cookies", str(settings.cookies_file)]
    return args


async def call(*args: str, timeout: float = 900) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(ytdlp_bin(), *_base(), *args, stdin=asyncio.subprocess.DEVNULL,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=_env())
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        proc.kill()
        await proc.wait()
        raise
    return proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


def reason(stderr: str) -> str:
    """Fehlermeldung von yt-dlp in einen kurzen deutschen Grund uebersetzen."""
    s = stderr.lower()
    for needle, text in (("drm", tr("DRM-geschützt (SoundCloud Go+/Label)")),
                         ("private video", "privat"),
                         ("confirm your age", tr("altersbeschränkt (Cookies nötig)")),
                         ("not a bot", tr("Bot-Prüfung (Cookies nötig)")),
                         ("copyright", tr("wegen Urheberrechtsbeschwerde entfernt")),
                         ("has been removed", tr("gelöscht")),
                         ("account associated with this video has been terminated", tr("gelöscht (Kanal gesperrt)")),
                         ("not available in your country", tr("Ländersperre")),
                         ("not made this video available in your country", tr("Ländersperre")),
                         ("blocked it in your country", tr("Ländersperre")),
                         ("video is not available", tr("nicht verfügbar (Sperre)")),
                         ("video unavailable", tr("nicht verfügbar")),
                         ("404", tr("nicht gefunden (404)"))):
        if needle in s:
            return text
    errs = [ln for ln in stderr.splitlines() if ln.startswith("ERROR")]
    return (errs[-1] if errs else stderr.strip().splitlines()[-1] if stderr.strip() else tr("unbekannter Fehler"))[:200]


class Entries(list):
    """Liste der Eintraege; partial nennt den Grund, wenn yt-dlp mit Fehler endete (z. B. Folgeseite nicht geladen):
    dann fehlen womoeglich Eintraege, und der Aufrufer darf nichts als entfernt werten."""
    partial: str = ""


async def list_top(url: str) -> tuple[list[Entry], int]:
    """Oberste Ebene einer Playlist. Gibt (Eintraege, Zahl verworfener Unter-Playlists). Wirft YtdlpError, wenn nichts kam:
    dann darf der Aufrufer nichts aufraeumen. Kam etwas, aber yt-dlp meldete einen Fehler, ist entries.partial gesetzt."""
    try:
        rc, out, err = await call("--flat-playlist", "--ignore-errors", "-J", url, timeout=900)
    except (asyncio.TimeoutError, OSError) as e:   # haengt/startet nicht: wie "nicht abrufbar", nicht der ganze Sync bricht ab
        raise YtdlpError(tr("Liste nicht abrufbar: {0}", _stuck(e))) from e
    try:
        data = json.loads(out) if out.strip() else {}
    except json.JSONDecodeError:
        data = {}
    entries, nested, src = Entries(), 0, source_of(url)
    for e in data.get("entries") or []:
        if not e or _none(e.get("id")):
            continue
        u = e.get("url") or e.get("webpage_url") or ""
        if NESTED.search(u) or e.get("_type") == "playlist":
            nested += 1
            continue
        if src == "youtube" and not u.startswith("http"):
            u = f"https://www.youtube.com/watch?v={e['id']}"
        artist = e.get("artist") or e.get("channel") or e.get("uploader") or ""
        entries.append(Entry(str(e["id"]), u, e.get("title") or "", re.sub(r"\s*-\s*Topic$", "", artist),
                             None if _none(e.get("duration")) else float(e["duration"]), src))
    if not entries:
        raise YtdlpError(tr("Liste leer oder nicht abrufbar: {0}", reason(err) if err.strip() else tr("keine Einträge")))
    if rc != 0:   # --ignore-errors: Teilantwort; ohne Kennzeichen kaemen die fehlenden Titel in den Papierkorb
        entries.partial = reason(err) if err.strip() else tr("yt-dlp endete mit {0}", rc)
    return entries, nested


@dataclass
class Download:
    ok: bool
    filepath: str = ""
    id: str = ""
    error: str = ""


def _literal(text: str) -> str:
    """Fester Text als yt-dlp-Vorlage: ein leeres Feld mit Standardwert (ein nackter Name waere ein Feldname).
    `:` wird maskiert, sonst trennt yt-dlp `--parse-metadata FROM:TO` am Doppelpunkt im Namen."""
    return "%(_saug_none|" + re.sub(r"[()%|\\]", "", text).replace(":", "\\:") + ")s"


def _meta_args(album: str, album_artist: str = "Various Artists") -> list[str]:
    return ["--parse-metadata", "title:(?P<p_artist>.+?) - (?P<p_title>.+)",
            "--parse-metadata", "%(artist,p_artist,uploader)s:%(meta_artist)s",
            "--parse-metadata", "%(p_title,track,title)s:%(meta_title)s",
            "--replace-in-metadata", "meta_title,meta_artist", JUNK_RE, "",
            "--parse-metadata", f"{_literal(album)}:%(meta_album)s",
            "--parse-metadata", f"{_literal(album_artist)}:%(meta_album_artist)s",
            "--parse-metadata", ":(?P<meta_date>)"]


async def download(url: str, dest_dir, album: str) -> Download:
    """Einen Titel als bestes Audio ohne Umkodieren laden (YouTube -> opus, SoundCloud -> meist m4a)."""
    try:
        rc, out, err = await _download(url, dest_dir, album)
    except (asyncio.TimeoutError, OSError) as e:   # ein haengender Titel darf den Sync nicht abbrechen
        return Download(False, error=_stuck(e))
    for line in reversed(out.splitlines()):
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if d.get("filepath") and os.path.isfile(d["filepath"]):
            return Download(True, d["filepath"], str(d.get("id") or ""))
    return Download(False, error=reason(err or out))


async def _download(url: str, dest_dir, album: str) -> tuple[int, str, str]:
    # % im Pfad (Playlist "100% Techno") waere in der Ausgabevorlage ein Formatzeichen
    dest = str(dest_dir).replace("%", "%%")
    return await call(
        "--no-playlist", "--no-overwrites", "--no-progress",
        "--format", "bestaudio/best", "--extract-audio",
        *_meta_args(album),
        "--embed-metadata", "--embed-thumbnail", "--convert-thumbnails", "jpg",
        "--sleep-requests", "1",
        "--windows-filenames", "--trim-filenames", "180",
        "-o", f"{dest}/%(meta_artist,uploader|Unbekannt)s - %(meta_title,title)s [%(id)s].%(ext)s",
        "--print", "after_move:%(.{id,filepath})j",
        "--", url, timeout=1800)


def _stuck(e: BaseException) -> str:
    return tr("Zeitüberschreitung (yt-dlp hängt)") if isinstance(e, asyncio.TimeoutError) else tr("yt-dlp startet nicht: {0}", e)[:200]


async def metadata(url: str) -> tuple[str, str, float | None]:
    """Kuenstler, Titel, Laenge eines Einzeltitels, auch bei DRM (--ignore-no-formats-error)."""
    try:
        rc, out, err = await call("--ignore-no-formats-error", "--skip-download", "--no-playlist", "-J", "--", url, timeout=180)
        d = json.loads(out)
    except (json.JSONDecodeError, asyncio.TimeoutError, OSError):
        return "", "", None
    artist = d.get("artist") or d.get("uploader") or ""
    title = d.get("track") or d.get("title") or ""
    return (re.sub(r"\s*-\s*Topic$", "", artist), title, None if _none(d.get("duration")) else float(d["duration"]))


async def search(query: str, n: int = 10, prefix: str = "ytsearch") -> list[dict]:
    """YouTube (ytsearch) oder SoundCloud (scsearch), flach: id, url, title, duration, channel/uploader."""
    try:
        rc, out, err = await call("--flat-playlist", "-J", f"{prefix}{n}:{query}", timeout=180)
        return [e for e in (json.loads(out).get("entries") or []) if e]
    except (json.JSONDecodeError, asyncio.TimeoutError, OSError):
        return []


def _words(s: str) -> list[str]:
    return [w for w in re.findall(r"[^\W_]{3,}", s.lower()) if w not in STOP]


def query_for(artist: str, title: str) -> str:
    return title if artist and artist.lower() in title.lower() else f"{artist} {title}".strip()


def pick_candidates(artist: str, title: str, duration: float | None, results: list[dict], orig_id: str = "", n: int = 3) -> list[str]:
    """Ersatz bewerten: Laenge max. 10 s bzw. 5 % daneben, >= 60 % der Titelwoerter, keine andere Fassung
    (ausser das Original ist eine). Vorrang: '- Topic'-Kanal, dann Kanal des Kuenstlers, dann Suchreihenfolge.
    Without a known length (pasted lists) only plausible song lengths count (45 s to 20 min)."""
    title = JUNK.sub("", title).strip()
    need = _words(re.sub(re.escape(artist), "", title, flags=re.I)) if artist else []
    need = need or _words(title)
    bad = [b for b in BAD if not re.search(b, title.lower())]
    ranked = []
    for pos, r in enumerate(results):
        rid, rdur, rtitle, rch = str(r.get("id") or ""), r.get("duration"), r.get("title") or "", r.get("channel") or r.get("uploader") or ""
        if not rid or rid == orig_id or _none(rdur):
            continue
        if duration and abs(float(rdur) - duration) > max(10.0, duration * 0.05):
            continue
        if not duration and not 45 <= float(rdur) <= 1200:
            continue
        hay = f"{rtitle} {rch}".lower()
        if need and sum(w in hay for w in need) / len(need) < 0.6:
            continue
        if any(re.search(b, rtitle.lower()) for b in bad):
            continue
        ch = rch.lower()
        rank = 0 if ch.endswith(" - topic") else 1 if artist and artist.lower() in ch else 2
        ranked.append((rank, pos, rid))
    return [rid for _, _, rid in sorted(ranked)[:n]]
