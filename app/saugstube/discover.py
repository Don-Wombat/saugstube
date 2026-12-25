"""Entdecken (0.16.0): Regale wie bei Netflix/Seerr fuer Filme, Serien und Musik, mit Status aus der eigenen Bibliothek
und Hinzufuegen ueber die vorhandenen Wege (Radarr, Sonarr mit Staffelauswahl, Playlist ueber yt-dlp).

Entscheidungen des Nutzers (2026-12-04, Plan + Mockup https://claude.ai/artifact/UHE8Yhpt4LFLMLupLNstgz):
- Filme/Serien direkt von TMDB (tmdb.py), Streaming-Regale fuer Netflix, Prime Video, Disney+ in DE
- eigener Bereich "Entdecken" neben Musik und Filme & Serien
- Musik ohne SoundCloud: Radio von YouTube Music zu Titeln der eigenen Playlists (ytmusic.py), dazu Deezer-Charts (Land aus TMDB_REGION bzw. LANGUAGE, DEEZER_CHART)
- Serien: Staffeln einzeln waehlbar

Ablauf: zwei Aufgaben (Filme/Serien alle 6 h, Musik taeglich) legen die Regale als JSON in kv ab (discover:movie|tv|music).
Die Seite rechnet den Status (vorhanden, laedt, in Radarr/Sonarr) bei jedem Aufruf frisch aus. Ruhe: Regale laden nie von
selbst nach; ein neuer Stand erscheint als Hinweis "Neue Vorschlaege anzeigen" (Thema "discover").
"""
import asyncio
import logging
import math
import random
import re
import time
from datetime import date, timedelta
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse, Response

from . import arr, db, events, jellyfin, manage, scheduler, tmdb, upmatch, ytdlp, ytmusic
from .config import settings
from .web import render
from .i18n import tr

log = logging.getLogger("saugstube.discover")
router = APIRouter()
TABS = {"filme": "movie", "serien": "tv", "musik": "music"}
KV = "discover:{}"
SEEDS_NEW, SEEDS_RANDOM = 10, 10      # je Playlist: neueste + zufaellige Titel als Ausgangspunkt fuers Radio
RADIO_LEN = 25
MUSIC_SHELF = 30
PAUSE = 0.4                            # zwischen zwei Anfragen an YouTube Music
PREVIEW_DAYS = 2
_status_cache: dict[str, tuple[float, dict]] = {}
STATUS_TTL = 60
_preview_locks: dict[str, asyncio.Lock] = {}   # je Video: eine haengende Hoerprobe (bis 90 s) haelt die anderen nicht auf
_preview_users: dict[str, int] = {}


def _hidden() -> set[str]:
    return {r["key"] for r in db.q("SELECT key FROM discover_hidden")}


def _disliked_artists() -> set[str]:
    """Kuenstler mit mindestens zwei "Gefaellt nicht": deren Titel schlaegt die Musik nicht mehr vor."""
    return {r["a"] for r in db.q("SELECT artist AS a FROM discover_hidden WHERE artist IS NOT NULL AND artist<>'' "
                                 "GROUP BY artist HAVING COUNT(*) >= 2")}


def stored(kind: str) -> dict:
    return db.kv_get(KV.format(kind)) or {}


def _store(kind: str, data: dict) -> None:
    db.kv_set(KV.format(kind), {**data, "at": db.now_iso()})
    events.publish("discover")


def find_item(key: str) -> dict | None:
    """Eintrag aus den gespeicherten Regalen (fuer Musik: dort steht alles, was die Detail-Leiste braucht)."""
    kind = "music" if key.startswith("yt-") else ("movie" if key.startswith("movie-") else "tv")
    data = stored(kind)
    for sh in data.get("shelves") or []:
        for x in sh.get("items") or []:
            if x["key"] == key:
                return {**x, "shelf": sh}
    return None


# --- Filme und Serien ------------------------------------------------------------------------------------------
def _dedupe(items: list[dict], seen: set[str] | None = None) -> list[dict]:
    seen = set() if seen is None else seen
    out = []
    for x in items:
        if x["key"] not in seen:
            seen.add(x["key"])
            out.append(x)
    return out


async def _provider_shelf(kind: str) -> list[dict]:
    """Beliebt bei Netflix/Prime/Disney+ (Abo, DE): Filme aus den letzten 12 Monaten, Serien mit Folgen in den letzten 4 Monaten."""
    today = date.today()
    merged: dict[str, dict] = {}
    for pid, name in tmdb.PROVIDERS.items():
        params = {"with_watch_providers": pid, "watch_region": tmdb.region(), "with_watch_monetization_types": "flatrate",
                  "sort_by": "popularity.desc"}
        if kind == "movie":
            params["primary_release_date.gte"] = (today - timedelta(days=365)).isoformat()
        else:
            params["air_date.gte"] = (today - timedelta(days=120)).isoformat()
        for x in await tmdb.listing(f"/discover/{kind}", kind, 12, **params):
            merged.setdefault(x["key"], {**x, "prov": []})["prov"].append(name)
    return sorted(merged.values(), key=lambda x: -x["votes"])[:30]


