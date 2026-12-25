"""Entdecken (0.16.0): Regale aus TMDB/YouTube Music (gefaelscht), Status aus Radarr/Sonarr/Songs, Hinzufuegen, Staffelauswahl."""
import json
import time

import pytest

from saugstube import arr, db, discover, manage, tmdb, ytmusic
from saugstube.config import settings


def _tm(i, kind="movie", **kw):
    base = {"id": i, "vote_average": 7.5, "vote_count": 3000, "overview": f"Inhalt {i}", "poster_path": f"/p{i}.jpg",
            "backdrop_path": f"/b{i}.jpg"}
    base.update({"title": f"Film {i}", "release_date": "2024-05-01"} if kind == "movie" else {"name": f"Serie {i}", "first_air_date": "2022-01-01"})
    return {**base, **kw}


@pytest.fixture
def fake_tmdb(monkeypatch):
    monkeypatch.setattr(settings, "tmdb_token", "kurzerschluessel")
    tmdb._detail_cache.clear()
    calls = []

    async def get(path, **params):
        calls.append((path, params))
        kind = "tv" if "/tv" in path else "movie"
        if path.startswith("/trending/"):
            return {"results": [_tm(1, kind), _tm(2, kind), _tm(3, kind, adult=True)]}
        if path.startswith("/discover/") and "with_watch_providers" in params:
            pid = params["with_watch_providers"]
            return {"results": [_tm(10, kind), _tm(10 + pid, kind)]}
        if path == "/discover/movie" and params.get("with_release_type") == "4|5":
            return {"results": [_tm(60)]}
        if path.startswith("/discover/"):
            return {"results": [_tm(50, kind)]}
        if path == "/tv/7":
            return {**_tm(7, "tv"), "seasons": [{"season_number": 0, "episode_count": 2}, {"season_number": 1, "episode_count": 8, "name": "Staffel 1"},
                                              {"season_number": 2, "episode_count": 10, "name": "Staffel 2", "air_date": "2024-02-01"}],
                    "external_ids": {"tvdb_id": 777}, "watch/providers": {"results": {"DE": {"flatrate": [{"provider_name": "Netflix"}]}}},
                    "videos": {"results": [{"site": "YouTube", "type": "Trailer", "key": "abcdefghijk"}]}, "genres": [{"name": "Drama"}]}
        if path.startswith("/movie/"):
            return {**_tm(int(path.split("/")[2])), "runtime": 120, "external_ids": {}}
        raise tmdb.TmdbError("nicht gefunden")
    monkeypatch.setattr(tmdb, "get", get)
    return calls


@pytest.fixture
def fake_arr(monkeypatch):
    monkeypatch.setattr(settings, "radarr_api_key", "r")
    monkeypatch.setattr(settings, "sonarr_api_key", "s")
    discover._status_cache.clear()
    calls = []
    series = {"id": 5, "title": "Serie 7", "tmdbId": 7, "tvdbId": 777, "monitorNewItems": "all",
              "statistics": {"episodeFileCount": 3, "episodeCount": 18},
              "seasons": [{"seasonNumber": 0, "monitored": False}, {"seasonNumber": 1, "monitored": True}, {"seasonNumber": 2, "monitored": False}]}

    async def call(self, method, path, **kw):
        calls.append((self.kind, method, path, kw))
        if method == "GET" and path == "movie":
            return [{"id": 11, "tmdbId": 1, "hasFile": True}, {"id": 12, "tmdbId": 2, "hasFile": False}]
        if method == "GET" and path == "series":
            return [series] if fake_arr_state["series"] else []
        if path == "queue":
            return {"records": [{"movieId": 12}]}
        if path == "movie/lookup":
            return [{"title": "Film 60", "year": 2024, "tmdbId": 60}]
        if path == "series/lookup":
            return [{"title": "Serie 7", "tvdbId": 777, "seasons": [{"seasonNumber": 0}, {"seasonNumber": 1}, {"seasonNumber": 2}]}]
        if path in ("qualityprofile",):
            return [{"id": 4, "name": "HD-1080p"}]
        if path == "rootfolder":
            return [{"path": "/media/x"}]
        if method == "POST" and path in ("movie", "series"):
            return {"id": 99, "title": kw["json"]["title"], "year": kw["json"].get("year")}
        if method == "GET" and path == "series/5":
            return json.loads(json.dumps(series))
        if method == "PUT":
            return kw["json"]
        if path in ("command", "calendar", "tag"):
            return []
        return None
    fake_arr_state = {"series": True}
    monkeypatch.setattr(arr.Arr, "call", call)
    return calls, fake_arr_state


