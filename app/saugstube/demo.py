"""Demo mode (DEMO=true): Saugstube with made-up sample data, for trying it out and for the README screenshots.

- Own data under DATA_DIR/demo (fresh on every start); your real database and music folder are never opened.
- Every service (Prowlarr, SABnzbd, Navidrome, Radarr, Sonarr, Jellyfin, TMDB) is answered by a fake inside this process
  (httpx.MockTransport). Nothing leaves the container; posters and covers are generated pictures.
  Exception: with a real TMDB_TOKEN, Discover asks the real TMDB (shelves and posters); library and history stay made up.
- Nothing can be changed: every POST except login, logout and the language switch is answered with "demo" (HTTP 409).
- Without a password the login is switched off, so a demo can be opened right away.
All names, titles and releases are invented.
"""
import hashlib
import json
import logging
import random
import shutil
import struct
import subprocess
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx

from .config import settings

log = logging.getLogger("saugstube.demo")
ALLOWED_POST = {"/login", "/logout", "/lang", "/usenet/search", "/video/lookup"}   # sign-in and pure searches
_real_client = httpx.AsyncClient

# --- Invented catalogue --------------------------------------------------------------------------------------
MOVIES = ["The Quiet Orbit", "Harbor of Glass", "Paper Lanterns", "Northbound Freight", "The Last Cartographer", "Salt and Static",
          "Midnight Ferry", "A House Without Doors", "Copper Sky", "The Long Exposure", "Velvet Hours", "Under the Ice Shelf",
          "Small Hours in Lisbon", "The Understudy", "Gravel Road Requiem", "Echo Valley", "The Weight of Feathers",
          "Lighthouse Protocol", "Second Summer", "Atlas of Dust", "The Night Archive", "Blue Hour Station", "Fault Lines",
          "Neon Tide", "The Beekeeper's Map", "Thin Ice Theory", "Glasshouse", "The Forgotten Frequency", "Marrow & Moss",
          "Tin Crown", "The Cartwright Affair", "Low Light", "Orchid Run", "Ninth Floor", "The Quiet Partner", "Wildfire Season",
          "Stillwater Lane", "Drift Ice", "The Telegraph Girl", "Afterglow District"]
SHOWS = ["Harbour Lights", "The Bureau of Lost Things", "Low Earth", "Kitchen Brigade", "Static Season", "Margins",
         "The Ferryman's Log", "Coldwater", "Night Shift Radio", "Parallel Avenue", "The Greenhouse", "Saltmarsh", "Dispatch",
         "Rooftop Gardens", "Second Act", "The Long Road North", "Tidewater", "Signal Hill", "The Archivists", "Paper Boats",
         "Quiet Quarters", "Northern Exposure Unit", "Brass & Bone", "The Night Desk"]
PLOTS = ["A retired {a} takes one last job that leads back to the town she left.", "Two {b}s race a storm across a frozen sea.",
         "A {a} discovers that the city's oldest map is still being drawn.", "When the power fails, a night-shift {a} keeps a radio station alive.",
         "A family of {b}s inherits a lighthouse and the secret below it.", "An overlooked {a} finds a message hidden in old film reels.",
         "Strangers on a ferry learn they share the same missing day.", "A {a} and a {b} open a restaurant in a town that never eats out."]
ROLES_A = ["cartographer", "radio host", "pilot", "archivist", "detective", "chef", "botanist", "teacher"]
ROLES_B = ["sister", "smuggler", "musician", "beekeeper", "engineer", "photographer"]
ARTISTS = ["Lumen Drift", "Velvet Static", "Paper Moons", "The Glass Orchard", "Nova Hale", "Kite Theory", "Low Tide Choir", "Mira Sol",
           "Oslo Rain", "Neon Pilgrims", "June Atlas", "Coastal Grid", "Fern & Ember", "Solar Bloom", "Quiet Engines", "Tamsin Vale",
           "Arctic Fern", "Polar Theater", "Sunday Circuit", "Hollow Pines"]
WORDS_A = ["Golden", "Late", "Silver", "Slow", "Paper", "Electric", "Hidden", "Northern", "Quiet", "Wild", "Neon", "Soft", "Distant",
           "Velvet", "Open", "Hollow", "Bright", "Last", "Midnight", "Little"]