async def _because(kind: str) -> tuple[str, list[dict]] | None:
    if not jellyfin.configured():
        return None
    try:
        last = await jellyfin.last_played(kind)
    except jellyfin.JellyfinError as e:
        log.warning("Jellyfin (zuletzt gesehen): %s", e)
        return None
    if not last:
        return None
    items = await tmdb.listing(f"/{kind}/{last['tmdb']}/recommendations", kind, 20)
    return last["title"], items


async def _new_seasons() -> list[dict]:
    """Neue Staffeln von Serien in Sonarr (erste Folge einer Staffel > 1 in den letzten 30 bzw. naechsten 60 Tagen)."""
    if not arr.sonarr.configured:
        return []
    today = date.today()
    cal = await arr.sonarr.call("GET", "calendar", params={"start": (today - timedelta(days=30)).isoformat(),
                                                           "end": (today + timedelta(days=60)).isoformat(), "includeSeries": "true"})
    out, seen = [], set()
    for ep in cal or []:
        s = ep.get("series") or {}
        if ep.get("episodeNumber") != 1 or (ep.get("seasonNumber") or 0) < 2 or not s.get("tmdbId") or s["tmdbId"] in seen:
            continue
        seen.add(s["tmdbId"])
        try:
            d = await tmdb.details("tv", int(s["tmdbId"]))
        except tmdb.TmdbError:
            continue
        when = (ep.get("airDate") or "")[:10]
        note = (tr("Staffel {0} ab {1}.{2}.", ep['seasonNumber'], when[8:10], when[5:7]) if when > today.isoformat()
                else tr("Staffel {0} läuft", ep['seasonNumber']))
        # .get: bei ungewoehnlichen Eintraegen (adult, ohne Namen) liefert tmdb.details nur key/kind/id/title
        out.append({k: d.get(k) for k in ("key", "kind", "id", "title", "year", "date", "rating", "votes", "overview", "poster", "backdrop")}
                   | {"note": note})
    return out


async def build_video(kind: str) -> dict:
    """Regale fuer Filme (movie) oder Serien (tv). Ein gescheitertes Regal faellt weg, die anderen bleiben."""
    name = tr("Film") if kind == "movie" else tr("Serie")
    shelves, errors = [], []
    hidden = _hidden()      # "Ausblenden" gilt ab dem naechsten Abgleich (Hinweis an der Kachel)

    async def add(sid: str, title: str, src: str, coro, **extra):
        try:
            items = [x for x in await coro if x["key"] not in hidden]
        except (tmdb.TmdbError, arr.ArrError) as e:
            errors.append(f"{title}: {e}")
            return
        if items:
            shelves.append({"id": sid, "title": title, "src": src, "items": items, **extra})

    await add("trend", tr("Angesagt diese Woche"), tr("TMDB, weltweit"), tmdb.listing(f"/trending/{kind}/week", kind, 20))
    await add("prov", tr("Beliebt bei Streamingdiensten") if kind == "movie" else tr("Läuft gerade bei Streamingdiensten"),
              tr("Abo in {0}, ", tmdb.region_name()) + (tr("erschienen in den letzten 12 Monaten") if kind == "movie" else tr("neue Folgen in den letzten 4 Monaten")),
              _provider_shelf(kind), chips=list(tmdb.PROVIDERS.values()))
    if kind == "movie":
        # statt "Im Kino"/"Bald im Kino": was digital oder auf
        # Blu-ray erschienen ist, also wirklich ladbar. Ohne Region: der erste digitale Start irgendwo reicht fuers Usenet.
        await add("neu", tr("Neu zum Laden"), tr("TMDB, digital oder Blu-ray in den letzten 3 Monaten"), _released())
    else:
        await add("staffeln", tr("Neue Staffeln deiner Serien"), tr("Sonarr-Kalender"), _new_seasons())
    try:
        bec = await _because(kind)
    except tmdb.TmdbError as e:
        errors.append(tr("Empfehlungen: {0}", e))
        bec = None
    bec_items = [x for x in bec[1] if x["key"] not in hidden] if bec else []
    if bec_items:
        shelves.append({"id": "weil", "title": tr("Weil du {0} gesehen hast", bec[0]), "src": tr("Jellyfin + TMDB-Empfehlungen"), "items": bec_items})
    await add("top", tr("Bestbewertet"), tr("TMDB, mindestens 2000 Stimmen"),
              tmdb.listing(f"/discover/{kind}", kind, 20, sort_by="vote_average.desc", **{"vote_count.gte": 2000}))
    if not shelves and errors:
        raise tmdb.TmdbError("; ".join(errors)[:300])
    log.info("Entdecken %s: %d Regale, %d Fehler", name, len(shelves), len(errors))
    return {"shelves": shelves, "errors": errors}


