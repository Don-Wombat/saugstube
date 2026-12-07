"""0.18: Spotify/Deezer playlists, imported track lists, Lidarr, settings page."""
import asyncio
import json
from pathlib import Path

import httpx
import pytest

from helpers import make_flac
from saugstube import db, lidarr, listsrc, manage, prefs, scheduler, sync, ytdlp
from saugstube.config import settings


def run(coro):
    return asyncio.run(coro)


def _mock(monkeypatch, handler):
    real = httpx.AsyncClient

    class Client(real):
        def __init__(self, *a, **kw):
            kw["transport"] = httpx.MockTransport(handler)
            super().__init__(*a, **kw)
    monkeypatch.setattr(httpx, "AsyncClient", Client)


# --- Recognising links ------------------------------------------------------------------------------------
def test_kind_and_playlist_urls():
    assert listsrc.kind("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M?si=x") == "spotify"
    assert listsrc.kind("https://open.spotify.com/intl-de/album/4aawyAB9vmqN3uQ7FjRGTy") == "spotify"
    assert listsrc.kind("https://www.deezer.com/de/playlist/1111141961") == "deezer"
    assert listsrc.kind("https://link.deezer.com/s/30abc") == "deezer"
    assert listsrc.kind("https://soundcloud.com/a/likes") is None
    assert manage.check_playlist_url("spotify:playlist:37i9dQZF1DXcBWIGoYBM5M") == "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"
    with pytest.raises(manage.UserError):
        manage.check_playlist_url("https://example.org/list")


# --- Spotify embed page, Deezer API ---------------------------------------------------------------------------
def _embed(n: int) -> str:
    tracks = [{"uri": f"spotify:track:{i:022d}", "title": f"Song {i}", "subtitle": "Artist A, Artist B", "duration": 201500}
              for i in range(n)] + [{"uri": "spotify:episode:xyz", "title": "Podcast"}]
    data = {"props": {"pageProps": {"state": {"data": {"entity": {"name": "Mix", "trackList": tracks}}}}}}
    return f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script></html>'


def test_spotify_embed(monkeypatch):
    _mock(monkeypatch, lambda req: httpx.Response(200, text=_embed(100)))
    entries, note = run(listsrc.fetch("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"))
    assert len(entries) == 100 and "100" in note
    e = entries[0]
    assert (e.source, e.artist, e.title, e.duration) == ("spotify", "Artist A, Artist B", "Song 0", 202)
    assert e.url == "https://open.spotify.com/track/" + e.id
    with pytest.raises(listsrc.ListError):
        listsrc.parse_spotify_embed("<html>nothing</html>")


def test_deezer_pages(monkeypatch):
    seen, broken = [], []

    def handler(req):
        if broken:
            return httpx.Response(200, json={"error": {"message": "no data"}})
        idx = int(req.url.params.get("index") or 0)
        seen.append(idx)
        data = [{"id": 1000 + i, "title": f"T{i}", "artist": {"name": "D"}, "duration": 180, "link": f"https://www.deezer.com/track/{1000 + i}"}
                for i in range(idx, min(idx + 100, 150))]
        return httpx.Response(200, json={"data": data, "total": 150, **({"next": "x"} if idx + 100 < 150 else {})})
    _mock(monkeypatch, handler)
    entries, note = run(listsrc.fetch("https://www.deezer.com/en/playlist/42"))
    assert len(entries) == 150 and seen == [0, 100] and not note and entries[-1].id == "1149"
    broken.append(True)
    with pytest.raises(listsrc.ListError, match="no data"):
        run(listsrc.fetch("https://www.deezer.com/playlist/42"))


# --- Track lists ------------------------------------------------------------------------------------------------
def test_parse_lines():
    items, skipped = listsrc.parse_list("# my list\n1. Daft Punk - One More Time (5:20)\nRobyn – Dancing On My Own\n"
                                        "Robyn - Dancing on my own\nJust A Title\n\n")
    assert [(i["artist"], i["title"], i["duration"]) for i in items] == [
        ("Daft Punk", "One More Time", 320.0), ("Robyn", "Dancing On My Own", None), ("", "Just A Title", None)]
    assert skipped == 0 and items[0]["id"].startswith("l-")


