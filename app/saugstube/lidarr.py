"""Lidarr (API v1): hand whole albums to Lidarr, and leave songs that Lidarr already has out of the upgrade scan.

Saugstube works per track from playlists; Lidarr manages artists and whole albums. They share a library well: an album
searched under Add › Lidarr is added to Lidarr (the artist too, if new, without monitoring the rest of their albums) and
Lidarr searches it with its own indexers and download client. The upgrade scan skips a song when Lidarr holds a file of it
(LIDARR_SKIP_UPGRADES, on by default): Lidarr already keeps that one in the quality its profile asks for.
"""
import asyncio
import logging
import re
import unicodedata

import httpx

from .config import settings
from .i18n import tr

log = logging.getLogger("saugstube.lidarr")
TIMEOUT = httpx.Timeout(30.0, connect=5.0)
QUICK = httpx.Timeout(5.0, connect=3.0)   # settings page: do not keep it waiting for a Lidarr that is down
SPLIT_ARTISTS = re.compile(r"\s*(?:,|&|\+|/|\bx\b|\bfeat\.?|\bft\.?|\bfeaturing\b|\bwith\b|\bund\b|\band\b)\s*", re.I)
EXTRA = re.compile(r"\s*[\(\[][^\)\]]*[\)\]]|\s+-\s+.*$")   # "(Remastered 2011)", "[Live]", " - Radio Edit"


class LidarrError(RuntimeError):
    pass


def configured() -> bool:
    return bool(settings.lidarr_api_key)


async def call(method: str, path: str, timeout: httpx.Timeout = TIMEOUT, **kw):
    if not settings.lidarr_api_key:
        raise LidarrError(tr("Lidarr: API-Key fehlt (LIDARR_API_KEY)"))
    try:
        async with httpx.AsyncClient(timeout=timeout) as c:
            r = await c.request(method, f"{settings.lidarr_url.rstrip('/')}/api/v1/{path}",
                                headers={"X-Api-Key": settings.lidarr_api_key}, **kw)
    except httpx.HTTPError as e:
        raise LidarrError(tr("{0} nicht erreichbar ({1})", "Lidarr", type(e).__name__)) from None
    if r.status_code == 401:
        raise LidarrError(tr("{0}: API-Key falsch (401)", "Lidarr"))
    if r.status_code >= 400:
        try:
            body = r.json()
            msg = body[0].get("errorMessage") if isinstance(body, list) and body else (body.get("message") if isinstance(body, dict) else "")
        except ValueError:
            msg = r.text[:200]
        raise LidarrError(f"Lidarr: {msg or f'HTTP {r.status_code}'}")
    try:
        return r.json() if r.content else None
    except ValueError:   # HTML from a login page or a wrong URL base
        raise LidarrError(tr("Lidarr: unerwartete Antwort (LIDARR_URL und URL-Basis prüfen)")) from None


async def version() -> str:
    return (await call("GET", "system/status")).get("version", "?")


async def options() -> dict:
    """Quality and metadata profiles and root folders, for the settings page and as defaults."""
    q, m, r = await asyncio.gather(*(call("GET", p, timeout=QUICK) for p in ("qualityprofile", "metadataprofile", "rootfolder")))
    return {"quality": [(p["id"], p["name"]) for p in q or []], "metadata": [(p["id"], p["name"]) for p in m or []],
            "roots": [x["path"] for x in r or []]}


def _cover(item: dict) -> str | None:
    """Cover from Lidarr's image cache, only when the poster proxy may fetch it (arr.POSTER_HOSTS)."""
    from . import arr
    for img in item.get("images") or []:
        url = img.get("remoteUrl") or img.get("url") or ""
        if img.get("coverType") == "cover" and arr.remote_allowed(url):
            return re.sub(r"(coverartarchive\.org/.+)-1200(\.jpg)$", r"\1-250\2", url)   # 44 px thumbnail: 30 KB, not 400
    return None


def _brief(a: dict) -> dict:
    stats = a.get("statistics") or {}
    return {"id": a.get("id") or 0, "mbid": a.get("foreignAlbumId") or "", "title": a.get("title") or "",
            "artist": (a.get("artist") or {}).get("artistName") or a.get("artistName") or "",
            "year": (a.get("releaseDate") or "")[:4], "type": a.get("albumType") or "",
            "tracks": stats.get("trackCount") or sum(len(r.get("tracks") or []) for r in (a.get("releases") or [])[:1]) or None,
            "have": stats.get("trackFileCount") or 0, "monitored": bool(a.get("monitored")), "cover": _cover(a)}


async def lookup(term: str) -> list[dict]:
    """Albums for a search term (artist and/or album name), as Lidarr's own search finds them (MusicBrainz)."""
    items = await call("GET", "album/lookup", params={"term": term}) or []
    have = {a["foreignAlbumId"]: a for a in await call("GET", "album") or [] if a.get("foreignAlbumId")} if items else {}
    out = []
    for it in items[:25]:
        b = _brief(have.get(it.get("foreignAlbumId")) or it)
        b["cover"] = b["cover"] or _cover(it)
        b["in_lidarr"] = it.get("foreignAlbumId") in have
        out.append(b)
    return out


