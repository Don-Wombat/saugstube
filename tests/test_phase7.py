"""Phase 7: Filme und Serien ueber Radarr/Sonarr (gefaelschte API), Poster-Freigabeliste, Statusfilter."""
import pytest

from saugstube import arr, db, extras, video
from saugstube.config import settings

MOVIES = [{"id": 1, "title": "Der Pate", "year": 1972, "hasFile": True, "monitored": True, "sizeOnDisk": 8e9,
           "movieFile": {"quality": {"quality": {"name": "Bluray-1080p"}}}},
          {"id": 2, "title": "Dune: Part Three", "year": 2027, "hasFile": False, "monitored": True, "isAvailable": False},
          {"id": 3, "title": "Alien", "year": 1979, "hasFile": False, "monitored": True, "isAvailable": True},
          {"id": 4, "title": "Alter Film", "year": 1950, "hasFile": False, "monitored": False}]
SERIES = [{"id": 9, "title": "Dark", "year": 2017, "monitored": True, "status": "ended", "network": "Netflix",
           "statistics": {"episodeFileCount": 26, "episodeCount": 26, "sizeOnDisk": 3e10},
           "seasons": [{"seasonNumber": 0}, {"seasonNumber": 1}, {"seasonNumber": 2}, {"seasonNumber": 3}]}]


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setattr(settings, "radarr_api_key", "r")
    monkeypatch.setattr(settings, "sonarr_api_key", "s")
    calls = []

    async def call(self, method, path, **kw):
        calls.append((self.kind, method, path, kw))
        if path in ("movie", "series") and method == "GET":
            return MOVIES if self.kind == "movie" else SERIES
        if path == "queue":
            return {"records": [{"movieId": 3, "movie": {"title": "Alien"}, "title": "Alien.1979.1080p", "size": 100, "sizeleft": 25,
                                 "timeleft": "00:05:00", "trackedDownloadState": "downloading"}]}
        if path.endswith("/lookup"):
            return [{"title": "Heat", "year": 1995, "tmdbId": 949, "images": [{"coverType": "poster", "remoteUrl": "https://image.tmdb.org/t/p/x.jpg"}]},
                    {"id": 1, "title": "Der Pate", "year": 1972}]
        if path == "qualityprofile":
            return [{"id": 4, "name": "HD-1080p"}]
        if path == "rootfolder":
            return [{"path": "/media/movies"}]
        if method == "POST" and path == "movie":
            return {"id": 42, "title": kw["json"]["title"], "year": kw["json"]["year"], "tags": kw["json"].get("tags", [])}
        if path == "tag":
            return [{"id": 3, "label": "4k"}] if method == "GET" else {"id": 7, "label": kw["json"]["label"]}
        if path == "command":
            return []
        if method == "GET" and path.startswith("movie/"):
            return dict(next(m for m in MOVIES if m["id"] == int(path.split("/")[1])))
        return None
    monkeypatch.setattr(arr.Arr, "call", call)
    video._lib_cache.clear()
    return calls


async def test_library_normalized(fake):
    items = {x["id"]: x for x in await video.library("movie")}
    assert items[1]["status"] == "vorhanden" and items[1]["quality"] == "Bluray-1080p"
    assert items[2]["status"] == "unveröffentlicht" and items[3]["status"] == "fehlt" and items[4]["status"] == "nicht überwacht"
    s = (await video.library("series"))[0]
    assert s["status"] == "vorhanden" and (s["have"], s["total"], s["seasons"], s["ended"]) == (26, 26, 3, True)
    q = await video.queue("movie")
    assert q[0]["progress"] == 0.75 and q[0]["title"] == "Alien"


async def test_add_payload(fake):
    item = {"title": "Heat", "year": 1995, "tmdbId": 949}
    await arr.radarr.add(item, 4, "/media/movies", True)
    _, method, path, kw = fake[-1]
    body = kw["json"]
    assert (method, path) == ("POST", "movie") and body["qualityProfileId"] == 4 and body["rootFolderPath"] == "/media/movies"
    assert body["addOptions"]["searchForMovie"] is True and body["monitored"] is True


def test_video_pages(logged_in, fake):
    r = logged_in.get("/video?tab=filme")
    assert r.status_code == 200 and "Der Pate" in r.text and "unveröffentlicht" in r.text and "Alien.1979" not in r.text
    assert 'class="flash' not in r.text          # keine leeren Hinweis-Kaesten in den Zeilen
    r = logged_in.get("/video?tab=filme&f=fehlt", headers={"HX-Request": "true", "HX-Target": "video-lib"})
    assert "Alien" in r.text and "Der Pate" not in r.text
    assert "Dark" in logged_in.get("/video?tab=serien").text
    r = logged_in.post("/video/lookup", data={"tab": "filme", "term": "heat"}, headers={"HX-Request": "true"})
    assert "Heat" in r.text and "schon in der Bibliothek" in r.text and "HD-1080p" in r.text
    assert "/poster/remote?u=https%3A//image.tmdb.org" in r.text
    token = r.text.split('name="token" value="')[1].split('"')[0]
    r = logged_in.post("/video/add", data={"token": token, "profile": "4", "root": "/media/movies", "search": "1"}, headers={"HX-Request": "true"})
    assert "angelegt" in r.text and 'hx-get="/video/filme/' in r.text and r.headers.get("HX-Trigger") == "video-changed"
    r = logged_in.post("/video/filme/3/search", headers={"HX-Request": "true"})
    assert "Suche gestartet" in r.text and 'id="v-3" class="just"' in r.text
    r = logged_in.post("/video/filme/77/delete", headers={"HX-Request": "true"})
    assert r.text.lstrip().startswith("<tr") and "Entfernt" in r.text


