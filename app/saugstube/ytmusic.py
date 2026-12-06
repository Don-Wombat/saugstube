"""YouTube Music (ytmusicapi, inoffiziell, ohne Konto) und Deezer-Charts fuer die Musik-Regale von Entdecken.

Warum YouTube Music (Entscheidung 2026-12-04): die Playlist Techno ist Hardtekk/Hypertechno (Bootlegs, Edits, Setcuts), die
bei Beatport/Last.fm/Bandcamp kaum vorkommt; Chill ist bunt gemischt. Das "Radio" von YouTube Music zu einzelnen Titeln
trifft beides (am 2026-12-04 mit beiden Playlists geprueft), und jeder Vorschlag hat eine YouTube-ID, die Saugstube direkt laedt.

ytmusicapi arbeitet synchron (requests): Aufrufe laufen in asyncio.to_thread. Faellt die Bibliothek aus (Google aendert
etwas), scheitert nur der Musik-Abgleich; die Regale behalten den letzten Stand.
"""
import asyncio
import logging
import re

import httpx

from .config import settings
from .i18n import tr

log = logging.getLogger("saugstube.ytmusic")
# Deezer chart playlists by country (TMDB_REGION / LANGUAGE); DEEZER_CHART=<playlist id> picks any other public playlist
DEEZER_CHARTS = {"DE": (1111143121, "Top Germany"), "US": (1313621735, "Top USA")}
DEEZER_WORLD = (3155776842, "Top Worldwide")


def chart() -> tuple[int, str]:
    from . import tmdb
    if settings.deezer_chart:
        return int(settings.deezer_chart), "Playlist " + settings.deezer_chart
    return DEEZER_CHARTS.get(tmdb.region(), DEEZER_WORLD)
VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
# Bei Fan-Uploads (videoType UGC) steht die Like-Zahl als zweiter "Kuenstler" ("TurboKevin, 34.165Likes", 2026-12-04 gesehen)
# Nur mit Zusatz ("Likes", "Aufrufe") oder Tausendertrennung ("34.165"): Bands wie "311", "112", "702" heissen nur Ziffern
COUNT = re.compile(r"^(\d[\d.,\s]*(mio\.?|tsd\.?|[km])?\s*(likes?|aufrufe|views|mal angesehen|abonnenten|subscribers)"
                   r"|\d{1,3}([.,\s]\d{3})+)$", re.I)
_client = None


class YtmError(RuntimeError):
    pass


def _yt():
    global _client
    if _client is None:
        from ytmusicapi import YTMusic
        _client = YTMusic(language="de", location="DE")
    return _client


def _secs(length: str | None) -> int | None:
    if not length:
        return None
    try:
        parts = [int(p) for p in str(length).split(":")]
    except ValueError:
        return None
    s = 0
    for p in parts:
        s = s * 60 + p
    return s


def _thumb(x: dict) -> str | None:
    th = x.get("thumbnail") or x.get("thumbnails") or []
    if isinstance(th, dict):
        th = th.get("thumbnails") or []
    if not th:
        return None
    best = sorted(th, key=lambda t: t.get("width") or 0)
    pick = next((t for t in best if (t.get("width") or 0) >= 180), best[-1])
    # Google-Bilder liefern jede Groesse: 300 px statt der 60-120 px aus der Liste (scharf auf dem Handy, ~25 KB)
    return re.sub(r"=w\d+-h\d+", "=w300-h300", pick.get("url") or "") or None


def norm(x: dict) -> dict | None:
    vid = x.get("videoId")
    if not vid or not VIDEO_ID.match(vid):
        return None
    artists = [a.get("name") for a in x.get("artists") or [] if a.get("name") and not COUNT.match(a["name"])]
    title = x.get("title") or ""
    ugc = x.get("videoType") == "MUSIC_VIDEO_TYPE_UGC"
    if ugc and " - " in title:   # Upload eines Kanals: "Kuenstler - Titel" steht im Videotitel, der "Kuenstler" ist der Kanal
        a, _, t = title.partition(" - ")
        artists, title = [a.strip()], t.strip()
    return {"key": f"yt-{vid}", "kind": "track", "vid": vid, "title": title, "artist": ", ".join(artists[:2]) or "?",
            "sec": _secs(x.get("length")) or x.get("duration_seconds"), "cover": _thumb(x), "ugc": ugc}


def _radio(vid: str, limit: int) -> list[dict]:
    body = _yt().get_watch_playlist(videoId=vid, radio=True, limit=limit)
    out = [n for n in (norm(t) for t in body.get("tracks") or []) if n]
    return [t for t in out if t["vid"] != vid]


def _search(query: str) -> dict | None:
    for r in _yt().search(query, filter="songs", limit=5)[:3]:
        n = norm(r)
        if n:
            return n
    return None


async def radio(vid: str, limit: int = 25) -> list[dict]:
    """Vorschlaege zu einem Titel (wie "Radio starten" in YouTube Music), ohne den Titel selbst."""
    try:
        return await asyncio.to_thread(_radio, vid, limit)
    except Exception as e:  # noqa: BLE001 - inoffizielle Schnittstelle: jeder Fehler heisst "gerade nicht verfuegbar"
        raise YtmError(f"YouTube Music: {type(e).__name__}: {e}"[:200]) from None


async def search_song(artist: str, title: str) -> dict | None:
    """Bester Song-Treffer zu Kuenstler + Titel (fuer Seeds aus SoundCloud und die Deezer-Charts)."""
    q = f"{artist} {title}".strip()
    if not q:
        return None
    try:
        return await asyncio.to_thread(_search, q)
    except Exception as e:  # noqa: BLE001
        raise YtmError(f"YouTube Music: {type(e).__name__}: {e}"[:200]) from None


async def deezer_top(limit: int = 30) -> list[dict]:
    """Deezer chart playlist (no key needed): [{artist, title, sec, rank}]."""
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=5.0)) as c:
            r = await c.get(f"https://api.deezer.com/playlist/{chart()[0]}/tracks", params={"limit": limit})
        body = r.json()
    except (httpx.HTTPError, ValueError) as e:
        raise YtmError(tr("Deezer nicht erreichbar ({0})", type(e).__name__)) from None
    if not isinstance(body, dict) or "data" not in body:
        raise YtmError("Deezer: " + (((body or {}).get('error') or {}).get('message') or tr("unerwartete Antwort")))
    return [{"artist": (t.get("artist") or {}).get("name") or "", "title": t.get("title_short") or t.get("title") or "",
             "sec": t.get("duration"), "rank": i + 1} for i, t in enumerate(body["data"])]
