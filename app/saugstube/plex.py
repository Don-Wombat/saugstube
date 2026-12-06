"""Plex as music server: start a scan of the music libraries after changes.

Token: PLEX_TOKEN (see "Finding an authentication token" in the Plex support pages). Plex reads the .m3u files only when
you import them; Saugstube triggers the library scan so new and replaced files show up.
"""
import httpx

from .config import settings
from .i18n import tr

TIMEOUT = httpx.Timeout(15.0, connect=5.0)


class PlexError(RuntimeError):
    pass


def configured() -> bool:
    return bool(settings.plex_token)


async def _get(path: str) -> dict:
    if not configured():
        raise PlexError(tr("PLEX_TOKEN fehlt"))
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as c:
            r = await c.get(f"{settings.plex_url.rstrip('/')}{path}",
                            headers={"X-Plex-Token": settings.plex_token, "Accept": "application/json"})
    except httpx.HTTPError as e:
        raise PlexError(tr("Plex nicht erreichbar ({0})", type(e).__name__)) from None
    if r.status_code == 401:
        raise PlexError(tr("Token falsch (401)"))
    if r.status_code >= 400:
        raise PlexError(f"Plex: HTTP {r.status_code}")
    return r.json() if r.content and r.headers.get("content-type", "").startswith("application/json") else {}


async def version() -> str:
    return ((await _get("/identity")).get("MediaContainer") or {}).get("version", "?")


async def music_sections() -> list[str]:
    dirs = ((await _get("/library/sections")).get("MediaContainer") or {}).get("Directory") or []
    return [str(d["key"]) for d in dirs if d.get("type") == "artist" and d.get("key") is not None]


async def scan_music() -> None:
    keys = await music_sections()
    if not keys:
        raise PlexError(tr("Plex hat keine Musik-Bibliothek"))
    for k in keys:
        await _get(f"/library/sections/{k}/refresh")