def test_video_unconfigured(logged_in, monkeypatch):
    monkeypatch.setattr(settings, "radarr_api_key", "")
    assert "nicht eingerichtet" in logged_in.get("/video").text


def test_remote_poster_allowlist():
    assert arr.remote_allowed("https://image.tmdb.org/t/p/w500/x.jpg")
    assert not arr.remote_allowed("http://image.tmdb.org/x.jpg")
    assert not arr.remote_allowed("https://169.254.169.254/latest")
    assert not arr.remote_allowed("https://image.tmdb.org.evil.com/x.jpg")


def test_status_ignores_unconfigured(monkeypatch):
    monkeypatch.setattr(settings, "radarr_api_key", "")
    db.kv_set("connections", {"Radarr": {"ok": False, "detail": "API-Key fehlt"}, "_checked": "x"})
    assert "Radarr" not in extras.status()["connections"]


async def test_stream_tag_and_stage(fake, monkeypatch):
    """5858: Tag "stream" anlegen und mitgeben. 61a7: Stufen der Anfrage."""
    assert await arr.radarr.tag_id("stream") == 7                       # fehlte: angelegt
    assert await arr.radarr.tag_id("4K") == 3
    await arr.radarr.add({"title": "Heat", "year": 1995, "tmdbId": 949}, 4, "/media/movies", True, [7])
    assert fake[-1][3]["json"]["tags"] == [7]
    st = await arr.radarr.stage(3)          # Alien: in der Warteschlange, 75 %
    assert st["step"] == 2 and st["pct"] == 75 and "SABnzbd" in st["label"] and not st["done"]
    st = await arr.radarr.stage(2)          # Dune: keine Datei, nicht in der Queue, keine Suche aktiv
    assert st["step"] == 1 and st["done"] and "Keine passende" in st["label"]
    st = await arr.radarr.stage(2, added_at=__import__("time").time())
    assert st["step"] == 1 and not st["done"]                         # gerade angelegt: Suche gilt als laufend


def test_jellyfin(logged_in, fake, monkeypatch):
    """285e: Scan anstossen, Fortschritt anzeigen."""
    from saugstube import jellyfin
    monkeypatch.setattr(settings, "jellyfin_api_key", "jf")
    calls = []
    state = {"running": False}

    async def call(method, path, **kw):
        calls.append((method, path))
        if path == "/ScheduledTasks":
            return [{"Key": "RefreshLibrary", "State": "Running" if state["running"] else "Idle", "CurrentProgressPercentage": 37.4,
                     "LastExecutionResult": {"EndTimeUtc": "2026-11-08T01:00:00.000Z", "Status": "Completed"}}]
        if path == "/Library/Refresh":
            state["running"] = True
        return None
    monkeypatch.setattr(jellyfin, "_call", call)
    r = logged_in.get("/video?tab=filme")
    assert 'hx-get="/_jellyfin" hx-trigger="load"' in r.text          # Karte laedt nachtraeglich, haelt die Seite nicht auf
    assert "letzter Scan" in logged_in.get("/_jellyfin", headers={"HX-Request": "true"}).text
    r = logged_in.post("/jellyfin/scan", headers={"HX-Request": "true"})
    assert ("POST", "/Library/Refresh") in calls and "Scan gestartet" in r.text and "37 %" in r.text and "data-morph" in r.text


def test_overview_media_cards(logged_in, fake):
    """5907: Filme und Serien gleichwertig auf der Uebersicht."""
    r = logged_in.get("/uebersicht")
    assert "Filme" in r.text and "Serien" in r.text and "Alien" in r.text   # Warteschlange: Alien laedt
    assert "26/26</b> Folgen" in r.text



async def test_review_jellyfin_unreachable(monkeypatch):
    import httpx
    from saugstube import jellyfin
    monkeypatch.setattr(settings, "jellyfin_api_key", "jf")
    monkeypatch.setattr(settings, "jellyfin_url", "http://127.0.0.1:9")   # nichts lauscht dort
    try:
        await jellyfin.scan()
    except jellyfin.JellyfinError as e:
        assert "nicht erreichbar" in str(e)
    else:
        raise AssertionError("JellyfinError erwartet")


async def test_review_summary_fills_cache_when_slow(fake, monkeypatch):
    """Langsame Bibliothek: Uebersicht wartet 3 s, der Abruf laeuft weiter und fuellt den Zwischenspeicher."""
    import asyncio
    orig = video.library

    async def slow(kind, fresh=False):
        await asyncio.sleep(0.3)
        return await orig(kind, fresh)
    monkeypatch.setattr(video, "library", slow)
    real_wait = asyncio.wait_for
    monkeypatch.setattr(video.asyncio, "wait_for", lambda aw, t: real_wait(aw, 0.05))
    s1 = await video.summary("movie")
    assert "lädt noch" in s1["error"]
    await asyncio.sleep(0.4)
    assert "movie" in video._lib_cache                               # Abruf lief weiter und hat gefuellt


def test_review_failed_row_action_keeps_row(logged_in, fake, monkeypatch):
    """Review 2026-12-24: scheiterte die Aktion, verschwand die Zeile (als waere der Film entfernt)."""
    assert "Alien" in logged_in.get("/video?tab=filme").text   # Zwischenspeicher gefuellt

    async def down(self, item_id):
        raise arr.ArrError("Radarr nicht erreichbar")
    monkeypatch.setattr(arr.Arr, "search", down)
    r = logged_in.post("/video/filme/3/search", headers={"HX-Request": "true"})
    assert 'id="v-3"' in r.text and "Radarr nicht erreichbar" in r.text