WORDS_B = ["Static", "Train", "Rivers", "Signals", "Harbour", "Weather", "Satellites", "Gardens", "Echoes", "Lights", "Machines",
           "Hours", "Tides", "Mornings", "Avenue", "Season", "Fever", "Postcards", "Waves", "Skyline"]
PLAYLISTS = [("Likes", "https://soundcloud.com/demo-listener/likes", "soundcloud", 46),
             ("Deep Focus", "https://www.youtube.com/playlist?list=PLsaugstubeDemoFocus", "youtube", 38),
             ("Night Drive", "https://www.youtube.com/playlist?list=PLsaugstubeDemoDrive", "youtube", 31),
             ("Sunday Kitchen", "https://soundcloud.com/demo-listener/sets/sunday-kitchen", "soundcloud", 24)]
PALETTES = [((26, 35, 66), (196, 92, 70), (247, 198, 120)), ((16, 50, 58), (73, 160, 150), (236, 228, 196)),
            ((44, 22, 60), (190, 70, 120), (255, 180, 140)), ((20, 30, 40), (60, 110, 170), (210, 230, 250)),
            ((50, 38, 20), (200, 140, 60), (250, 230, 170)), ((18, 40, 28), (90, 150, 80), (230, 240, 190)),
            ((60, 20, 24), (220, 90, 60), (250, 210, 150)), ((24, 24, 30), (120, 100, 160), (240, 200, 230))]


def _rnd(seed) -> random.Random:
    return random.Random(hashlib.sha1(str(seed).encode()).hexdigest())


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


NOW = datetime.now(timezone.utc).replace(microsecond=0)


def _movie(i: int, kind: str) -> dict:
    names = MOVIES if kind == "movie" else SHOWS
    r = _rnd(f"{kind}{i}")
    title = names[i % len(names)]
    tid = (91000 if kind == "movie" else 92000) + i
    day = (NOW - timedelta(days=r.randint(20, 900))).date().isoformat()
    plot = r.choice(PLOTS).format(a=r.choice(ROLES_A), b=r.choice(ROLES_B))
    base = {"id": tid, "overview": plot, "vote_average": round(r.uniform(6.1, 8.7), 1), "vote_count": r.randint(300, 9000),
            "poster_path": f"/demo-{kind}-{tid}.png", "backdrop_path": f"/demo-{kind}-{tid}-wide.png", "popularity": r.uniform(10, 300)}
    if kind == "movie":
        return {**base, "title": title, "release_date": day}
    return {**base, "name": title, "first_air_date": day}


def catalogue(kind: str) -> list[dict]:
    n = len(MOVIES) if kind == "movie" else len(SHOWS)
    return [_movie(i, kind) for i in range(n)]


def _pick(kind: str, seed: str, n: int = 20) -> list[dict]:
    items = catalogue(kind)
    _rnd(seed).shuffle(items)
    return items[:n]


def _details(kind: str, tid: int) -> dict:
    base = next((x for x in catalogue(kind) if x["id"] == tid), None) or _movie(tid % 40, kind)
    r = _rnd(tid)
    d = {**base, "genres": [{"name": g} for g in r.sample(["Drama", "Mystery", "Comedy", "Science Fiction", "Thriller", "Adventure"], 2)],
         "external_ids": {"tvdb_id": 700000 + tid, "imdb_id": f"tt9{tid:06d}"}, "videos": {"results": []},
         "watch/providers": {"results": {settings.tmdb_region or "US": {"flatrate": [{"provider_name": r.choice(["Netflix", "Prime Video", "Disney+"])}]}}}}
    if kind == "movie":
        d["runtime"] = r.randint(88, 148)
    else:
        n = r.randint(1, 4)
        d.update(status="Returning Series", episode_run_time=[r.randint(28, 58)], networks=[{"name": r.choice(["Netflix", "HBO", "BBC One", "Apple TV+"])}],
                 seasons=[{"season_number": s, "name": f"Season {s}", "episode_count": r.randint(6, 10),
                           "air_date": (NOW - timedelta(days=400 * (n - s) + 30)).date().isoformat()} for s in range(1, n + 1)])
    return d