def test_parse_csv_exports():
    exportify = ('Track URI,Track Name,Artist URI(s),Artist Name(s),Album Name,Duration (ms)\n'
                 'spotify:track:1,Get Lucky,x,"Daft Punk,Pharrell Williams",RAM,248413\n'
                 'spotify:track:2,,x,Nobody,,1000\n')
    items, skipped = listsrc.parse_list("﻿" + exportify)
    assert items == [{"artist": "Daft Punk, Pharrell Williams", "title": "Get Lucky", "duration": 248.0,
                      "id": listsrc.key("Daft Punk, Pharrell Williams", "Get Lucky")}] and skipped == 1
    tmm = "Track name;Artist name;Album\nHeroes;David Bowie;Heroes\n"
    items, _ = listsrc.parse_list(tmm)
    assert (items[0]["artist"], items[0]["title"]) == ("David Bowie", "Heroes")
    # commas in a plain line are not a CSV
    items, _ = listsrc.parse_list("Earth, Wind & Fire - September")
    assert (items[0]["artist"], items[0]["title"]) == ("Earth, Wind & Fire", "September")


def test_pick_without_length():
    res = [{"id": "long1", "duration": 3600, "title": "Daft Punk - One More Time 1 hour", "channel": "x"},
           {"id": "good1", "duration": 320, "title": "One More Time", "channel": "Daft Punk - Topic"}]
    assert ytdlp.pick_candidates("Daft Punk", "One More Time", None, res) == ["good1"]


# --- Sync with search sources ------------------------------------------------------------------------------------
@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "music_dir", tmp_path / "music")
    (tmp_path / "music" / "Playlists").mkdir(parents=True)
    st = {"entries": [], "found": {}, "downloads": []}

    async def fetch(url):
        return list(st["entries"]), ""

    async def find(artist, title, duration, exclude=()):
        return st["found"].get(title, []), f"{artist} {title}"

    async def download(url, dest, album):
        vid = url.rsplit("=", 1)[-1]
        st["downloads"].append(vid)
        f = make_flac(Path(dest) / f"x [{vid}].flac")
        return ytdlp.Download(True, str(f), vid)

    async def no_ytdlp(update=False):
        return "test"
    monkeypatch.setattr(listsrc, "fetch", fetch)
    monkeypatch.setattr(listsrc, "find", find)
    monkeypatch.setattr(ytdlp, "download", download)
    monkeypatch.setattr(sync.tools, "ensure_ytdlp", no_ytdlp)
    monkeypatch.setattr(sync.services.navidrome, "user", "")
    return st


def _sp(i, title):
    return ytdlp.Entry(f"sp{i}", f"https://open.spotify.com/track/sp{i}", title, "Band", 200.0, "spotify")


async def test_spotify_playlist_sync(env):
    pid = db.ex("INSERT INTO playlists(name,url,created) VALUES(?,?,?)", ("SpotMix", "https://open.spotify.com/playlist/abcdefghijk", db.now_iso()))
    env["entries"] = [_sp(1, "Eins"), _sp(2, "Zwei")]
    env["found"] = {"Eins": ["yt00000001"]}
    pl = db.one("SELECT * FROM playlists WHERE id=?", (pid,))
    st = await sync.sync_playlist(pl, scheduler.Ctx("sync"))
    assert st["new"] == 1 and st["failed"] == 1 and env["downloads"] == ["yt00000001"]
    one = db.one("SELECT * FROM tracks WHERE playlist_id=? AND source_id='sp1'", (pid,))
    assert (one["status"], one["via"], one["alt_id"], one["artist"], one["title"]) == ("ok", "suche", "yt00000001", "Band", "Eins")
    two = db.one("SELECT * FROM tracks WHERE playlist_id=? AND source_id='sp2'", (pid,))
    assert two["status"] == "missing" and "auf YouTube nicht gefunden" in two["reason"] and two["next_try"]
    # not due yet: the next sync does not search again; once due, it does
    env["found"] = {"Zwei": ["yt00000002"]}
    pl = db.one("SELECT * FROM playlists WHERE id=?", (pid,))
    await sync.sync_playlist(pl, scheduler.Ctx("sync"))
    assert db.one("SELECT status FROM tracks WHERE id=?", (two["id"],))["status"] == "missing"
    db.ex("UPDATE tracks SET next_try=? WHERE id=?", ("2000-01-01T00:00:00Z", two["id"]))
    st = await sync.sync_playlist(pl, scheduler.Ctx("sync"))
    assert st["ersatz"] == 1 and db.one("SELECT via FROM tracks WHERE id=?", (two["id"],))["via"] == "suche"
    # removed from Spotify -> trash
    env["entries"] = [_sp(2, "Zwei")]
    st = await sync.sync_playlist(db.one("SELECT * FROM playlists WHERE id=?", (pid,)), scheduler.Ctx("sync"))
    assert st["removed"] == 1 and db.one("SELECT status FROM tracks WHERE id=?", (one["id"],))["status"] == "removed"
    m3u = (settings.playlists_dir / "SpotMix.m3u").read_text()
    assert "yt00000002" in m3u and "yt00000001" not in m3u