async def test_build_video_shelves(fake_tmdb, monkeypatch):
    monkeypatch.setattr(settings, "jellyfin_api_key", "")
    monkeypatch.setattr(settings, "sonarr_api_key", "")
    data = await discover.build_video("movie")
    ids = [s["id"] for s in data["shelves"]]
    assert ids == ["trend", "prov", "neu", "top"]
    assert [x["key"] for x in data["shelves"][2]["items"]] == ["movie-60"]
    trend = data["shelves"][0]["items"]
    assert [x["key"] for x in trend] == ["movie-1", "movie-2"]          # adult faellt weg
    assert trend[0]["poster"] == "https://image.tmdb.org/t/p/w342/p1.jpg"
    prov = {x["key"]: x["prov"] for x in data["shelves"][1]["items"]}
    assert prov["movie-10"] == ["Netflix", "Prime Video", "Disney+"]     # bei allen drei: zusammengefasst
    assert prov["movie-18"] == ["Netflix"]
    assert data["errors"] == []


async def test_build_video_drops_hidden(fake_tmdb, monkeypatch):
    """Review 2026-12-05: "Ausblenden" sagt "fehlt ab dem naechsten Abgleich", der Abgleich nahm es aber wieder auf."""
    monkeypatch.setattr(settings, "jellyfin_api_key", "")
    monkeypatch.setattr(settings, "sonarr_api_key", "")
    db.ex("DELETE FROM discover_hidden")
    db.ex("INSERT INTO discover_hidden(key, artist, label, created) VALUES('movie-1', NULL, 'x', ?)", (db.now_iso(),))
    try:
        data = await discover.build_video("movie")
    finally:
        db.ex("DELETE FROM discover_hidden")
    assert [x["key"] for x in data["shelves"][0]["items"]] == ["movie-2"]


async def test_new_seasons_survives_odd_tmdb_entry(monkeypatch):
    """Review 2026-12-05: ein adult-/namenloser TMDB-Eintrag (tmdb.details ohne year/date ...) brach den ganzen Video-Abgleich ab."""
    monkeypatch.setattr(settings, "sonarr_api_key", "s")
    tmdb._detail_cache.clear()

    async def call(self, method, path, **kw):
        return [{"episodeNumber": 1, "seasonNumber": 2, "airDate": "2000-01-01", "series": {"tmdbId": 4242}}]

    async def get(path, **params):
        return {"id": 4242, "adult": True, "name": "X"}
    monkeypatch.setattr(arr.Arr, "call", call)
    monkeypatch.setattr(tmdb, "get", get)
    out = await discover._new_seasons()
    tmdb._detail_cache.clear()
    assert out[0]["key"] == "tv-4242" and out[0]["year"] is None and out[0]["note"] == "Staffel 2 läuft"


async def test_tmdb_html_answer_is_tmdb_error(monkeypatch):
    import httpx
    monkeypatch.setattr(settings, "tmdb_token", "abc")

    class Client:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, **kw):
            return httpx.Response(200, text="<html>Wartung</html>")
    monkeypatch.setattr(httpx, "AsyncClient", Client)
    with pytest.raises(tmdb.TmdbError):
        await tmdb.get("/trending/movie/week")