# --- Pictures (posters, covers): small PNGs with a gradient, a sun and a horizon ------------------------------------
def picture(seed: str, w: int = 200, h: int = 300) -> bytes:
    import numpy as np
    r = _rnd(seed)
    c1, c2, c3 = (np.array(c, np.float32) for c in r.choice(PALETTES))
    y, x = np.mgrid[0:h, 0:w].astype(np.float32)
    t = np.clip(y / h * 0.85 + x / w * 0.15, 0, 1)[..., None]
    img = c1 * (1 - t) + c2 * t
    cx, cy, rad = r.uniform(.25, .75) * w, r.uniform(.2, .5) * h, r.uniform(.16, .3) * min(w, h * .8)
    disc = np.clip((rad - np.hypot(x - cx, y - cy)) / 1.5, 0, 1)[..., None]
    img = img * (1 - disc) + c3 * disc
    hy = r.uniform(.6, .78) * h
    wave = hy + np.sin(x / w * np.pi * r.uniform(1, 3) + r.uniform(0, 6)) * h * .03
    land = np.clip((y - wave) / 1.5, 0, 1)[..., None]
    img = img * (1 - land * .7) + (c1 * .55) * land * .7
    raw = np.clip(img, 0, 255).astype(np.uint8)
    rows = b"".join(b"\x00" + raw[i].tobytes() for i in range(h))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(rows, 6)) + chunk(b"IEND", b"")


# --- Fake services ---------------------------------------------------------------------------------------------
def _arr_library(kind: str) -> list[dict]:
    out = []
    for i, x in enumerate(catalogue("movie" if kind == "movie" else "tv")[::3]):
        r = _rnd(f"lib{kind}{i}")
        title = x.get("title") or x.get("name")
        year = int((x.get("release_date") or x.get("first_air_date"))[:4])
        common = {"id": i + 1, "title": title, "year": year, "tmdbId": x["id"], "monitored": r.random() > .1, "overview": x["overview"],
                  "added": _iso(NOW - timedelta(days=r.randint(1, 400))), "images": [{"coverType": "poster", "remoteUrl": f"https://image.tmdb.org/t/p/original{x['poster_path']}"}]}
        if kind == "movie":
            has = r.random() > .25
            q = r.choice(["Bluray-1080p", "WEBDL-1080p", "Bluray-2160p", "WEBDL-2160p"])
            out.append({**common, "hasFile": has, "isAvailable": True, "sizeOnDisk": int(r.uniform(4, 28) * 1e9) if has else 0,
                        "movieFile": {"quality": {"quality": {"name": q}}} if has else None})
        else:
            seasons = r.randint(1, 5)
            total = seasons * r.randint(6, 10)
            have = total if r.random() > .3 else r.randint(0, total)
            out.append({**common, "tvdbId": 700000 + x["id"], "network": r.choice(["Netflix", "HBO", "BBC One", "Apple TV+", "AMC"]),
                        "status": r.choice(["continuing", "ended"]), "nextAiring": _iso(NOW + timedelta(days=r.randint(2, 40))) if r.random() > .5 else None,
                        "seasons": [{"seasonNumber": s, "monitored": True} for s in range(0, seasons + 1)],
                        "statistics": {"episodeFileCount": have, "episodeCount": total, "sizeOnDisk": int(have * 1.6e9)}})
    return out


def _arr_queue(kind: str) -> dict:
    lib = _arr_library(kind)
    rec = []
    for n, (idx, pct, left) in enumerate([(2, .64, "00:07:12"), (5, .18, "00:31:40")] if kind == "movie" else [(1, .41, "00:12:05")]):
        x = lib[idx]
        size = int(9e9)
        r = {"id": 500 + n, "title": f"{x['title'].replace(' ', '.')}.{x['year']}.1080p.WEB-DL.DDP5.1.H.264-DEMO", "size": size,
             "sizeleft": int(size * (1 - pct)), "timeleft": left, "status": "downloading", "trackedDownloadState": "downloading",
             "trackedDownloadStatus": "ok", "downloadClient": "SABnzbd"}
        if kind == "movie":
            r.update(movieId=x["id"], movie={"title": x["title"]})
        else:
            r.update(seriesId=x["id"], series={"title": x["title"]}, episode={"seasonNumber": 2, "episodeNumber": 4})
        rec.append(r)
    return {"records": rec, "totalRecords": len(rec)}