async def test_import_list_into_new_playlist(env, monkeypatch):
    monkeypatch.setattr(scheduler, "trigger", lambda name: True)
    r = await manage.import_list("A - One\nB - Two\nA - One", 0, "Liste1")
    assert (r["added"], r["dup"], r["name"]) == (2, 0, "Liste1")
    pl = db.one("SELECT * FROM playlists WHERE id=?", (r["id"],))
    assert pl["url"] == ""
    r2 = await manage.import_list("B - Two\nC - Three", r["id"])
    assert (r2["added"], r2["dup"]) == (1, 1)
    env["found"] = {"One": ["yt00000011"], "Two": ["yt00000012"], "Three": ["yt00000013"]}
    st = await sync.sync_playlist(pl, scheduler.Ctx("sync"))
    assert st["new"] == 3 and not st["error"] and st["removed"] == 0
    rows = db.q("SELECT status, lokal, source FROM tracks WHERE playlist_id=?", (pl["id"],))
    assert all((x["status"], x["lokal"], x["source"]) == ("ok", 1, "liste") for x in rows)
    with pytest.raises(manage.UserError):
        await manage.import_list("\n\n", pl["id"])


def test_add_list_route_and_sources(logged_in, monkeypatch):
    monkeypatch.setattr(scheduler, "trigger", lambda name: True)
    monkeypatch.setattr(settings, "lidarr_api_key", "")
    page = logged_in.get("/add").text
    assert 'id="list-import"' in page and 'value="lidarr"' not in page
    r = logged_in.post("/add/list", data={"text": "", "pl": "0", "new_name": "CSV-Test"},
                       files={"file": ("x.csv", b"title,artist\nHeroes,David Bowie\n", "text/csv")}, headers={"HX-Request": "true"})
    assert r.status_code == 200 and "CSV-Test" in r.text and "1" in r.text
    assert db.one("SELECT COUNT(*) AS n FROM tracks t JOIN playlists p ON p.id=t.playlist_id WHERE p.name='CSV-Test'")["n"] == 1
    monkeypatch.setattr(settings, "lidarr_api_key", "k")
    assert 'value="lidarr"' in logged_in.get("/add").text


# --- Lidarr ------------------------------------------------------------------------------------------------------
MBID = "1dc4c347-a1db-32aa-b14f-bc9cc507b843"


def _lidarr_handler(log, existing=False, artist_known=False):
    def handler(req):
        path, p = req.url.path.removeprefix("/api/v1/"), req.url.params
        log.append((req.method, path, dict(p), json.loads(req.content) if req.content else None))
        if path == "album" and req.method == "GET" and p.get("foreignAlbumId"):
            return httpx.Response(200, json=[{"id": 7, "foreignAlbumId": MBID, "title": "Discovery", "monitored": False,
                                              "artist": {"artistName": "Daft Punk"}}] if existing else [])
        if path == "album" and req.method == "GET":
            return httpx.Response(200, json=[{"id": 7, "foreignAlbumId": MBID, "title": "Discovery", "statistics": {"trackCount": 14, "trackFileCount": 14}}]
                                  if p.get("artistId") is None else [{"id": 7, "title": "Discovery"}])
        if path == "album/lookup":
            return httpx.Response(200, json=[{"foreignAlbumId": MBID, "title": "Discovery", "releaseDate": "2001-03-12", "albumType": "Album",
                                              "artist": {"artistName": "Daft Punk", "foreignArtistId": "056e4f3e"},
                                              "images": [{"coverType": "cover", "remoteUrl": "https://imagecache.lidarr.audio/v1/x.jpg"}]}])
        if path == "artist" and p.get("mbId"):
            return httpx.Response(200, json=[{"id": 3, "foreignArtistId": "056e4f3e", "artistName": "Daft Punk"}] if artist_known else [])
        if path == "artist":
            return httpx.Response(200, json=[{"id": 3, "artistName": "Daft Punk"}])
        if path == "track":
            return httpx.Response(200, json=[{"title": "One More Time", "hasFile": True, "albumId": 7},
                                             {"title": "Aerodynamic", "hasFile": False, "albumId": 7}])
        if path in ("qualityprofile", "metadataprofile"):
            return httpx.Response(200, json=[{"id": 2, "name": "Lossless"}, {"id": 5, "name": "Any"}])
        if path == "rootfolder":
            return httpx.Response(200, json=[{"path": "/music/lidarr"}])
        if path == "album" and req.method == "POST":
            return httpx.Response(201, json={**json.loads(req.content), "id": 9})
        return httpx.Response(200, json={})
    return handler


