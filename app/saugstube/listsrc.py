"""Sources without audio of their own: Spotify and Deezer playlists, pasted or uploaded track lists (CSV).

These only name the tracks (artist, title, length). Saugstube looks each one up on YouTube Music (official "Topic" audio
first, then a plain YouTube search) and loads the best match with yt-dlp; the daily upgrade scan can later replace it with a
better version from Usenet.

- Spotify: the public embed page (no account, no API key). It lists the first 100 tracks of a playlist or album. Spotify's Web
  API no longer returns the items of other people's playlists for new apps (February 2026), so there is no better way without
  the user's own login. Longer lists: export them as CSV (e.g. with Exportify) and import the file.
- Deezer: the public API, whole playlists and albums, no key.
- Lists: one track per line ("Artist - Title") or a CSV export from Exportify, TuneMyMusic, Soundiiz and similar tools.
"""
import asyncio
import csv
import hashlib
import io
import json
import logging
import re
import unicodedata
from urllib.parse import urlparse

import httpx

from . import ytdlp
from .i18n import tr

log = logging.getLogger("saugstube.listsrc")
SOURCES = ("spotify", "deezer")          # playlist sources that are fetched on every sync
SEARCH = ("spotify", "deezer", "liste")  # track sources that are found by search instead of a direct link
LABELS = {"spotify": "Spotify", "deezer": "Deezer", "liste": "Liste"}
SPOTIFY_MAX = 100                        # the embed page lists at most this many tracks
DEEZER_MAX = 5000
MAX_LINES = 2000
TIMEOUT = httpx.Timeout(20.0, connect=5.0)
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
      "Accept-Language": "en"}

SPOTIFY_RE = re.compile(r"(?:open\.spotify\.com/(?:intl-[a-z-]+/)?(?:embed/)?|spotify:)(playlist|album)[/:]([A-Za-z0-9]{10,40})")
DEEZER_RE = re.compile(r"deezer\.com/(?:[a-z]{2}(?:-[a-z]{2})?/)?(playlist|album)/(\d+)")
SPOTIFY_HOSTS, SPOTIFY_SHORT = {"open.spotify.com"}, {"spotify.link", "spoti.fi"}
DEEZER_HOSTS, DEEZER_SHORT = {"deezer.com", "www.deezer.com"}, {"link.deezer.com", "deezer.page.link"}
NEXT_DATA = re.compile(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.S)


class ListError(RuntimeError):
    pass


def _host(url: str) -> str:
    try:
        u = urlparse(url)
    except ValueError:
        return ""
    return (u.hostname or "").lower() if u.scheme in ("http", "https") else ""


def kind(url: str) -> str | None:
    """spotify | deezer | None (anything else: SoundCloud/YouTube via yt-dlp). Decided by the host, never by a substring."""
    u = (url or "").strip()
    if re.match(r"spotify:(playlist|album):[A-Za-z0-9]+$", u):
        return "spotify"
    host = _host(u)
    if host in SPOTIFY_HOSTS | SPOTIFY_SHORT:
        return "spotify"
    if host in DEEZER_HOSTS | DEEZER_SHORT:
        return "deezer"
    return None


async def _resolve(url: str) -> str:
    """Short links (link.deezer.com, spotify.link) lead to the real page."""
    if _host(url) not in SPOTIFY_SHORT | DEEZER_SHORT:
        return url
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True, headers=UA) as c:
            r = await c.get(url)
        return str(r.url)
    except httpx.HTTPError as e:
        raise ListError(tr("Kurzlink nicht auflösbar ({0})", type(e).__name__)) from None


async def fetch(url: str) -> tuple[list[ytdlp.Entry], str]:
    """All tracks of a Spotify/Deezer playlist or album, in list order, and a note (e.g. that Spotify stopped at 100).
    Raises ListError when nothing came back: then the caller must not clean anything up."""
    url = await _resolve(url)
    src = kind(url)
    if src == "spotify":
        return await _spotify(url)
    if src == "deezer":
        return await _deezer(url)
    raise ListError(tr("Kein Spotify- oder Deezer-Link."))