def _releases(query: str) -> list[dict]:
    r = _rnd(query)
    base = query.title() or "Lumen Drift"
    out = []
    for i, (fmt, size) in enumerate([("FLAC", 380e6), ("FLAC 24bit", 910e6), ("MP3 320", 140e6), ("WEB FLAC", 410e6), ("MP3 V0", 110e6)]):
        out.append({"guid": f"demo-{hashlib.sha1((query + str(i)).encode()).hexdigest()[:12]}", "protocol": "usenet",
                    "title": f"{base.replace(' ', '.')}-{r.choice(WORDS_A)}_{r.choice(WORDS_B)}-{2018 + i}-{fmt.replace(' ', '_')}-DEMO",
                    "size": int(size * r.uniform(.8, 1.2)), "indexer": r.choice(["DemoIndexer", "SampleNZB"]),
                    "publishDate": _iso(NOW - timedelta(days=r.randint(30, 2000))), "downloadUrl": "http://prowlarr/demo.nzb",
                    "grabs": r.randint(3, 400), "categories": [{"id": 3040, "name": "Audio/Lossless"}]})
    return out


def _json(data, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=data)


def handler(request: httpx.Request) -> httpx.Response:
    u = request.url
    host, path = u.host, u.path
    q = {k: v[-1] for k, v in parse_qs(u.query.decode() if isinstance(u.query, bytes) else str(u.query)).items()}
    if host in ("image.tmdb.org", "i.ytimg.com", "lh3.googleusercontent.com") or path.endswith((".jpg", ".png")):
        square = host != "image.tmdb.org"
        wide = "-wide" in path
        w, h = (300, 300) if square else ((1280, 720) if wide else (240, 360))
        return httpx.Response(200, content=picture(path, w, h), headers={"content-type": "image/png"})
    if host == "api.themoviedb.org":
        parts = path.split("/")[2:]   # /3/...
        if parts[:1] == ["configuration"]:
            return _json({"images": {}})
        if parts[:1] == ["trending"]:
            return _json({"results": _pick("movie" if parts[1] == "movie" else "tv", "trend" + parts[1])})
        if parts[:1] == ["discover"]:
            kind = "movie" if parts[1] == "movie" else "tv"
            return _json({"results": _pick(kind, json.dumps(q, sort_keys=True), 12)})
        if len(parts) >= 2 and parts[0] in ("movie", "tv") and parts[1].isdigit():
            kind = parts[0]
            if len(parts) > 2:   # recommendations, similar
                return _json({"results": _pick(kind, "rec" + parts[1])})
            return _json(_details(kind, int(parts[1])))
        return _json({"results": []})
    if host in ("radarr", "sonarr"):
        kind = "movie" if host == "radarr" else "series"
        p = path.split("/api/v3/", 1)[-1]
        if p == "system/status":
            return _json({"version": "5.14.0.9383" if kind == "movie" else "4.0.11.2680"})
        if p == kind:
            return _json(_arr_library(kind))
        if p.startswith(f"{kind}/") and p.split("/")[1].isdigit():
            iid = int(p.split("/")[1])
            return _json(next((x for x in _arr_library(kind) if x["id"] == iid), {"id": iid, "title": "?"}))
        if p == "queue":
            return _json(_arr_queue(kind))
        if p == "qualityprofile":
            return _json([{"id": 1, "name": "HD-1080p"}, {"id": 2, "name": "Ultra-HD"}])
        if p == "rootfolder":
            return _json([{"id": 1, "path": "/media/movies" if kind == "movie" else "/media/tv", "freeSpace": 2_400_000_000_000}])
        if p == "tag":
            return _json([{"id": 1, "label": "stream"}])
        if p in ("command", "calendar"):
            if p == "calendar" and REAL_TMDB:   # made-up shows have no real TMDB entry
                return _json([])
            if p == "calendar":
                shows = _arr_library("series")[:3]
                return _json([{"seasonNumber": 2 + i, "episodeNumber": 1, "airDate": (NOW + timedelta(days=5 + 9 * i)).date().isoformat(),
                               "series": {"tmdbId": s["tmdbId"], "title": s["title"]}} for i, s in enumerate(shows)])
            return _json([])
        if p.startswith("mediacover/"):
            return httpx.Response(200, content=picture(f"{kind}{p}", 200, 300), headers={"content-type": "image/png"})
        if p == "log":
            return _json({"records": []})
        if p.endswith("/lookup"):
            return _json([])
        return _json({})
    if host == "prowlarr":
        p = path.split("/api/v1/", 1)[-1]
        if p == "search":
            return _json(_releases(q.get("query", "")))
        if p == "system/status":
            return _json({"version": "1.28.2.4885"})
        if p == "indexer":
            return _json([{"id": 1, "name": "DemoIndexer", "enable": True, "protocol": "usenet", "fields": []},
                          {"id": 2, "name": "SampleNZB", "enable": True, "protocol": "usenet", "fields": []}])
        if p in ("indexerstatus", "log"):
            return _json([] if p == "indexerstatus" else {"records": []})
        return _json({})
    if host == "sabnzbd":
        mode = q.get("mode")
        if mode == "version":
            return _json({"version": "4.4.1"})
        if mode == "get_cats":
            return _json({"categories": ["*", "movies", "tv", settings.sabnzbd_category]})
        if mode == "get_config":
            return _json({"config": {"misc": {"complete_dir": str(settings.media_dir / "downloads")},
                                     "categories": [{"name": settings.sabnzbd_category, "dir": settings.sabnzbd_category}]}})
        if mode == "queue":
            return _json({"queue": {"slots": []}})
        if mode == "history":
            return _json({"history": {"slots": []}})
        if mode == "warnings":
            return _json({"warnings": []})
        return _json({"status": True})
    if host == "navidrome":
        if path.startswith("/rest/"):
            method = path.split("/")[-1].removesuffix(".view")
            extra = {"getUser": {"user": {"username": "demo", "adminRole": True}}}.get(method, {})
            return _json({"subsonic-response": {"status": "ok", "version": "1.16.1", "serverVersion": "0.58.5", **extra}})
        if path == "/auth/login":
            return _json({"token": "demo"})
        return _json([])
    if host == "jellyfin":
        if path == "/System/Info":
            return _json({"Version": "10.10.7"})
        if path == "/Users":
            return _json([{"Id": "demo"}])
        if path.startswith("/Users/") and path.endswith("/Items/s1"):
            x = catalogue("tv")[3]
            return _json({"Name": x["name"], "ProviderIds": {"Tmdb": str(x["id"])}})
        if path.startswith("/Users/") and path.endswith("/Items") and REAL_TMDB:   # no made-up "because you watched"
            return _json({"Items": []})
        if path.startswith("/Users/") and path.endswith("/Items"):
            kind = "movie" if q.get("IncludeItemTypes") == "Movie" else "tv"
            x = catalogue(kind)[3]
            it = {"Name": x.get("title") or x.get("name"), "ProviderIds": {"Tmdb": str(x["id"])},
                  "UserData": {"LastPlayedDate": _iso(NOW - timedelta(days=2))}}
            if kind == "tv":
                it.update(SeriesId="s1", SeriesName=x["name"])
            return _json({"Items": [it]})
        if path == "/ScheduledTasks":
            return _json([{"Key": "RefreshLibrary", "State": "Idle", "LastExecutionResult": {"EndTimeUtc": _iso(NOW - timedelta(hours=3)), "Status": "Completed"}}])
        return _json([])
    return httpx.Response(404, json={"error": "demo: unknown service"})