async def _released() -> list[dict]:
    today = date.today()
    return await tmdb.listing("/discover/movie", "movie", 20, sort_by="popularity.desc", with_release_type="4|5",
                              **{"release_date.gte": (today - timedelta(days=90)).isoformat(), "release_date.lte": today.isoformat(),
                                 "vote_count.gte": 20})


async def _video_job(ctx: scheduler.Ctx) -> str:
    if not tmdb.configured():
        return tr("nicht eingerichtet (TMDB_TOKEN fehlt)")
    parts = []
    for i, kind in enumerate(("movie", "tv")):
        ctx.progress(i / 2, tr("Filme") if kind == "movie" else tr("Serien"))
        data = await build_video(kind)
        _store(kind, data)
        parts.append((tr("Filme: {0} Regale", len(data['shelves'])) if kind == 'movie' else tr("Serien: {0} Regale", len(data['shelves'])))
                     + (tr(", {0} Fehler", len(data['errors'])) if data["errors"] else ""))
    return " · ".join(parts)


# --- Musik -----------------------------------------------------------------------------------------------------
def music_library() -> tuple[set[str], set[str]]:
    """YouTube-IDs und "kuenstler|titel" (ASCII, kompakt) aller vorhandenen Songs."""
    vids, names = set(), set()
    for r in db.q("SELECT source, source_id, alt_id, artist, title FROM tracks WHERE status='ok'"):
        for v in (r["source_id"] if r["source"] == "youtube" else None, r["alt_id"]):
            if v and ytmusic.VIDEO_ID.match(v):
                vids.add(v)
        if r["artist"] and r["title"]:
            names.add(_name_key(r["artist"], r["title"]))
    return vids, names


def _name_key(artist: str, title: str) -> str:
    main = upmatch.ARTIST_SPLIT.split(artist or "")[0]
    t = re.sub(r"\s*[\(\[].*?[\)\]]", "", title or "")   # (feat. …), [Official Video]
    # ASCII-Schreibweise ("Die Ärzte" = "Die Aerzte", "P!nk" = "Pink"): Vorschlaege kommen oft anders geschrieben
    return upmatch.compact(upmatch.ascii_name(main)) + "|" + upmatch.compact(upmatch.ascii_name(t))


def in_library(x: dict, lib: tuple[set[str], set[str]]) -> bool:
    return x.get("vid") in lib[0] or _name_key(x.get("artist") or "", x.get("title") or "") in lib[1]


async def _seed_vid(t) -> str | None:
    """YouTube-ID eines Titels als Ausgangspunkt fuers Radio. Zuerst der passende Song bei YouTube Music (einmal gesucht, dann
    gemerkt): das Radio zu einem Video-Upload bringt vor allem weitere Uploads (2026-12-04 mit Chill gesehen: Phonk-Edits).
    Ohne Treffer die eigene ID (YouTube-Quelle oder Ersatz)."""
    own = t["source_id"] if t["source"] == "youtube" and ytmusic.VIDEO_ID.match(t["source_id"] or "") else (
        t["alt_id"] if t["alt_id"] and ytmusic.VIDEO_ID.match(t["alt_id"]) else None)
    memo = db.kv_get("discover:seeds") or {}
    if str(t["id"]) not in memo:
        hit = await ytmusic.search_song(t["artist"] or "", t["title"] or "") if (t["artist"] or t["title"]) else None
        await asyncio.sleep(PAUSE)
        memo = db.kv_get("discover:seeds") or {}
        memo[str(t["id"])] = hit["vid"] if hit else ""
        db.kv_set("discover:seeds", memo)
    return memo[str(t["id"])] or own


def _seeds(pid: int) -> list:
    rows = db.q("SELECT id, source, source_id, alt_id, artist, title FROM tracks WHERE playlist_id=? AND status='ok' "
                "ORDER BY added DESC, id DESC", (pid,))
    new, rest = list(rows[:SEEDS_NEW]), list(rows[SEEDS_NEW:])
    return new + random.sample(rest, min(SEEDS_RANDOM, len(rest)))


def rank(hits: dict[str, dict], lib, hidden: set[str], banned: set[str], limit: int = MUSIC_SHELF) -> list[dict]:
    """Vorschlaege nach Zahl der Titel, zu denen sie kamen; Vorhandenes, Ausgeblendetes und abgelehnte Kuenstler fallen weg.
    Erst alle mit mindestens zwei Treffern (die einzelnen driften, bei Chill Richtung Charts), dann auffuellen."""
    pool = [x for x in hits.values() if x["key"] not in hidden and not in_library(x, lib)
            and upmatch.compact(upmatch.ARTIST_SPLIT.split(x["artist"])[0]) not in banned]
    pool.sort(key=lambda x: (-x["n"], bool(x.get("ugc")), x["order"]))   # gleich oft: Songs vor Fan-Uploads
    return pool[:limit]