async def _spotify(url: str) -> tuple[list[ytdlp.Entry], str]:
    m = SPOTIFY_RE.search(url)
    if not m:
        raise ListError(tr("Spotify: nur Playlists und Alben."))
    what, sid = m.groups()
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True, headers=UA) as c:
            r = await c.get(f"https://open.spotify.com/embed/{what}/{sid}")
    except httpx.HTTPError as e:
        raise ListError(tr("Spotify nicht erreichbar ({0})", type(e).__name__)) from None
    if r.status_code == 404:
        raise ListError(tr("Spotify: Liste nicht gefunden oder privat."))
    entries = parse_spotify_embed(r.text)
    note = tr("Spotify zeigt ohne Anmeldung nur die ersten {0} Titel.", SPOTIFY_MAX) if len(entries) >= SPOTIFY_MAX else ""
    return entries, note


def parse_spotify_embed(html: str) -> list[ytdlp.Entry]:
    m = NEXT_DATA.search(html or "")
    try:
        entity = json.loads(m.group(1))["props"]["pageProps"]["state"]["data"]["entity"] if m else None
    except (ValueError, KeyError, TypeError):
        entity = None
    if not entity:
        raise ListError(tr("Spotify: Seite ohne Titelliste (geändert oder privat)."))
    out = []
    for t in entity.get("trackList") or []:
        uri = str(t.get("uri") or "")
        if not uri.startswith("spotify:track:"):
            continue   # episodes, local files
        tid = uri.rsplit(":", 1)[-1]
        dur = t.get("duration")
        out.append(ytdlp.Entry(tid, f"https://open.spotify.com/track/{tid}", t.get("title") or "", t.get("subtitle") or "",
                               round(dur / 1000) if isinstance(dur, (int, float)) and dur else None, "spotify"))
    if not out:
        raise ListError(tr("Liste leer oder nicht abrufbar: {0}", tr("keine Einträge")))
    return out


async def _deezer(url: str) -> tuple[list[ytdlp.Entry], str]:
    m = DEEZER_RE.search(url)
    if not m:
        raise ListError(tr("Deezer: nur Playlists und Alben."))
    what, did = m.groups()
    out, index = [], 0
    async with httpx.AsyncClient(timeout=TIMEOUT) as c:
        while len(out) < DEEZER_MAX:
            try:
                r = await c.get(f"https://api.deezer.com/{what}/{did}/tracks", params={"index": index, "limit": 100})
                body = r.json()
            except (httpx.HTTPError, ValueError) as e:
                raise ListError(tr("Deezer nicht erreichbar ({0})", type(e).__name__)) from None
            if not isinstance(body, dict) or "data" not in body:
                err = ((body or {}).get("error") or {}) if isinstance(body, dict) else {}
                raise ListError("Deezer: " + (err.get("message") or tr("unerwartete Antwort")))
            for t in body["data"]:
                if not t.get("id"):
                    continue
                out.append(ytdlp.Entry(str(t["id"]), t.get("link") or f"https://www.deezer.com/track/{t['id']}", t.get("title") or "",
                                       (t.get("artist") or {}).get("name") or "", t.get("duration") or None, "deezer"))
            if not body.get("next") or not body["data"]:
                break
            index += len(body["data"])
    if not out:
        raise ListError(tr("Liste leer oder nicht abrufbar: {0}", tr("keine Einträge")))
    return out, ""


# --- Finding a track on YouTube ----------------------------------------------------------------------------
def _ytm_songs(query: str) -> list[dict]:
    from . import ytmusic
    out = []
    for r in ytmusic._yt().search(query, filter="songs", limit=10)[:8]:
        vid = r.get("videoId")
        if not vid:
            continue
        artists = ", ".join(a.get("name") for a in r.get("artists") or [] if a.get("name"))
        first = ((r.get("artists") or [{}])[0] or {}).get("name") or ""
        out.append({"id": vid, "title": f"{artists} - {r.get('title') or ''}", "channel": f"{first} - Topic",
                    "duration": r.get("duration_seconds") or ytmusic._secs(r.get("duration"))})
    return out


async def find(artist: str, title: str, duration: float | None, exclude: tuple[str, ...] = ()) -> tuple[list[str], str]:
    """YouTube IDs for a track, best first, and the query used. YouTube Music songs (official audio) first, then a plain
    YouTube search. Same checks as the substitute search: length, title words, no other version (live, remix, ...)."""
    q = ytdlp.query_for(artist, ytdlp.JUNK.sub("", title).strip())
    ids: list[str] = []
    try:
        ids = ytdlp.pick_candidates(artist, title, duration, await asyncio.to_thread(_ytm_songs, q))
    except Exception as e:  # noqa: BLE001 - unofficial API: fall back to the normal search
        log.info("YouTube Music search failed (%s), using YouTube: %s", type(e).__name__, q)
    if not ids:
        ids = ytdlp.pick_candidates(artist, title, duration, await ytdlp.search(q))
    return [i for i in ids if i not in exclude], q


