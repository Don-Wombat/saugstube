"""TMDB (The Movie Database, API v3): Regale fuer Entdecken (Trends, Bestbewertet, neu digital, Streaming in DE, Empfehlungen)
und Details (Staffeln, Anbieter, Trailer, TVDB-ID fuer Sonarr).

Schluessel in der .env: TMDB_TOKEN = "API Read Access Token" (lang, mit Punkten, geht als Bearer) oder der kurze "API Key"
(geht als api_key-Parameter). Beides steht unter themoviedb.org > Einstellungen > API.
Die Nutzungsbedingungen verlangen den Hinweis "nutzt die TMDB-API, ist aber nicht von TMDB unterstuetzt" (Seitenfuss Entdecken).
"""
import logging
import time

import httpx

from .config import settings
from .i18n import tr

log = logging.getLogger("saugstube.tmdb")
BASE = "https://api.themoviedb.org/3"
IMG = "https://image.tmdb.org/t/p/"
TIMEOUT = httpx.Timeout(15.0, connect=5.0)
# Streaming providers for the "streaming" shelf (TMDB/JustWatch ids)
PROVIDERS = {8: "Netflix", 9: "Prime Video", 337: "Disney+"}
_REGION_NAMES = {"DE": "Deutschland", "US": "USA", "GB": "Großbritannien", "AT": "Österreich", "CH": "Schweiz"}


def region() -> str:
    return settings.tmdb_region or ("DE" if (settings.language or "en").lower().startswith("de") else "US")


def region_name() -> str:
    r = region()
    return tr(_REGION_NAMES[r]) if r in _REGION_NAMES else r


def lang() -> str:
    """Titles and overviews in the app language (background jobs fill the shelves in LANGUAGE)."""
    from . import i18n
    return f"{i18n.current()}-{region()}"
_detail_cache: dict[tuple[str, int], tuple[float, dict]] = {}
DETAIL_TTL = 6 * 3600


class TmdbError(RuntimeError):
    pass


def configured() -> bool:
    return bool(settings.tmdb_token)


def _auth() -> tuple[dict, dict]:
    tok = settings.tmdb_token
    if "." in tok and len(tok) > 60:   # Read Access Token (JWT)
        return {"Authorization": f"Bearer {tok}"}, {}
    return {}, {"api_key": tok}


async def get(path: str, **params) -> dict:
    if not configured():
        raise TmdbError(tr("TMDB_TOKEN fehlt in der .env"))
    headers, auth = _auth()
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as c:
            r = await c.get(f"{BASE}{path}", headers=headers, params={"language": lang(), **auth, **params})
    except httpx.HTTPError as e:
        raise TmdbError(tr("TMDB nicht erreichbar ({0})", type(e).__name__)) from None
    if r.status_code == 401:
        raise TmdbError(tr("TMDB: Schlüssel falsch (401)"))
    if r.status_code == 404:
        raise TmdbError(tr("TMDB: nicht gefunden"))
    if r.status_code >= 400:
        raise TmdbError(f"TMDB: HTTP {r.status_code}")
    try:
        body = r.json()
    except ValueError:   # Wartungs-/Fehlerseite als HTML mit Status 200
        raise TmdbError(tr("TMDB: unerwartete Antwort (kein JSON)")) from None
    if not isinstance(body, dict):
        raise TmdbError(tr("TMDB: unerwartete Antwort"))
    return body


def poster(path: str | None, size: str = "w342") -> str | None:
    return f"{IMG}{size}{path}" if path else None


def norm(x: dict, kind: str, **extra) -> dict | None:
    """Eintrag aus einer TMDB-Liste in die Form der Regale. kind: movie | tv."""
    if not x.get("id") or x.get("adult"):
        return None
    title = x.get("title") or x.get("name") or ""
    date = x.get("release_date") or x.get("first_air_date") or ""
    if not title:
        return None
    return {"key": f"{kind}-{x['id']}", "kind": kind, "id": x["id"], "title": title, "year": date[:4] or None, "date": date or None,
            "rating": round(x.get("vote_average") or 0, 1), "votes": x.get("vote_count") or 0,
            "overview": (x.get("overview") or "")[:400], "poster": poster(x.get("poster_path")),
            "backdrop": poster(x.get("backdrop_path"), "w1280"), **extra}


async def listing(path: str, kind: str, limit: int = 20, **params) -> list[dict]:
    body = await get(path, **params)
    out = [n for n in (norm(x, kind) for x in body.get("results") or []) if n]
    return out[:limit]


async def details(kind: str, tmdb_id: int) -> dict:
    """Details fuer die Detail-Leiste: Laufzeit/Staffeln, Genres, Anbieter in DE, Trailer (YouTube), TVDB/IMDb-ID."""
    hit = _detail_cache.get((kind, tmdb_id))
    if hit and hit[0] > time.monotonic():
        return hit[1]
    body = await get(f"/{kind}/{int(tmdb_id)}", append_to_response="watch/providers,videos,external_ids",
                     include_video_language="de,en")
    d = norm(body, kind) or {"key": f"{kind}-{tmdb_id}", "kind": kind, "id": tmdb_id, "title": "?"}
    d["genres"] = [g.get("name") for g in body.get("genres") or [] if g.get("name")]
    d["runtime"] = body.get("runtime") or (body.get("episode_run_time") or [None])[0]
    prov = ((body.get("watch/providers") or {}).get("results") or {}).get(region()) or {}
    d["providers"] = [p.get("provider_name") for p in prov.get("flatrate") or [] if p.get("provider_name")]
    vids = [v for v in (body.get("videos") or {}).get("results") or [] if v.get("site") == "YouTube" and v.get("type") == "Trailer"]
    d["trailer"] = f"https://www.youtube.com/watch?v={vids[0]['key']}" if vids else None
    ext = body.get("external_ids") or {}
    d["tvdb_id"], d["imdb_id"] = ext.get("tvdb_id"), ext.get("imdb_id")
    if kind == "tv":
        d["seasons"] = [{"number": s["season_number"], "name": s.get("name") or tr("Staffel {0}", s['season_number']),
                         "episodes": s.get("episode_count") or 0, "year": (s.get("air_date") or "")[:4] or None}
                        for s in body.get("seasons") or [] if s.get("season_number")]
        d["status"] = body.get("status")
        d["networks"] = [n.get("name") for n in body.get("networks") or [] if n.get("name")]
    _detail_cache[(kind, tmdb_id)] = (time.monotonic() + DETAIL_TTL, d)
    return d
