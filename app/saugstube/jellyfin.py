"""Jellyfin: Bibliotheks-Scan anstossen und seinen Fortschritt lesen.

POST /Library/Refresh startet den Scan aller Bibliotheken; den Stand liefert die geplante Aufgabe "Scan Media Library"
(Key RefreshLibrary) unter /ScheduledTasks. Anmeldung per API-Schluessel im Authorization-Header.
"""
import httpx

from .config import settings
from .i18n import tr

TIMEOUT = httpx.Timeout(15.0, connect=5.0)


class JellyfinError(RuntimeError):
    pass


def configured() -> bool:
    return bool(settings.jellyfin_api_key)


def _headers() -> dict:
    return {"Authorization": f'MediaBrowser Token="{settings.jellyfin_api_key}"'}


async def _call(method: str, path: str, **kw):
    if not configured():
        raise JellyfinError(tr("JELLYFIN_API_KEY fehlt"))
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as c:
            r = await c.request(method, f"{settings.jellyfin_url.rstrip('/')}{path}", headers=_headers(), **kw)
    except httpx.HTTPError as e:   # nicht erreichbar, Zeitueberschreitung: als Hinweis zeigen, nicht als Serverfehler
        raise JellyfinError(tr("Jellyfin nicht erreichbar ({0})", type(e).__name__)) from None
    if r.status_code == 401:
        raise JellyfinError(tr("API-Schlüssel falsch (401)"))
    if r.status_code >= 400:
        raise JellyfinError(f"Jellyfin: HTTP {r.status_code}")
    return r.json() if r.content and r.headers.get("content-type", "").startswith("application/json") else None


async def version() -> str:
    return (await _call("GET", "/System/Info")).get("Version", "?")


async def scan() -> None:
    await _call("POST", "/Library/Refresh")


async def scan_music() -> None:
    """Scan only the music libraries (CollectionType "music"); without one, all libraries."""
    folders = await _call("GET", "/Library/VirtualFolders") or []
    music = [f.get("ItemId") for f in folders if (f.get("CollectionType") or "").lower() == "music" and f.get("ItemId")]
    if not music:
        await scan()
        return
    for item_id in music:
        await _call("POST", f"/Items/{item_id}/Refresh", params={"Recursive": "true", "MetadataRefreshMode": "Default",
                                                                 "ImageRefreshMode": "Default"})


async def status() -> dict:
    """{'running', 'pct', 'last_end', 'last_status'} der Aufgabe 'Scan Media Library'."""
    tasks = await _call("GET", "/ScheduledTasks", params={"isHidden": "false"}) or []
    t = next((x for x in tasks if x.get("Key") == "RefreshLibrary"), None) or {}
    last = t.get("LastExecutionResult") or {}
    end = (last.get("EndTimeUtc") or "")[:19]
    return {"running": t.get("State") == "Running", "pct": round(t.get("CurrentProgressPercentage") or 0),
            "last_end": end + "Z" if end else None, "last_status": last.get("Status")}


async def last_played(kind: str) -> dict | None:
    """Zuletzt gesehener Film (kind=movie) bzw. Serie (kind=tv) ueber alle Benutzer: {'title', 'tmdb', 'when'} oder None.
    Fuer "Weil du X gesehen hast" in Entdecken. Bei Serien zaehlt die zuletzt gesehene Folge."""
    best = None
    for u in (await _call("GET", "/Users") or [])[:10]:
        uid = u.get("Id")
        if not uid:
            continue
        body = await _call("GET", f"/Users/{uid}/Items", params={
            "SortBy": "DatePlayed", "SortOrder": "Descending", "Filters": "IsPlayed", "Recursive": "true", "Limit": 1,
            "IncludeItemTypes": "Movie" if kind == "movie" else "Episode", "Fields": "ProviderIds"}) or {}
        it = next(iter(body.get("Items") or []), None)
        if not it:
            continue
        when = (it.get("UserData") or {}).get("LastPlayedDate") or ""
        if best and when <= best["when"]:
            continue
        if kind == "movie":
            title, ids = it.get("Name"), it.get("ProviderIds") or {}
        else:
            if not it.get("SeriesId"):
                continue
            s = await _call("GET", f"/Users/{uid}/Items/{it['SeriesId']}") or {}
            title, ids = s.get("Name") or it.get("SeriesName"), s.get("ProviderIds") or {}
        tmdb = ids.get("Tmdb") or ids.get("tmdb")
        if title and tmdb and str(tmdb).isdigit():
            best = {"title": title, "tmdb": int(tmdb), "when": when}
    return best