async def _defaults() -> tuple[int, int, str]:
    opts = await options()
    qp = settings.lidarr_quality_profile or (opts["quality"][0][0] if opts["quality"] else 0)
    mp = settings.lidarr_metadata_profile or (opts["metadata"][0][0] if opts["metadata"] else 0)
    root = settings.lidarr_root or (opts["roots"][0] if opts["roots"] else "")
    if not (qp and mp and root):
        raise LidarrError(tr("Lidarr: Qualitätsprofil, Metadatenprofil oder Root-Ordner fehlt (in Lidarr anlegen)."))
    return int(qp), int(mp), root


async def add_album(mbid: str) -> dict:
    """Album (MusicBrainz release group) to Lidarr: monitored, searched right away. A new artist is added without monitoring
    their other albums. An album Lidarr already lists is switched to monitored and searched."""
    mbid = (mbid or "").strip()
    if not re.fullmatch(r"[0-9a-f-]{36}", mbid):
        raise LidarrError(tr("Lidarr: unbekanntes Album."))
    existing = await call("GET", "album", params={"foreignAlbumId": mbid}) or []
    if existing:
        alb = existing[0]
        if not alb.get("monitored"):
            await call("PUT", "album/monitor", json={"albumIds": [alb["id"]], "monitored": True})
        await call("POST", "command", json={"name": "AlbumSearch", "albumIds": [alb["id"]]})
        return {**_brief(alb), "state": "search"}
    items = await call("GET", "album/lookup", params={"term": f"lidarr:{mbid}"}) or []
    item = next((x for x in items if x.get("foreignAlbumId") == mbid), None)
    if not item:
        raise LidarrError(tr("Lidarr kennt dieses Album nicht (MusicBrainz)."))
    qp, mp, root = await _defaults()
    body = {k: v for k, v in item.items() if k != "id"}
    body.update(monitored=True, anyReleaseOk=True, addOptions={"searchForNewAlbum": True})
    artist = item.get("artist") or {}
    known = await call("GET", "artist", params={"mbId": artist.get("foreignArtistId")}) if artist.get("foreignArtistId") else []
    known = [a for a in known or [] if a.get("foreignArtistId") == artist.get("foreignArtistId")]
    if known:
        body["artistId"], body["artist"] = known[0]["id"], known[0]
    else:
        new = {k: v for k, v in artist.items() if k != "id"}
        new.update(qualityProfileId=qp, metadataProfileId=mp, rootFolderPath=root, monitored=True, monitorNewItems="none",
                   addOptions={"monitor": "none", "searchForMissingAlbums": False})
        body["artist"] = new
    added = await call("POST", "album", json=body)
    return {**_brief(added or item), "state": "added"}


# --- Upgrade scan: songs Lidarr already has ---------------------------------------------------------------------
def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return " ".join(re.findall(r"[a-z0-9]+", s))


def _title(s: str) -> str:
    return _norm(EXTRA.sub("", s or "")) or _norm(s)


class Library:
    """Lidarr's artists and their track files, read lazily during one upgrade scan (one call per matching artist)."""

    def __init__(self) -> None:
        self.artists: dict[str, int] | None = None
        self.tracks: dict[int, dict[str, str]] = {}
        self.failed = False

    async def _load_artists(self) -> None:
        self.artists = {_norm(a.get("artistName") or ""): a["id"] for a in await call("GET", "artist") or [] if a.get("id")}

    async def _tracks(self, artist_id: int) -> dict[str, str]:
        if artist_id not in self.tracks:
            albums = {a["id"]: a.get("title") or "" for a in await call("GET", "album", params={"artistId": artist_id}) or []}
            self.tracks[artist_id] = {_title(t.get("title") or ""): albums.get(t.get("albumId"), "")
                                      for t in await call("GET", "track", params={"artistId": artist_id}) or [] if t.get("hasFile")}
        return self.tracks[artist_id]

    async def album_of(self, artist: str, title: str) -> str | None:
        """Album in which Lidarr has a file of this song, or None. Errors make the scan go on without Lidarr."""
        if self.failed or not configured() or not settings.lidarr_skip_upgrades or not title:
            return None
        try:
            if self.artists is None:
                await self._load_artists()
            want = _title(title)
            for name in [artist, *SPLIT_ARTISTS.split(artist or "")]:
                aid = self.artists.get(_norm(name)) if name else None
                if aid:
                    files = await self._tracks(aid)
                    if want in files:
                        return files[want] or "?"
        except LidarrError as e:
            log.warning("Lidarr not used in this scan: %s", e)
            self.failed = True
        return None