async def _radio_shelf(pid: int, name: str, lib, hidden, banned) -> dict | None:
    hits: dict[str, dict] = {}
    seeds_used = 0
    for t in _seeds(pid):
        try:
            vid = await _seed_vid(t)
            if not vid:
                continue
            tracks = await ytmusic.radio(vid, RADIO_LEN)
        except ytmusic.YtmError as e:
            log.warning("Radio zu %s – %s: %s", t["artist"], t["title"], e)
            continue
        seeds_used += 1
        for x in tracks:
            h = hits.setdefault(x["key"], {**x, "n": 0, "seeds": [], "order": len(hits), "pl": pid})
            h["n"] += 1
            if t["artist"] and t["artist"] not in h["seeds"]:
                h["seeds"].append(t["artist"])
        await asyncio.sleep(PAUSE)
    items = rank(hits, lib, hidden, banned)
    if not items:
        return None
    return {"id": f"pl{pid}", "title": tr("Mehr wie {0}", name), "src": tr("YouTube Music, Radio zu {0} deiner Titel", seeds_used), "items": items,
            "pl": pid}


async def _because_music(lib, hidden, banned) -> dict | None:
    t = db.one("SELECT t.*, p.name AS pl_name FROM tracks t JOIN playlists p ON p.id=t.playlist_id WHERE t.status='ok' "
               "ORDER BY t.added DESC, t.id DESC LIMIT 1")
    if not t:
        return None
    vid = await _seed_vid(t)
    if not vid:
        return None
    hits = {}
    for x in await ytmusic.radio(vid, RADIO_LEN):
        hits[x["key"]] = {**x, "n": 1, "seeds": [t["artist"] or ""], "order": len(hits), "pl": t["playlist_id"]}
    items = rank(hits, lib, hidden, banned, 20)
    artist = upmatch.ARTIST_SPLIT.split(t["artist"] or "?")[0]
    return {"id": "weil", "title": tr("Weil du {0} magst", artist), "src": tr("zuletzt in {0}: „{1}“", t['pl_name'], t['title']), "items": items,
            "pl": t["playlist_id"]} if items else None


async def _charts(lib, hidden: set[str] = frozenset()) -> dict | None:
    """Deezer-Charts. Vorhandenes bleibt (mit Kennzeichen "vorhanden"), "Gefaellt nicht" faellt beim naechsten Abgleich weg."""
    items = []
    for c in await ytmusic.deezer_top(30):
        try:
            hit = await ytmusic.search_song(c["artist"], c["title"])
        except ytmusic.YtmError:
            hit = None
        await asyncio.sleep(PAUSE)
        if hit and hit["key"] not in hidden:
            items.append({**hit, "artist": c["artist"], "title": c["title"], "sec": c["sec"] or hit.get("sec"), "rank": c["rank"],
                          "n": 0, "seeds": [], "pl": None})
    return {"id": "top", "title": tr("Charts"), "src": f"Deezer “{ytmusic.chart()[1]}”", "items": items} if items else None


async def build_music() -> dict:
    lib, hidden, banned = music_library(), _hidden(), _disliked_artists()
    shelves, errors = [], []
    pls = db.q("SELECT p.id, p.name, COUNT(t.id) AS n FROM playlists p JOIN tracks t ON t.playlist_id=p.id AND t.status='ok' "
               "WHERE p.enabled=1 GROUP BY p.id HAVING n >= 5 ORDER BY n DESC")
    for p in pls:
        sh = await _radio_shelf(p["id"], p["name"], lib, hidden, banned)
        if sh:
            shelves.append(sh)
        else:
            errors.append(tr("Mehr wie {0}: keine Vorschläge (YouTube Music nicht erreichbar?)", p['name']))
    for label, coro in ((tr("Weil du … magst"), _because_music(lib, hidden, banned)), (tr("Charts"), _charts(lib, hidden))):
        try:
            sh = await coro
        except ytmusic.YtmError as e:
            errors.append(f"{label}: {e}")
            continue
        if sh:
            shelves.append(sh)
    if not shelves:
        raise ytmusic.YtmError("; ".join(errors)[:300] or tr("keine Playlists mit mindestens 5 Titeln"))
    return {"shelves": shelves, "errors": errors}


def cleanup_previews() -> int:
    d, n = _preview_dir(), 0
    for p in d.iterdir():
        if time.time() - p.stat().st_mtime > PREVIEW_DAYS * 86400:
            p.unlink(missing_ok=True)
            n += 1
    return n