def test_lidarr_add_new_artist(monkeypatch):
    log = []
    _mock(monkeypatch, _lidarr_handler(log))
    monkeypatch.setattr(settings, "lidarr_api_key", "k")
    monkeypatch.setattr(settings, "lidarr_quality_profile", 5)
    r = run(lidarr.add_album(MBID))
    assert r["state"] == "added" and r["title"] == "Discovery"
    body = next(b for m, path, _, b in log if m == "POST" and path == "album")
    assert body["monitored"] and body["addOptions"]["searchForNewAlbum"]
    a = body["artist"]
    assert (a["qualityProfileId"], a["metadataProfileId"], a["rootFolderPath"]) == (5, 2, "/music/lidarr")
    assert a["addOptions"]["monitor"] == "none" and "id" not in a


def test_lidarr_existing_album_is_searched(monkeypatch):
    log = []
    _mock(monkeypatch, _lidarr_handler(log, existing=True))
    monkeypatch.setattr(settings, "lidarr_api_key", "k")
    r = run(lidarr.add_album(MBID))
    assert r["state"] == "search"
    assert ("PUT", "album/monitor") in [(m, p) for m, p, _, _ in log]
    cmd = next(b for m, p, _, b in log if p == "command")
    assert cmd == {"name": "AlbumSearch", "albumIds": [7]}
    with pytest.raises(lidarr.LidarrError):
        run(lidarr.add_album("not-an-id"))


def test_lidarr_lookup_and_library(monkeypatch):
    log = []
    _mock(monkeypatch, _lidarr_handler(log))
    monkeypatch.setattr(settings, "lidarr_api_key", "k")
    res = run(lidarr.lookup("daft punk discovery"))
    assert res[0]["in_lidarr"] and res[0]["have"] == 14 and res[0]["cover"].startswith("https://imagecache.lidarr.audio/")
    lib = lidarr.Library()
    assert run(lib.album_of("Daft Punk feat. Romanthony", "One More Time (Radio Edit)")) == "Discovery"
    assert run(lib.album_of("Daft Punk", "Aerodynamic")) is None    # no file
    assert run(lib.album_of("Somebody", "One More Time")) is None
    assert [p for m, p, _, _ in log].count("track") == 1           # tracks of an artist are read once per scan
    monkeypatch.setattr(settings, "lidarr_skip_upgrades", False)
    assert run(lidarr.Library().album_of("Daft Punk", "One More Time")) is None