# --- Pasted lists and CSV files -------------------------------------------------------------------------------
TITLE_COLS = ("track name", "track title", "track", "title", "song", "song name", "name", "titel")
ARTIST_COLS = ("artist name(s)", "artist names", "artist name", "artists", "artist", "interpret", "künstler", "kuenstler")
DUR_COLS = ("duration (ms)", "duration_ms", "duration", "length", "time", "dauer", "länge")
SEP = re.compile(r"\s+[-–—]\s+|\t")
NUMBERING = re.compile(r"^\s*\d{1,4}[.)]\s+(?=\S)")   # "1. " / "01) ", not "50 Cent"
TRAIL_DUR = re.compile(r"\s*[\(\[]?\b(\d{1,2}):([0-5]\d)\b[\)\]]?\s*$")


def _secs(v: str, ms: bool = False) -> float | None:
    v = (v or "").strip()
    if not v:
        return None
    if ":" in v:
        try:
            parts = [int(p) for p in v.split(":")]
        except ValueError:
            return None
        s = 0
        for p in parts:
            s = s * 60 + p
        return float(s) or None
    try:
        n = float(v.replace(",", "."))
    except ValueError:
        return None
    if ms or n > 10000:   # Exportify and Spotify exports give milliseconds
        n /= 1000
    return round(n) or None


def _col(header: list[str], names: tuple[str, ...]) -> int | None:
    low = [h.strip().lower() for h in header]
    for n in names:
        if n in low:
            return low.index(n)
    return None


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return " ".join(re.findall(r"[a-z0-9]+", s))


def key(artist: str, title: str) -> str:
    return "l-" + hashlib.sha1(f"{_norm(artist)}|{_norm(title)}".encode()).hexdigest()[:16]


def parse_list(text: str) -> tuple[list[dict], int]:
    """[{artist, title, duration, id}] and the number of lines that could not be read. Duplicates are dropped."""
    text = (text or "").lstrip("﻿")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return [], 0
    rows, skipped = _csv(text, lines[0])
    if rows is None:
        rows, skipped = [], 0
        for ln in lines:
            ln = ln.strip()
            if ln.startswith("#"):
                continue
            ln = NUMBERING.sub("", ln)
            dur = None
            m = TRAIL_DUR.search(ln)
            if m:
                dur, ln = float(int(m.group(1)) * 60 + int(m.group(2))), ln[:m.start()].strip()
            parts = SEP.split(ln, maxsplit=1)
            artist, title = (parts[0].strip(), parts[1].strip()) if len(parts) == 2 else ("", ln)
            if not title or len(title) > 300 or len(artist) > 300:
                skipped += 1
                continue
            rows.append({"artist": artist, "title": title, "duration": dur})
    out, seen = [], set()
    for r in rows[:MAX_LINES]:
        k = key(r["artist"], r["title"])
        if k in seen:
            continue
        seen.add(k)
        out.append({**r, "id": k})
    return out, skipped + max(0, len(rows) - MAX_LINES)


def _csv(text: str, first: str) -> tuple[list[dict] | None, int]:
    """CSV with a header naming a title and an artist column; None if the text is not such a CSV."""
    delim = max((",", ";", "\t"), key=first.count)
    if not first.count(delim):
        return None, 0
    reader = csv.reader(io.StringIO(text), delimiter=delim)
    header = next(reader, [])
    ti, ar, du = _col(header, TITLE_COLS), _col(header, ARTIST_COLS), _col(header, DUR_COLS)
    if ti is None or ar is None:
        return None, 0
    ms = du is not None and "ms" in header[du].lower()
    rows, skipped = [], 0
    for rec in reader:
        if not any(c.strip() for c in rec):
            continue
        title = rec[ti].strip() if ti < len(rec) else ""
        artist = rec[ar].strip() if ar < len(rec) else ""
        if not title:
            skipped += 1
            continue
        artist = re.sub(r"\s*[,;]\s*", ", ", artist)   # several artists: "A,B" / "A;B" -> "A, B"
        rows.append({"artist": artist[:300], "title": title[:300],
                     "duration": _secs(rec[du], ms) if du is not None and du < len(rec) else None})
    return rows, skipped