async def _music_job(ctx: scheduler.Ctx) -> str:
    ctx.progress(None, "YouTube Music")
    cleanup_previews()
    data = await build_music()
    _store("music", data)
    return tr("{0} Regale, {1} Vorschläge", len(data['shelves']), sum((len(s['items']) for s in data['shelves']))) + (
        tr(", {0} Fehler", len(data['errors'])) if data["errors"] else "")


scheduler.register(scheduler.Job("entdecken-video", "Entdecken: Filme & Serien", _video_job, every=6 * 3600, first_delay=120))
scheduler.register(scheduler.Job("entdecken-musik", "Entdecken: Musik", _music_job, every=24 * 3600, first_delay=300))
JOB_OF = {"movie": "entdecken-video", "tv": "entdecken-video", "music": "entdecken-musik"}


@events.topic("discover", every=5.0)
def _topic():
    return [stored(k).get("at") for k in ("movie", "tv", "music")] + [scheduler.is_running(j) for j in ("entdecken-video", "entdecken-musik")]


# --- Status aus der Bibliothek ----------------------------------------------------------------------------------
async def video_status(kind: str) -> dict[str, dict]:
    """key ("movie-123"/"tv-456") -> {'st': have|dl|wanted, 'id': Radarr/Sonarr-ID}. 60 s Zwischenspeicher."""
    hit = _status_cache.get(kind)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    a = arr.radarr if kind == "movie" else arr.sonarr
    out: dict[str, dict] = {}
    if a.configured:
        try:
            lib, q = await a.library(), await a.queue()
        except arr.ArrError as e:
            log.warning("Entdecken-Status: %s", e)
            return {}
        loading = {r.get("movieId") if kind == "movie" else r.get("seriesId") for r in q}
        for x in lib:
            if not x.get("tmdbId"):
                continue
            if kind == "movie":
                st = "have" if x.get("hasFile") else ("dl" if x["id"] in loading else "wanted")
            else:
                s = x.get("statistics") or {}
                have, total = s.get("episodeFileCount") or 0, s.get("episodeCount") or 0
                st = "dl" if x["id"] in loading else ("have" if total and have >= total else "wanted")
            out[f"{kind}-{x['tmdbId']}"] = {"st": st, "id": x["id"]}
    _status_cache[kind] = (time.monotonic() + STATUS_TTL, out)
    return out


def forget_status(kind: str) -> None:
    _status_cache.pop(kind, None)


STATUS_LABEL = {"have": ("vorhanden", "have"), "dl": ("lädt", "dl"), "wanted": (None, "wanted")}


def badge(kind: str, st: str | None) -> tuple[str, str] | None:
    if not st:
        return None
    if st == "wanted":
        return ("in Radarr" if kind == "movie" else "in Sonarr"), "wanted"
    label, cls = STATUS_LABEL[st]
    return (tr(label) if label else None), cls


# --- Seiten ------------------------------------------------------------------------------------------------------
async def _page_ctx(tab: str) -> dict:
    kind = TABS[tab]
    data = stored(kind)
    hidden = _hidden()
    if kind == "music":
        lib = music_library()
        status = {}
        for sh in data.get("shelves") or []:
            for x in sh["items"]:
                if in_library(x, lib):
                    status[x["key"]] = {"st": "have"}
    else:
        status = await video_status(kind)
    shelves = data.get("shelves") or []
    spot, spot_from = None, None
    # Tipp bei Filmen/Serien aus "Beliebt bei Streamingdiensten" (alle Anbieter); die anderen
    # Regale nur, wenn dort nichts ohne Status mit Bild uebrig ist (sonst bliebe der Kopf leer)
    for sh in sorted(shelves, key=lambda sh: sh.get("id") != "prov") if kind != "music" else shelves:
        spot_from = sh["title"]
        spot = next((x for x in sh["items"] if x["key"] not in hidden and not status.get(x["key"])
                     and (x.get("backdrop") or kind == "music")), None)
        if spot:
            break
    configured = tmdb.configured() if kind != "music" else True
    return {"tab": tab, "kind": kind, "shelves": shelves, "errors": data.get("errors") or [], "at": data.get("at"), "spot": spot, "spot_from": spot_from,
            "status": status, "hidden": hidden, "configured": configured, "running": scheduler.is_running(JOB_OF[kind]),
            "badge": badge}


@router.get("/entdecken")
async def discover_root():
    return RedirectResponse("/entdecken/filme", status_code=302)


@router.get("/entdecken/{tab}", response_class=HTMLResponse)
async def discover_page(request: Request, tab: str):
    if tab not in TABS:
        return PlainTextResponse(tr("unbekannt"), status_code=404)
    return render(request, "entdecken.html", **await _page_ctx(tab))