async def test_upgrade_scan_skips_lidarr(monkeypatch, tmp_path):
    from saugstube import upgrades
    monkeypatch.setattr(settings, "prowlarr_api_key", "p")
    monkeypatch.setattr(settings, "sabnzbd_api_key", "s")
    monkeypatch.setattr(upgrades, "local_sources", lambda: [])
    pid = db.ex("INSERT INTO playlists(name,url,created) VALUES(?,?,?)", ("LidarrSkip", "", db.now_iso()))
    tid = db.ex("""INSERT INTO tracks(playlist_id,source,source_id,title,artist,status,file,format,bitrate,via,added,updated)
                   VALUES(?,?,?,?,?,'ok','Playlists/LidarrSkip/x.opus','opus',128,'suche',?,?)""",
                (pid, "liste", "l-x", "One More Time", "Daft Punk", db.now_iso(), db.now_iso()))
    searched = []

    async def album_of(self, artist, title):
        return "Discovery" if title == "One More Time" else None

    async def search_track(t, fallback_ok=True):
        searched.append(t["id"])
        return {"note": "keine Treffer", "fallback": 0, "found": 0, "started": 0}
    monkeypatch.setattr(lidarr.Library, "album_of", album_of)
    monkeypatch.setattr(upgrades, "search_track", search_track)
    db.ex("UPDATE tracks SET upgrade_checked='2999-01-01T00:00:00Z' WHERE id<>?", (tid,))
    msg = await upgrades.scan(scheduler.Ctx("upgrade-scan"))
    assert tid not in searched and "Lidarr" in msg
    assert db.one("SELECT upgrade_note FROM tracks WHERE id=?", (tid,))["upgrade_note"] == "in Lidarr vorhanden („Discovery“)"


# --- Settings page --------------------------------------------------------------------------------------------------
@pytest.fixture
def clean_prefs():
    db.kv_set(prefs.KV, {})
    prefs.apply()
    yield
    db.kv_set(prefs.KV, {})
    prefs.apply()


class Form(dict):
    pass


async def test_prefs_save_and_reset(clean_prefs):
    env_batch = prefs.ENV["upgrade_batch"]
    changed, errors = await prefs.save("upgrades", Form(upgrade_batch="250", upgrade_fp_reject="0,7"))
    assert not errors and settings.upgrade_batch == 250 and settings.upgrade_fp_reject == 0.7
    assert "Titel je Tageslauf" in changed
    changed, errors = await prefs.save("upgrades", Form(upgrade_batch="-3", upgrade_fp_reject="2"))
    assert set(errors) == {"upgrade_batch", "upgrade_fp_reject"} and settings.upgrade_batch == 250   # nothing saved
    await prefs.save("upgrades", Form())
    assert settings.upgrade_batch == env_batch and prefs.stored() == {}


async def test_prefs_hours_choice_bool(clean_prefs):
    job = scheduler.JOBS["sync"]
    await prefs.save("playlists", Form(sync_interval="2"))
    assert settings.sync_interval == 7200 and job.every == 7200
    await prefs.save("general", Form(language="en", music_server_env="auto", update_check=""))
    assert settings.language == "en" and settings.music_server_env == "" and settings.update_check is False
    v = {f["p"].attr: f for f in (await prefs.view("general"))[0]["fields"]}
    assert v["music_server_env"]["value"] == "auto" and v["update_check"]["saved"]
    changed, errors = await prefs.save("general", Form(language="fr"))
    assert list(errors) == ["language"] and settings.language == "en"   # nothing saved
    await prefs.save("discover", Form(tmdb_region="gb", stream_tag="stream"))
    assert settings.tmdb_region == "GB"


def test_prefs_page(logged_in, clean_prefs, monkeypatch):
    monkeypatch.setattr(settings, "lidarr_api_key", "")
    r = logged_in.get("/einstellungen")
    assert r.status_code == 200 and 'id="prefs-upgrades"' in r.text and 'id="prefs-lidarr"' not in r.text
    r = logged_in.post("/einstellungen/upgrades", data={"upgrade_batch": "abc"}, headers={"HX-Request": "true"})
    assert r.status_code == 200 and "Bitte eine Zahl eingeben." in r.text and 'value="abc"' in r.text
    r = logged_in.post("/einstellungen/upgrades", data={"upgrade_batch": "40"}, headers={"HX-Request": "true"})
    assert "Gespeichert" in r.text and settings.upgrade_batch == 40
    assert logged_in.post("/einstellungen/nix", data={}).status_code == 400