def test_tmdb_auth_modes(monkeypatch):
    monkeypatch.setattr(settings, "tmdb_token", "abc")
    assert tmdb._auth() == ({}, {"api_key": "abc"})
    jwt = "eyJ" + "a" * 60 + ".b.c"
    monkeypatch.setattr(settings, "tmdb_token", jwt)
    assert tmdb._auth()[0] == {"Authorization": f"Bearer {jwt}"}


async def test_video_status(fake_arr):
    st = await discover.video_status("movie")
    assert st["movie-1"]["st"] == "have" and st["movie-2"]["st"] == "dl"
    st = await discover.video_status("tv")
    assert st["tv-7"] == {"st": "wanted", "id": 5}


def _seed_movie():
    discover._store("movie", {"shelves": [{"id": "trend", "title": "Angesagt diese Woche", "src": "TMDB", "items": [
        tmdb.norm(_tm(1), "movie"), tmdb.norm(_tm(2), "movie"), tmdb.norm(_tm(60), "movie")]},
        {"id": "prov", "title": "Streaming", "src": "x", "chips": ["Netflix"], "items": [{**tmdb.norm(_tm(60), "movie"), "prov": ["Netflix"]}]}],
        "errors": []})


def test_spot_aus_streaming_regal(logged_in, fake_arr, monkeypatch):
    """Tipp kommt aus "Beliebt bei Streamingdiensten", auch wenn das erste Regal einen freien Titel hat."""
    monkeypatch.setattr(settings, "tmdb_token", "x")
    discover._store("movie", {"shelves": [{"id": "trend", "title": "Angesagt diese Woche", "src": "TMDB", "items": [tmdb.norm(_tm(3), "movie")]},
        {"id": "prov", "title": "Beliebt bei Streamingdiensten", "src": "x", "chips": ["Netflix"],
         "items": [{**tmdb.norm(_tm(61), "movie"), "prov": ["Netflix"]}]}], "errors": []})
    html = logged_in.get("/entdecken/filme").text
    spot = html[html.index('id="dspot"'):html.index('id="dspot"') + 3000]
    assert "Film 61" in spot and "Tipp aus „Beliebt bei Streamingdiensten“" in spot
    # Streaming-Regal ohne freien Titel: Rueckfall auf die uebrigen Regale
    discover._store("movie", {"shelves": [{"id": "trend", "title": "Angesagt diese Woche", "src": "TMDB", "items": [tmdb.norm(_tm(3), "movie")]},
        {"id": "prov", "title": "Beliebt bei Streamingdiensten", "src": "x", "items": [{**tmdb.norm(_tm(1), "movie"), "prov": ["Netflix"]}]}], "errors": []})
    html = logged_in.get("/entdecken/filme").text
    assert "Tipp aus „Angesagt diese Woche“" in html