@router.get("/_entdecken/stand", response_class=HTMLResponse)
async def discover_stand(request: Request):
    """Stand-Zeile oben: zeigt "Neue Vorschlaege anzeigen", sobald ein neuer Abgleich fertig ist (die Regale selbst bleiben)."""
    tab = request.query_params.get("tab")
    if tab not in TABS:
        return PlainTextResponse(tr("unbekannt"), status_code=404)
    kind = TABS[tab]
    return render(request, "_disc_stand.html", tab=tab, at=stored(kind).get("at"), shown=request.query_params.get("at") or None,
                  running=scheduler.is_running(JOB_OF[kind]))


@router.post("/entdecken/{tab}/abgleich", response_class=HTMLResponse)
async def discover_refresh(request: Request, tab: str):
    if tab not in TABS:
        return PlainTextResponse(tr("unbekannt"), status_code=404)
    kind = TABS[tab]
    started = scheduler.trigger(JOB_OF[kind])
    running = started or scheduler.is_running(JOB_OF[kind])
    flash = (tr("Abgleich läuft. Neue Vorschläge erscheinen hier als Hinweis."), "ok") if running else (
        tr("Abgleich nicht möglich (Hintergrunddienst aus)."), "warn")
    return render(request, "_disc_stand.html", tab=tab, at=stored(kind).get("at"), shown=request.query_params.get("at") or None,
                  running=running, flash=flash)


async def _arr_options(a: arr.Arr) -> tuple[list, list, str | None]:
    try:
        return await a.profiles(), await a.roots(), None
    except arr.ArrError as e:
        return [], [], str(e)


@router.get("/entdecken/d/{key}", response_class=HTMLResponse)
async def discover_detail(request: Request, key: str):
    m = re.fullmatch(r"(movie|tv)-(\d+)|yt-([A-Za-z0-9_-]{11})", key)
    if not m:
        return PlainTextResponse(tr("unbekannt"), status_code=404)
    hidden = key in _hidden()
    if m.group(3):
        x = find_item(key)
        if not x:
            return render(request, "_disc_detail.html", x=None, error=tr("Vorschlag nicht mehr vorhanden, bitte Seite neu laden."))
        lib = music_library()
        pls = db.q("SELECT id, name FROM playlists ORDER BY name")
        return render(request, "_disc_detail.html", x=x, kind="music", have=in_library(x, lib), playlists=pls, hidden=hidden,
                      pl=x.get("pl") or x["shelf"].get("pl"))
    kind, tid = m.group(1), int(m.group(2))
    try:
        d = await tmdb.details(kind, tid)
    except tmdb.TmdbError as e:
        return render(request, "_disc_detail.html", x=None, error=str(e))
    note = (find_item(key) or {}).get("note")
    st = (await video_status(kind)).get(key) or {}
    a = arr.radarr if kind == "movie" else arr.sonarr
    profiles, roots, err = await _arr_options(a) if a.configured else ([], [], tr("{0} ist nicht eingerichtet", a.name))
    chosen: set[int] = set()
    future = True
    if kind == "tv" and st.get("id"):
        try:
            s = await a.item(st["id"])
            chosen = {x["seasonNumber"] for x in s.get("seasons") or [] if x.get("monitored") and x.get("seasonNumber")}
            future = (s.get("monitorNewItems") or "all") == "all"
        except arr.ArrError:
            pass
    return render(request, "_disc_detail.html", x=d, kind=kind, st=st, bdg=badge(kind, st.get("st")), hidden=hidden, note=note,
                  profiles=profiles, roots=roots, arr_error=err, arr_name=a.name, chosen=chosen, future=future)


def _status_trigger(resp: Response, key: str, label: str, cls: str) -> Response:
    import json
    resp.headers["HX-Trigger"] = json.dumps({"saug:disc-status": {"key": key, "label": label, "cls": cls}})
    return resp


@router.post("/entdecken/add/movie", response_class=HTMLResponse)
async def discover_add_movie(request: Request):
    form = await request.form()
    tid = _int(form.get("tmdb"))
    a = arr.radarr
    stream = form.get("stream") == "1" and bool(settings.stream_tag)
    try:
        found = await a.lookup(f"tmdb:{tid}")
        item = next((x for x in found or [] if x.get("tmdbId") == tid), None)
        if not item:
            raise arr.ArrError(tr("Radarr kennt den Film nicht (TMDB-ID)"))
        if item.get("id"):
            raise arr.ArrError(tr("Der Film ist schon in Radarr."))
        tags = [await a.tag_id(settings.stream_tag)] if stream else None
        added = await a.add(item, _int(form.get("profile")), str(form.get("root") or ""), True, tags)
    except arr.ArrError as e:
        return render(request, "_disc_done.html", ok=False, text=str(e))
    forget_status("movie")
    from . import video
    video._forget("movie")
    video._added_at[("movie", added.get("id"))] = time.time()
    db.event("video", tr("Film hinzugefügt (Entdecken): {0} ({1})", added.get('title'), added.get('year'))
             + (tr(", Tag „{0}“ (AltMount)", settings.stream_tag) if stream else ""))
    st = {"step": 0, "label": "Radarr: angelegt", "pct": None, "title": added.get("title"), "done": False, "detail": ""}
    resp = render(request, "_video_stage.html", tab="filme", item_id=added.get("id"), st=st, stream=stream)
    return _status_trigger(resp, f"movie-{tid}", "in Radarr", "wanted")