def test_lidarr_settings_and_results_render(logged_in, clean_prefs, monkeypatch):
    monkeypatch.setattr(settings, "lidarr_api_key", "k")

    async def options():
        return {"quality": [(2, "Lossless"), (5, "Any")], "metadata": [(1, "Standard")], "roots": ["/music/lidarr"]}

    async def lookup(term):
        return [{"id": 0, "mbid": MBID, "title": "Discovery", "artist": "Daft Punk", "year": "2001", "type": "Album", "tracks": 14,
                 "have": 0, "monitored": False, "cover": None, "in_lidarr": False}]
    monkeypatch.setattr(lidarr, "options", options)
    monkeypatch.setattr(lidarr, "lookup", lookup)
    page = logged_in.get("/einstellungen").text
    assert 'id="prefs-lidarr"' in page and "Lossless" in page and "/music/lidarr" in page
    r = logged_in.post("/einstellungen/lidarr", data={"lidarr_quality_profile": "5", "lidarr_skip_upgrades": "1"}, headers={"HX-Request": "true"})
    assert "Gespeichert" in r.text and settings.lidarr_quality_profile == 5
    r = logged_in.post("/add/search", data={"src": "lidarr", "q": "daft punk"}, headers={"HX-Request": "true"})
    assert r.status_code == 200 and "Discovery" in r.text and MBID in r.text and "An Lidarr" in r.text


# --- Review fixes ---------------------------------------------------------------------------------------------------
def test_kind_by_host_only():
    assert listsrc.kind("http://192.168.1.1/admin?x=link.deezer.com/abc") is None
    assert listsrc.kind("https://evil.example/open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M") is None
    assert listsrc.kind("spotify:playlist:37i9dQZF1DXcBWIGoYBM5M") == "spotify"
    with pytest.raises(manage.UserError):
        manage.check_playlist_url("http://192.168.1.1/admin?x=link.deezer.com/abc")


def test_numbers_in_artist_names_stay():
    items, _ = listsrc.parse_list("50 Cent - In Da Club\n3 Doors Down - Kryptonite\n311 - Amber\n2) Robyn - Hang With Me")
    assert [(i["artist"], i["title"]) for i in items] == [("50 Cent", "In Da Club"), ("3 Doors Down", "Kryptonite"),
                                                         ("311", "Amber"), ("Robyn", "Hang With Me")]


def test_lidarr_html_answer_is_lidarr_error(monkeypatch):
    _mock(monkeypatch, lambda req: httpx.Response(200, text="<html>login</html>"))
    monkeypatch.setattr(settings, "lidarr_api_key", "k")
    with pytest.raises(lidarr.LidarrError, match="URL"):
        run(lidarr.options())
    assert run(lidarr.Library().album_of("Daft Punk", "One More Time")) is None


async def test_spotify_cap_does_not_remove(env):
    pid = db.ex("INSERT INTO playlists(name,url,created) VALUES(?,?,?)", ("SpotCap", "https://open.spotify.com/playlist/capcapcapcap", db.now_iso()))
    env["entries"] = [_sp(i, f"T{i}") for i in range(100)]
    await sync.sync_playlist(db.one("SELECT * FROM playlists WHERE id=?", (pid,)), scheduler.Ctx("sync"))
    env["entries"] = [_sp(1000, "Neu")] + [_sp(i, f"T{i}") for i in range(99)]   # new song on top, T99 out of view
    st = await sync.sync_playlist(db.one("SELECT * FROM playlists WHERE id=?", (pid,)), scheduler.Ctx("sync"))
    assert st["removed"] == 0 and db.one("SELECT status FROM tracks WHERE playlist_id=? AND source_id='sp99'", (pid,))["status"] != "removed"


async def test_trigger_survives_reschedule(monkeypatch):
    runs = []

    async def fn(ctx):
        runs.append(1)
        return "ok"
    job = scheduler.Job("test-resched", "Test", fn, every=3600)
    scheduler.register(job)
    job._wake = asyncio.Event()
    task = asyncio.create_task(scheduler._loop(job))
    await asyncio.sleep(0.05)
    scheduler.trigger("test-resched")
    scheduler.set_interval("test-resched", 7200)
    await asyncio.sleep(0.2)
    task.cancel()
    scheduler.JOBS.pop("test-resched", None)
    assert runs == [1]


def test_lidarr_cover_current_host_small():
    """Lidarr's search serves covers from images.lidarr.audio (live check 2026-12-07); the list asks for the 250 px file."""
    from saugstube import lidarr
    url = "https://images.lidarr.audio/cache/https://coverartarchive.org/release/ebace3d6/24722209953-1200.jpg"
    assert lidarr._cover({"images": [{"coverType": "cover", "remoteUrl": url}]}) == url.replace("-1200.jpg", "-250.jpg")
    assert lidarr._cover({"images": [{"coverType": "cover", "remoteUrl": "https://evil.example/x.jpg"}]}) is None