REAL_TMDB = False   # DEMO=true plus a real TMDB_TOKEN: Discover shows real TMDB shelves and posters, the rest stays made up
TMDB_HOSTS = ("api.themoviedb.org", "image.tmdb.org")


class _Router(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        self.mock = httpx.MockTransport(handler)
        self.real = httpx.AsyncHTTPTransport() if REAL_TMDB else None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self.real and request.url.host in TMDB_HOSTS:
            return await self.real.handle_async_request(request)
        return await self.mock.handle_async_request(request)

    async def aclose(self) -> None:
        if self.real:
            await self.real.aclose()


class DemoClient(_real_client):
    def __init__(self, *args, **kw):
        kw["transport"] = _Router()
        super().__init__(*args, **kw)


# --- Setup and sample data -------------------------------------------------------------------------------------
def configure() -> None:
    """Fake services and keys (the demo folders are set in config.Settings already)."""
    global REAL_TMDB
    REAL_TMDB = bool(settings.tmdb_token)
    for name in ("prowlarr", "sabnzbd", "navidrome", "radarr", "sonarr", "jellyfin"):
        setattr(settings, f"{name}_url", f"http://{name}" + {"prowlarr": ":9696", "sabnzbd": ":8080", "navidrome": ":4533",
                                                             "radarr": ":7878", "sonarr": ":8989", "jellyfin": ":8096"}[name])
    for attr in ("prowlarr_api_key", "sabnzbd_api_key", "radarr_api_key", "sonarr_api_key", "jellyfin_api_key", "tmdb_token"):
        if not (attr == "tmdb_token" and REAL_TMDB):
            setattr(settings, attr, "demo")
    settings.navidrome_user, settings.navidrome_password = "demo", "demo"
    settings.music_server_env, settings.plex_token = "navidrome", ""
    settings.watchdog_logs_token = ""
    settings.background = False
    settings.update_check = False
    if not settings.auth_configured and not settings.forward_auth:
        settings.auth_disabled = True
    from . import services
    services.navidrome.url, services.navidrome.user, services.navidrome.password = settings.navidrome_url, "demo", "demo"
    httpx.AsyncClient = DemoClient
    for d in (settings.music_dir / settings.playlists_name, settings.media_dir / "downloads" / settings.sabnzbd_category, settings.previews_dir):
        d.mkdir(parents=True, exist_ok=True)


def _tone(dest: Path, freq: float, bright: bool) -> str | None:
    """A short chord as preview (needs ffmpeg; without it the page shows no player)."""
    ff = shutil.which("ffmpeg")
    if not ff:
        return None
    src = "+".join(f"sin({2 * 3.14159 * f}*t)*{a}" for f, a in ((freq, .3), (freq * 1.25, .2), (freq * 1.5, .2))
                   ) + ("+random(0)*0.02" if bright else "")
    try:
        subprocess.run([ff, "-v", "error", "-y", "-f", "lavfi", "-i", f"aevalsrc='{src}*exp(-mod(t,1.2)*1.5)':s=44100:d=12",
                        "-c:a", "libopus", "-b:a", "128k" if bright else "48k", str(dest)], check=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return dest.name


def seed() -> None:
    from . import db, quality
    from .i18n import default_lang, tr
    L = default_lang()

    def ago(**kw) -> str:
        return _iso(NOW - timedelta(**kw))
    r = random.Random(7)
    for table in ("upgrades", "downloads", "trash", "tracks", "albums", "playlists", "events", "jobs", "kv", "discover_hidden", "nd_marks"):
        db.ex(f"DELETE FROM {table}")
    for f in settings.previews_dir.glob("demo-*"):
        f.unlink()
    pl_ids, tracks = {}, []
    for pi, (name, url, src, n) in enumerate(PLAYLISTS):
        pid = db.ex("INSERT INTO playlists(name,url,enabled,created,last_sync,entries) VALUES(?,?,1,?,?,?)",
                    (name, url, ago(days=200 - 30 * pi), ago(hours=2 + pi, minutes=13 * pi), n))
        pl_ids[name] = pid
        for k in range(n):
            artist = r.choice(ARTISTS)
            title = f"{r.choice(WORDS_A)} {r.choice(WORDS_B)}"
            roll = r.random()
            if src == "soundcloud":
                fmt, br = ("aac", 160) if roll < .55 else (("mp3", 128) if roll < .7 else (("opus", 256) if roll < .9 else ("mp3", 320)))
            else:
                fmt, br = ("opus", 130) if roll < .6 else (("opus", 256) if roll < .85 else ("mp3", 320))
            status = "missing" if r.random() < .05 else "ok"
            sid = f"{src[:2]}{pi}{k:03d}"
            via = "ersatz" if status == "ok" and r.random() < .06 else "original"
            rel = f"{settings.playlists_name}/{name}/{artist} - {title} [{sid}].{ 'opus' if fmt == 'opus' else ('m4a' if fmt == 'aac' else fmt)}"
            dur = r.randint(150, 330)
            tid = db.ex("""INSERT INTO tracks(playlist_id,source,source_id,url,title,artist,duration,position,status,file,format,bitrate,
                           via,reason,added,updated,size,upgrade_checked) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (pid, src, sid, f"{url}#{sid}", title, artist, dur, k, status, rel if status == "ok" else None,
                         fmt if status == "ok" else None, br if status == "ok" else None, via,
                         None if status == "ok" else "Video unavailable · kein Treffer", ago(days=r.randint(1, 190), hours=k),
                         ago(days=r.randint(0, 20)), int(dur * br * 125) if status == "ok" else None,
                         ago(days=r.randint(1, 25)) if r.random() < .6 else None))
            tracks.append({"id": tid, "artist": artist, "title": title, "fmt": fmt, "br": br, "status": status, "dur": dur, "pl": name})
    # albums (whole releases from Usenet)
    for i, (artist, album, year) in enumerate([("Lumen Drift", "Weightless Cities", 2023), ("The Glass Orchard", "Field Recordings", 2021),
                                               ("Nova Hale", "Small Hours", 2024)]):
        db.ex("INSERT INTO albums(path,artist,album,year,files,fmt,added) VALUES(?,?,?,?,?,?,?)",
              (f"{settings.albums_name}/{artist}/{album} ({year})", artist, album, str(year), 9 + i, "opus 256", ago(days=10 + 20 * i)))
    # upgrade suggestions waiting for a decision, plus history for the statistics page
    low = [t for t in tracks if t["status"] == "ok" and quality.level(t["fmt"], t["br"]) <= 2]
    r.shuffle(low)
    prev = settings.previews_dir
    for i, t in enumerate(low[:5]):
        fmt, br = (("opus", 256), ("opus", 256), ("mp3", 320), ("opus", 256), ("mp3", 320))[i]
        old_p = _tone(prev / f"demo-{i}-old.opus", 220 + 30 * i, False)
        new_p = _tone(prev / f"demo-{i}-new.opus", 220 + 30 * i, True)
        rel = f"{t['artist'].replace(' ', '.')}-{t['title'].replace(' ', '_')}-WEB-{2019 + i}-{'FLAC' if fmt == 'opus' else 'MP3'}-DEMO"
        db.ex("""INSERT INTO upgrades(track_id,release,fmt,level,status,staged,file,new_length,new_format,new_bitrate,fp_score,cutoff_khz,
                 drop_db,suspect,preview_old,preview_new,message,created) VALUES(?,?,?,?,'ready',?,?,?,?,?,?,?,?,0,?,?,?,?)""",
              (t["id"], rel, "FLAC" if fmt == "opus" else "MP3 320", quality.level(fmt, br), str(settings.media_dir / "downloads" / rel),
               str(settings.media_dir / "downloads" / rel / f"0{i + 1} - {t['title']}.flac"), t["dur"] + r.choice([-1, 0, 1]), fmt, br,
               round(r.uniform(.9, .99), 2), round(r.uniform(19.6, 21.9), 1), round(r.uniform(.5, 2.5), 1), old_p, new_p,
               f"Treffer: {t['title']}", ago(hours=3 + 5 * i)))
    for i, t in enumerate(low[5:25]):
        status = "replaced" if i % 5 else "rejected"
        db.ex("INSERT INTO upgrades(track_id,release,fmt,level,status,created,decided,fp_score) VALUES(?,?,?,?,?,?,?,?)",
              (t["id"], f"{t['artist'].replace(' ', '.')}-{t['title'].replace(' ', '_')}-FLAC-DEMO", "FLAC", 4, status,
               ago(days=12 * i + 3), ago(days=12 * i + 2), round(r.uniform(.8, .99), 2)))
        if status == "replaced":
            db.ex("UPDATE tracks SET format='opus', bitrate=256 WHERE id=?", (t["id"],))
    # downloads
    pid = pl_ids["Deep Focus"]
    for title, kind, status, prog, msg, mins in [
            ("Kite.Theory-Late_Signals-2024-WEB-FLAC-DEMO", "add", "downloading", .62, "Downloading · 0:01:48", 4),
            ("Solar.Bloom-Paper_Harbour-2022-FLAC-DEMO", "upgrade", "queued", None, "Queued", 2),
            ("Mira.Sol-Quiet_Weather-2021-WEB-FLAC-DEMO", "add", "done", 1.0, "Album “Quiet Weather” (11 tracks, opus 256)", 95),
            ("June.Atlas-Northern_Lights-2020-MP3-320-DEMO", "add", "failed", None, "Repair failed, not enough repair blocks", 260)]:
        db.ex("""INSERT INTO downloads(nzo_id,kind,title,size,fmt,playlist_id,status,progress,message,created,updated,finished,indexer)
                 VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
              (f"SABnzbd_nzo_demo{mins}", kind, title, r.randint(120, 600) * 10**6, "FLAC", pid, status, prog, msg, ago(minutes=mins),
               ago(minutes=max(1, mins - 3)), ago(minutes=mins - 20) if status in ("done", "failed") else None, "DemoIndexer"))
    # jobs and events
    jobs = {"sync": ("ok", 2 * 60, 4 * 60, "Likes: 3 new · Deep Focus: 1 new · Night Drive: 0 new · Sunday Kitchen: 0 new"),
            "upgrade-scan": ("ok", 9 * 60, 15 * 60, "100 tracks searched, 7 with a matching release, 5 candidates downloaded"),
            "duplikate": ("ok", 20 * 60, 4 * 60, "2 duplicates"), "verbindungen": ("ok", 25, 35, tr("alle erreichbar", lang=L)),
            "ytdlp-update": ("ok", 11 * 60, 13 * 60, "yt-dlp 2026.11.24 (up to date)"), "papierkorb": ("ok", 6 * 60, 18 * 60, "3 files purged")}
    for name, (st, before, after, msg) in jobs.items():
        db.ex("INSERT OR REPLACE INTO jobs(name,status,started,finished,next_run,message) VALUES(?,?,?,?,?,?)",
              (name, st, ago(minutes=before + 1), ago(minutes=before), _iso(NOW + timedelta(minutes=after)), msg))
    for mins, kind, level, text in [(3, "upgrade", "info", "Suggestion ready: Lumen Drift – Weightless (FLAC)"),
                                    (40, "download", "info", "Album “Quiet Weather” (11 tracks, opus 256) under Albums/Mira Sol"),
                                    (75, "sync", "info", "Likes: 3 new"), (130, "verbindung", "info", "SABnzbd: reachable"),
                                    (260, "download", "warn", "SABnzbd: June.Atlas-Northern_Lights: repair failed"),
                                    (600, "upgrade", "info", "Replaced: Velvet Static – Silver Tides (aac 160 → opus 256)"),
                                    (1500, "start", "info", "Saugstube started (demo)")]:
        db.ex("INSERT INTO events(ts,kind,level,text) VALUES(?,?,?,?)", (ago(minutes=mins), kind, level, text))
    db.kv_set("ytdlp_version", "2026.11.24")
    db.kv_set("connections", {**{n: {"ok": True, "detail": d} for n, d in [
        ("Prowlarr", "Prowlarr 1.28.2.4885"), ("SABnzbd", tr("Kategorie {0} vorhanden", settings.sabnzbd_category, lang=L)),
        ("Navidrome", "Navidrome 0.58.5"), ("Radarr", "Radarr 5.14.0.9383"), ("Sonarr", "Sonarr 4.0.11.2680"),
        ("Jellyfin", "Jellyfin 10.10.7"), ("TMDB", tr("TMDB erreichbar", lang=L))]}, "_checked": ago(minutes=25)})
    # music discovery shelves (normally YouTube Music radio and Deezer charts)
    shelves = []
    for sid, title, src in [("pl1", tr("Mehr wie {0}", "Deep Focus", lang=L), "YouTube Music"),
                            ("weil", tr("Weil du {0} magst", "Lumen Drift", lang=L), "YouTube Music"),
                            ("top", tr("Charts"), "Deezer")]:
        items = []
        for k in range(14):
            vid = hashlib.sha1(f"{sid}{k}".encode()).hexdigest()[:11]
            items.append({"key": f"yt-{vid}", "kind": "track", "vid": vid, "title": f"{r.choice(WORDS_A)} {r.choice(WORDS_B)}",
                          "artist": r.choice(ARTISTS), "sec": r.randint(150, 300), "cover": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                          "n": r.choice([1, 1, 2, 3]), "rank": k + 1 if sid == "top" else None})
        shelves.append({"id": sid, "title": title, "src": src, "items": items})
    db.kv_set("discover:music", {"shelves": shelves, "errors": [], "at": db.now_iso()})


async def warm() -> None:
    """Build the movie and show shelves through the normal code path (answered by the fake TMDB/Radarr/Sonarr/Jellyfin)."""
    from . import discover
    for kind in ("movie", "tv"):
        try:
            discover._store(kind, await discover.build_video(kind))
        except Exception as e:  # noqa: BLE001 - a demo without shelves still works
            log.warning("Demo: shelves for %s not built: %s", kind, e)


async def start() -> None:
    seed()
    await warm()
    log.warning("DEMO mode: sample data in %s, fake services, changes are disabled.", settings.data_dir)