def test_page_movies(logged_in, fake_arr, monkeypatch):
    monkeypatch.setattr(settings, "tmdb_token", "x")
    _seed_movie()
    r = logged_in.get("/entdecken", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/entdecken/filme"
    r = logged_in.get("/entdecken/filme")
    assert r.status_code == 200
    html = r.text
    assert "Filme entdecken" in html and "Angesagt diese Woche" in html
    assert 'id="dc-trend-movie-1"' in html and "vorhanden" in html and "lädt" in html
    assert 'id="dspot"' in html and "Film 60" in html                      # Spotlight: erster ohne Status
    assert 'data-prov="Netflix"' in html and "nicht von TMDB unterstützt" in html
    assert 'href="/entdecken"' in html                                      # eigener Bereich in der Navigation
    assert 'data-topic="discover"' in html and "hx-trigger=\"every" not in html


def test_page_not_configured(logged_in, monkeypatch):
    monkeypatch.setattr(settings, "tmdb_token", "")
    r = logged_in.get("/entdecken/serien")
    assert "TMDB_TOKEN" in r.text


def test_stand_shows_new(logged_in, monkeypatch):
    monkeypatch.setattr(settings, "tmdb_token", "x")
    _seed_movie()
    at = discover.stored("movie")["at"]
    r = logged_in.get(f"/_entdecken/stand?tab=filme&at={at}")
    assert "Neue Vorschläge anzeigen" not in r.text
    r = logged_in.get("/_entdecken/stand?tab=filme&at=2000-01-01T00:00:00Z")
    assert "Neue Vorschläge anzeigen" in r.text


def test_detail_tv_seasons(logged_in, fake_tmdb, fake_arr):
    r = logged_in.get("/entdecken/d/tv-7")
    html = r.text
    assert "Staffelauswahl speichern" in html                              # schon in Sonarr
    assert 'name="season" value="1" checked' in html and 'name="season" value="2">' in html
    assert 'value="0"' not in html                                         # Specials nicht
    assert "abcdefghijk" in html and "Netflix" in html


def test_detail_tv_new_series_all_checked(logged_in, fake_tmdb, fake_arr):
    fake_arr[1]["series"] = False
    html = logged_in.get("/entdecken/d/tv-7").text
    assert "Zu Sonarr hinzufügen" in html
    assert 'name="season" value="1" checked' in html and 'name="season" value="2" checked' in html
    assert 'name="profile"' in html


def test_add_movie(logged_in, fake_arr):
    calls = fake_arr[0]
    r = logged_in.post("/entdecken/add/movie", data={"tmdb": "60", "profile": "4", "root": "/media/x"})
    assert r.status_code == 200 and "Radarr: angelegt" in r.text
    post = next(c for c in calls if c[1] == "POST" and c[2] == "movie")
    assert post[3]["json"]["qualityProfileId"] == 4 and post[3]["json"]["addOptions"]["searchForMovie"] is True
    trig = json.loads(r.headers["HX-Trigger"])["saug:disc-status"]
    assert trig == {"key": "movie-60", "label": "in Radarr", "cls": "wanted"}


def test_add_tv_new_with_seasons(logged_in, fake_tmdb, fake_arr):
    calls, state = fake_arr
    state["series"] = False
    r = logged_in.post("/entdecken/add/tv", data={"tmdb": "7", "season": ["2"], "profile": "4", "root": "/media/x"})
    assert "Sonarr: angelegt" in r.text
    body = next(c for c in calls if c[1] == "POST" and c[2] == "series")[3]["json"]
    assert {s["seasonNumber"]: s["monitored"] for s in body["seasons"]} == {0: False, 1: False, 2: True}
    assert "monitor" not in body["addOptions"] and body["addOptions"]["searchForMissingEpisodes"] is True
    assert body["monitorNewItems"] == "none"


def test_add_tv_existing_changes_seasons(logged_in, fake_tmdb, fake_arr):
    calls, _ = fake_arr
    r = logged_in.post("/entdecken/add/tv", data={"tmdb": "7", "season": ["1", "2"], "future": "1"})
    assert "Staffeln 1, 2 überwacht" in r.text
    put = next(c for c in calls if c[1] == "PUT")[3]["json"]
    assert {s["seasonNumber"]: s["monitored"] for s in put["seasons"]} == {0: False, 1: True, 2: True}
    assert put["monitorNewItems"] == "all"
    assert any(c[2] == "command" and c[3]["json"]["name"] == "SeriesSearch" for c in calls if c[1] == "POST")


def test_add_tv_keeps_seasons_tmdb_does_not_show(logged_in, fake_tmdb, fake_arr):
    """Review 2026-12-05: Sonarr zaehlt nach TVDB (Anime: 1 TMDB-Staffel, 5 bei TVDB). Nicht gezeigte Staffeln bleiben,
    nur abwaehlen startet keine Suche."""
    calls, _ = fake_arr
    r = logged_in.post("/entdecken/add/tv", data={"tmdb": "7", "season": ["1"], "shown": ["1"]})
    assert "Staffeln 1 überwacht." in r.text and "sucht" not in r.text
    put = next(c for c in calls if c[1] == "PUT")[3]["json"]
    assert {s["seasonNumber"]: s["monitored"] for s in put["seasons"]} == {0: False, 1: True, 2: False}
    assert not any(c[2] == "command" for c in calls if c[1] == "POST")


def test_add_tv_new_all_shown_monitors_unknown_seasons(logged_in, fake_tmdb, fake_arr):
    calls, state = fake_arr
    state["series"] = False
    logged_in.post("/entdecken/add/tv", data={"tmdb": "7", "season": ["1"], "shown": ["1"], "profile": "4", "root": "/media/x"})
    body = next(c for c in calls if c[1] == "POST" and c[2] == "series")[3]["json"]
    assert {s["seasonNumber"]: s["monitored"] for s in body["seasons"]} == {0: False, 1: True, 2: True}


def test_add_tv_stale_status_changes_seasons(logged_in, fake_tmdb, fake_arr, monkeypatch):
    """Review 2026-12-05: gerade unter Filme & Serien angelegt, der Status-Zwischenspeicher weiss es noch nicht."""
    calls, _ = fake_arr
    discover._status_cache["tv"] = (time.monotonic() + 60, {})

    async def lookup(term):
        return [{"id": 5, "title": "Serie 7", "tvdbId": 777, "seasons": []}]
    monkeypatch.setattr(arr.sonarr, "lookup", lookup)
    r = logged_in.post("/entdecken/add/tv", data={"tmdb": "7", "season": ["1", "2"], "shown": ["1", "2"]})
    assert "Staffeln 1, 2 überwacht, Sonarr sucht." in r.text
    assert not any(c[1] == "POST" and c[2] == "series" for c in calls)
    assert any(c[1] == "PUT" and c[2] == "series/5" for c in calls)


def test_add_tv_nothing_chosen(logged_in, fake_tmdb, fake_arr):
    fake_arr[1]["series"] = False
    r = logged_in.post("/entdecken/add/tv", data={"tmdb": "7"})
    assert "mindestens eine Staffel" in r.text


# --- Musik ---------------------------------------------------------------------------------------------------------
def _yt(vid, artist="A", title="T"):
    return {"key": f"yt-{vid}", "kind": "track", "vid": vid, "title": title, "artist": artist, "sec": 150, "cover": None}


def _vid(i):
    return f"vid{i:08d}"


@pytest.fixture
def music_db():
    db.ex("DELETE FROM tracks")
    db.ex("DELETE FROM playlists")
    db.ex("DELETE FROM discover_hidden")
    db.kv_set("discover:seeds", {})
    pid = db.ex("INSERT INTO playlists(name,url,created) VALUES('Techno','https://soundcloud.com/x/likes','2026-01-01T00:00:00Z')")
    for i in range(6):
        db.ex("INSERT INTO tracks(playlist_id,source,source_id,artist,title,status,added,updated) VALUES(?,?,?,?,?,'ok',?,?)",
              (pid, "youtube", _vid(i), f"Seed{i}", f"Lied {i}", f"2026-01-0{i + 1}T00:00:00Z", "x"))
    return pid


async def test_build_music_ranks_and_filters(music_db, monkeypatch):
    async def radio(vid, limit=25):
        i = int(vid[3:])
        out = [_yt(_vid(100), "Oft", "Kommt oft"), _yt(_vid(200 + i), f"Einzel{i}", "einmal")]
        if i == 0:
            out.append(_yt(_vid(1), "Seed1", "Lied 1"))            # schon vorhanden
            out.append(_yt(_vid(300), "Seed2", "Lied 2 (Official Video)"))   # vorhanden nach Name
        return out

    async def search(artist, title):   # Seeds: kein Song-Treffer (eigene ID), Charts: Treffer
        return None if artist.startswith("Seed") else _yt(_vid(900), artist, title)

    async def top(limit=30):
        return [{"artist": "Chart", "title": "Hit", "sec": 200, "rank": 1}]
    monkeypatch.setattr(ytmusic, "radio", radio)
    monkeypatch.setattr(ytmusic, "search_song", search)
    monkeypatch.setattr(ytmusic, "deezer_top", top)
    monkeypatch.setattr(discover, "PAUSE", 0)
    data = await discover.build_music()
    sh = {s["id"]: s for s in data["shelves"]}
    items = sh[f"pl{music_db}"]["items"]
    assert items[0]["key"] == f"yt-{_vid(100)}" and items[0]["n"] == 6 and items[0]["pl"] == music_db
    keys = {x["key"] for x in items}
    assert f"yt-{_vid(1)}" not in keys and f"yt-{_vid(300)}" not in keys
    assert sh[f"pl{music_db}"]["title"] == "Mehr wie Techno"
    assert sh["weil"]["title"] == "Weil du Seed5 magst"                    # zuletzt hinzugefuegt
    assert sh["top"]["items"][0]["rank"] == 1 and sh["top"]["items"][0]["vid"] == _vid(900)


async def test_charts_drop_disliked(monkeypatch):
    """Review 2026-12-05: "Gefaellt nicht" in Top Deutschland blieb nach jedem Abgleich stehen."""
    async def search(artist, title):
        return _yt(_vid(900 + int(title[-1])), artist, title)

    async def top(limit=30):
        return [{"artist": "Chart", "title": f"Hit{i}", "sec": 200, "rank": i + 1} for i in range(2)]
    monkeypatch.setattr(ytmusic, "search_song", search)
    monkeypatch.setattr(ytmusic, "deezer_top", top)
    monkeypatch.setattr(discover, "PAUSE", 0)
    sh = await discover._charts((set(), set()), {f"yt-{_vid(900)}"})
    assert [x["key"] for x in sh["items"]] == [f"yt-{_vid(901)}"]


def test_disliked_artist_dropped(music_db):
    for i, key in enumerate(("yt-aaaaaaaaaaa", "yt-bbbbbbbbbbb")):
        db.ex("INSERT INTO discover_hidden(key, artist, label, created) VALUES(?,?,?,?)", (key, "bose", "x", "t"))
    hits = {"yt-ccccccccccc": {**_yt("ccccccccccc", "Böse feat. X"), "n": 3, "order": 0},
            "yt-ddddddddddd": {**_yt("ddddddddddd", "Gut"), "n": 1, "order": 1}}
    out = discover.rank(hits, (set(), set()), discover._hidden(), discover._disliked_artists())
    assert [x["key"] for x in out] == ["yt-ddddddddddd"]


def _seed_music(pid):
    discover._store("music", {"shelves": [{"id": f"pl{pid}", "title": "Mehr wie Techno", "src": "YouTube Music", "pl": pid,
                                           "items": [{**_yt("ccccccccccc", "Neu", "Song"), "n": 3, "seeds": ["Seed1"], "pl": pid},
                                                     {**_yt(_vid(0), "Seed0", "Lied 0"), "n": 1, "seeds": [], "pl": pid}]}], "errors": []})


def test_music_page_and_detail(logged_in, music_db):
    _seed_music(music_db)
    html = logged_in.get("/entdecken/musik").text
    assert "Mehr wie Techno" in html and "3× passend" in html
    assert 'id="dc-pl%d-yt-%s"' % (music_db, _vid(0)) in html and "vorhanden" in html
    d = logged_in.get("/entdecken/d/yt-ccccccccccc").text
    assert "In Playlist laden" in d and "/entdecken/hoerprobe/ccccccccccc" in d and "Gefällt nicht" in d
    assert f'<option value="{music_db}" selected>' in d


def test_add_track(logged_in, music_db, monkeypatch):
    _seed_music(music_db)
    seen = {}

    async def add_media(url, pid):
        seen["url"], seen["pid"] = url, pid
        return {"playlist_id": pid, "artist": "Neu", "title": "Song"}
    monkeypatch.setattr(manage, "add_media", add_media)
    r = logged_in.post("/entdecken/add/track", data={"key": "yt-ccccccccccc", "pl": str(music_db)})
    assert seen == {"url": "https://www.youtube.com/watch?v=ccccccccccc", "pid": music_db}
    assert "In „Techno“: Neu – Song" in r.text
    assert json.loads(r.headers["HX-Trigger"])["saug:disc-status"]["cls"] == "have"


def test_hide_toggle(logged_in, music_db):
    _seed_music(music_db)
    r = logged_in.post("/entdecken/hide", data={"key": "yt-ccccccccccc"})
    assert '<span>Wieder zeigen</span>' in r.text and 'class="off" aria-hidden="true">Gefällt nicht' in r.text
    assert json.loads(r.headers["HX-Trigger"])["saug:disc-hide"]["on"] is True
    assert db.one("SELECT artist FROM discover_hidden WHERE key='yt-ccccccccccc'")["artist"] == "neu"
    r = logged_in.post("/entdecken/hide", data={"key": "yt-ccccccccccc"})
    assert '<span>Gefällt nicht</span>' in r.text and not db.one("SELECT 1 FROM discover_hidden")
    assert logged_in.post("/entdecken/hide", data={"key": "../etc"}).status_code == 400


def test_preview_rejects_bad_id(logged_in):
    assert logged_in.get("/entdecken/hoerprobe/..%2Fx").status_code == 404
    assert logged_in.get("/entdecken/hoerprobe/kurz").status_code == 404


def test_ytmusic_norm():
    x = ytmusic.norm({"videoId": "abcdefghijk", "title": "Fine Day (HARDTEKK)", "artists": [{"name": "ALYX."}], "length": "2:11",
                      "thumbnail": [{"url": "s", "width": 60}, {"url": "b", "width": 226}]})
    assert x == {"key": "yt-abcdefghijk", "kind": "track", "vid": "abcdefghijk", "title": "Fine Day (HARDTEKK)", "artist": "ALYX.",
                 "sec": 131, "cover": "b", "ugc": False}
    assert ytmusic.norm({"videoId": None}) is None
    u = ytmusic.norm({"videoId": "abcdefghijk", "title": "TurboKevin - Pieces [HARDTEKK]", "videoType": "MUSIC_VIDEO_TYPE_UGC",
                      "artists": [{"name": "TurboKevin"}, {"name": "34.165Likes"}]})
    assert (u["artist"], u["title"], u["ugc"]) == ("TurboKevin", "Pieces [HARDTEKK]", True)
    v = ytmusic.norm({"videoId": "abcdefghijk", "title": "Song", "artists": [{"name": "Celina B"}, {"name": "53.259 Aufrufe"}]})
    assert v["artist"] == "Celina B"


def test_poster_hosts_include_youtube():
    assert arr.remote_allowed("https://lh3.googleusercontent.com/abc=w226")
    assert not arr.remote_allowed("http://lh3.googleusercontent.com/abc")


def test_ytmusic_numeric_artist_kept():
    """Review 2026-12-05: Bands, die nur aus Ziffern heissen ("311"), fielen als Like-Zahl weg."""
    x = {"videoId": "abcdefghijk", "title": "Amber", "artists": [{"name": "311"}]}
    assert ytmusic.norm(x)["artist"] == "311"
    x = {"videoId": "abcdefghijk", "title": "Song", "artists": [{"name": "TurboKevin"}, {"name": "34.165Likes"}]}
    assert ytmusic.norm(x)["artist"] == "TurboKevin"
    x["artists"][1]["name"] = "34.165"
    assert ytmusic.norm(x)["artist"] == "TurboKevin"


async def test_preview_does_not_wait_for_other_video(monkeypatch, tmp_path):
    """Review 2026-12-05: eine haengende Hoerprobe (yt-dlp bis 90 s) hielt mit der globalen Sperre alle anderen auf."""
    import asyncio
    from saugstube import ytdlp
    monkeypatch.setattr(discover, "_preview_dir", lambda: tmp_path)
    slow = asyncio.Event()

    async def call(*args, timeout=None):
        vid = args[-1][-11:]
        if vid == "aaaaaaaaaaa":
            await slow.wait()
        (tmp_path / f"{vid}.m4a").write_bytes(b"x")
        return 0, "", ""
    monkeypatch.setattr(ytdlp, "call", call)
    first = asyncio.create_task(discover.discover_preview("aaaaaaaaaaa"))
    await asyncio.sleep(0)
    r = await asyncio.wait_for(discover.discover_preview("bbbbbbbbbbb"), 2)
    assert r.status_code == 200
    slow.set()
    assert (await first).status_code == 200
    assert discover._preview_locks == {}


def test_library_key_ascii():
    """Review 2026-12-05: "Die Ärzte – Männer sind Schweine" ist vorhanden, "Die Aerzte – Maenner sind Schweine" ebenso."""
    assert discover._name_key("Die Ärzte", "Männer sind Schweine") == discover._name_key("Die Aerzte", "Maenner sind Schweine")
    assert discover._name_key("P!nk feat. X", "So What (Official Video)") == discover._name_key("Pink", "So What")
    assert discover._name_key("311", "Amber") != discover._name_key("312", "Amber")


def test_stream_box_tags_movie_and_series(logged_in, fake_tmdb, fake_arr, monkeypatch):
    """The "stream (AltMount)" box in Discover puts STREAM_TAG on the new movie/series; without it no tag is sent."""
    calls, state = fake_arr
    asked = []

    async def tag_id(self, label):
        asked.append((self.kind, label))
        return 7
    monkeypatch.setattr(arr.Arr, "tag_id", tag_id)
    monkeypatch.setattr(settings, "stream_tag", "altmount")
    logged_in.post("/entdecken/add/movie", data={"tmdb": "60", "profile": "4", "root": "/media/x", "stream": "1"})
    assert next(c for c in calls if c[1] == "POST" and c[2] == "movie")[3]["json"]["tags"] == [7]
    state["series"] = False
    r = logged_in.post("/entdecken/add/tv", data={"tmdb": "7", "season": ["1"], "profile": "4", "root": "/media/x", "stream": "1"})
    assert next(c for c in calls if c[1] == "POST" and c[2] == "series")[3]["json"]["tags"] == [7]
    assert asked == [("movie", "altmount"), ("series", "altmount")]
    assert "Tag „altmount“" in r.text and "„stream“" not in r.text   # the stage line names the configured tag
    calls.clear()
    logged_in.post("/entdecken/add/movie", data={"tmdb": "60", "profile": "4", "root": "/media/x"})
    assert not next(c for c in calls if c[1] == "POST" and c[2] == "movie")[3]["json"].get("tags")
    assert len(asked) == 2


def test_stream_box_hidden_without_tag(logged_in, fake_tmdb, fake_arr, monkeypatch):
    """STREAM_TAG= (empty): no box, and a posted stream=1 creates no nameless tag."""
    calls, state = fake_arr
    state["series"] = False
    monkeypatch.setattr(settings, "stream_tag", "")
    assert 'name="stream"' not in logged_in.get("/entdecken/d/tv-7").text
    logged_in.post("/entdecken/add/movie", data={"tmdb": "60", "profile": "4", "root": "/media/x", "stream": "1"})
    assert not any(c[2] == "tag" for c in calls)
    assert not next(c for c in calls if c[1] == "POST" and c[2] == "movie")[3]["json"].get("tags")