def _int(v, default: int = 0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


@router.post("/entdecken/add/tv", response_class=HTMLResponse)
async def discover_add_tv(request: Request):
    form = await request.form()
    tid = _int(form.get("tmdb"))
    chosen = {_int(v) for v in form.getlist("season") if _int(v) > 0}
    # zur Wahl gezeigte Staffeln (TMDB-Nummern); Sonarr-Staffeln ausserhalb davon bleiben unveraendert (arr._season_list)
    shown = {_int(v) for v in form.getlist("shown") if _int(v) > 0} or None
    future = form.get("future") == "1"
    stream = form.get("stream") == "1" and bool(settings.stream_tag)
    a = arr.sonarr
    try:
        sid = ((await video_status("tv")).get(f"tv-{tid}") or {}).get("id")
        item = None
        if not sid:
            d = await tmdb.details("tv", tid)
            if not d.get("tvdb_id"):
                raise arr.ArrError(tr("TMDB kennt keine TVDB-ID für diese Serie, Sonarr kann sie so nicht finden."))
            found = await a.lookup(f"tvdb:{d['tvdb_id']}")
            item = next((x for x in found or [] if x.get("tvdbId") == d["tvdb_id"]), None)
            if not item:
                raise arr.ArrError(tr("Sonarr kennt die Serie nicht (TVDB-ID)"))
            sid = item.get("id")   # gerade anderswo angelegt, der Status-Zwischenspeicher (60 s) wusste es noch nicht
        if sid:   # schon in Sonarr: nur die Staffelauswahl aendern
            s = await a.set_seasons(sid, chosen, future, search=True, shown=shown)
            forget_status("tv")
            text = (tr("Staffeln {0} überwacht", ', '.join(map(str, sorted(chosen)))) + (", Sonarr sucht." if s.get("_searched") else ".")
                    if chosen else tr("Keine Staffel mehr überwacht."))
            db.event("video", tr("Serie {0}: Staffelauswahl geändert (Entdecken): {1}", s.get('title'), sorted(chosen) or tr("keine")))
            return _status_trigger(render(request, "_disc_done.html", ok=True, text=text), f"tv-{tid}", "in Sonarr", "wanted")
        if not chosen and not future:
            raise arr.ArrError(tr("Bitte mindestens eine Staffel wählen."))
        tags = [await a.tag_id(settings.stream_tag)] if stream else None
        added = await a.add_series(item, _int(form.get("profile")), str(form.get("root") or ""), chosen, future, True, tags, shown)
    except (arr.ArrError, tmdb.TmdbError) as e:
        return render(request, "_disc_done.html", ok=False, text=str(e))
    forget_status("tv")
    from . import video
    video._forget("series")
    video._added_at[("series", added.get("id"))] = time.time()
    db.event("video", tr("Serie hinzugefügt (Entdecken): {0}, Staffeln {1}", added.get('title'), sorted(chosen) or tr("keine"))
             + (tr(", künftige automatisch") if future else ""))
    st = {"step": 0, "label": "Sonarr: angelegt", "pct": None, "title": added.get("title"), "done": not chosen, "detail": ""}
    resp = render(request, "_video_stage.html", tab="serien", item_id=added.get("id"), st=st, stream=stream)
    return _status_trigger(resp, f"tv-{tid}", "in Sonarr", "wanted")


@router.post("/entdecken/add/track", response_class=HTMLResponse)
async def discover_add_track(request: Request):
    form = await request.form()
    key = str(form.get("key") or "")
    m = re.fullmatch(r"yt-([A-Za-z0-9_-]{11})", key)
    if not m:
        return render(request, "_disc_done.html", ok=False, text=tr("Unbekannter Vorschlag."))
    try:
        t = await manage.add_media(f"https://www.youtube.com/watch?v={m.group(1)}", _int(form.get("pl")))
    except manage.UserError as e:
        return render(request, "_disc_done.html", ok=False, text=str(e))
    pl = db.one("SELECT name FROM playlists WHERE id=?", (t["playlist_id"],))
    resp = render(request, "_disc_done.html", ok=True, text=tr("In „{0}“: {1} – {2}", pl['name'] if pl else '?', t['artist'], t['title']))
    return _status_trigger(resp, key, tr("vorhanden"), "have")


@router.post("/entdecken/hide", response_class=HTMLResponse)
async def discover_hide(request: Request):
    """Ausblenden / "Gefaellt nicht" (umschaltbar). Die Kachel bleibt ausgegraut an ihrem Platz, beim naechsten Abgleich fehlt sie."""
    import json
    form = await request.form()
    key = str(form.get("key") or "")[:40]
    if not re.fullmatch(r"(movie|tv)-\d+|yt-[A-Za-z0-9_-]{11}", key):
        return PlainTextResponse(tr("unbekannt"), status_code=400)
    if db.one("SELECT 1 FROM discover_hidden WHERE key=?", (key,)):
        db.ex("DELETE FROM discover_hidden WHERE key=?", (key,))
        on = False
    else:
        x = find_item(key) or {}
        artist = upmatch.compact(upmatch.ARTIST_SPLIT.split(x.get("artist") or "")[0]) if key.startswith("yt-") else None
        db.ex("INSERT INTO discover_hidden(key, artist, label, created) VALUES(?,?,?,?)",
              (key, artist or None, x.get("title"), db.now_iso()))
        on = True
    music = key.startswith("yt-")
    resp = render(request, "_disc_hide.html", key=key, on=on, music=music)
    resp.headers["HX-Trigger"] = json.dumps({"saug:disc-hide": {"key": key, "on": on}})
    return resp


# --- Hoerprobe (YouTube-Vorschlaege: 30 s aus der Mitte, mit yt-dlp geschnitten) ----------------------------------
def _preview_dir() -> Path:
    d = settings.data_dir / "discover-previews"
    d.mkdir(parents=True, exist_ok=True)
    return d


MEDIA = {".m4a": "audio/mp4", ".webm": "audio/webm", ".opus": "audio/ogg", ".mp3": "audio/mpeg"}


@router.get("/entdecken/hoerprobe/{vid}")
async def discover_preview(vid: str, d: float | None = None):
    if not ytmusic.VIDEO_ID.match(vid):
        return PlainTextResponse(tr("unbekannt"), status_code=404)
    return await serve_preview(vid, f"https://www.youtube.com/watch?v={vid}", preview_start(d))   # d: Laenge (Hinzufuegen › Suche)


def preview_start(duration: float | None) -> int:
    """Beginn der 30-s-Probe: 40 s, bei Titeln unter 80 s 40 % der Laenge (sonst kaeme nichts).
    Die Laenge kommt als Query-Parameter: nan/inf/negativ gelten als unbekannt (int(nan) waere ein 500)."""
    if not duration or not math.isfinite(duration) or duration <= 0 or duration >= 80:
        return 40
    return int(duration * 0.4)


async def serve_preview(key: str, url: str, start: int = 40):
    """30 s from `url` (yt-dlp, cut while downloading), cached as `key`.* for PREVIEW_DAYS. Also used by Add › search."""
    d = _preview_dir()

    def existing():
        return next((p for p in d.glob(f"{key}.*") if p.suffix in MEDIA), None)
    p = existing()
    if not p:
        # Nutzer zaehlen: nach release() ist locked() schon False, bevor der naechste Wartende sie haelt; wer dann die Sperre
        # entfernte, liess einen dritten Aufruf mit einer neuen Sperre parallel yt-dlp auf dieselbe Datei starten
        lock = _preview_locks.setdefault(key, asyncio.Lock())
        _preview_users[key] = _preview_users.get(key, 0) + 1
        try:
            async with lock:
                p = await _fetch_preview(key, url, d, existing, start)
        finally:
            _preview_users[key] -= 1
            if not _preview_users[key]:
                _preview_users.pop(key, None)
                _preview_locks.pop(key, None)
        if not p:
            return PlainTextResponse(tr("keine Hörprobe"), status_code=404)
    return FileResponse(p, media_type=MEDIA[p.suffix], headers={"Cache-Control": "private, max-age=86400"})


async def _fetch_preview(key: str, url: str, d: Path, existing, start: int = 40) -> Path | None:
    p = existing()                     # ein zweiter Aufruf fuer dasselbe Video hat gewartet: die Datei liegt jetzt da
    if p:
        return p
    try:
        _rc, _out, err = await ytdlp.call("--no-playlist", "--no-progress", "-f", "bestaudio[ext=m4a]/bestaudio",
                                          "--download-sections", f"*{start}-{start + 30}", "-o", f"{d}/{key}.%(ext)s",
                                          "--", url, timeout=90)
    except (asyncio.TimeoutError, OSError) as e:   # haengt oder yt-dlp fehlt (noch nicht installiert)
        err = f"{type(e).__name__}"
    p = existing()
    if not p:
        log.warning("Hörprobe %s: %s", key, ytdlp.reason(err))
    return p
