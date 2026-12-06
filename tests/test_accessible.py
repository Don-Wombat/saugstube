"""0.17: path mapping, setup page, update hint, music server choice, demo mode, English folder names."""
import asyncio

import httpx

from saugstube import demo, setup_page, updates
from saugstube.config import Settings, settings


def run(coro):
    return asyncio.run(coro)


def _mock(monkeypatch, handler):
    real = httpx.AsyncClient

    class Client(real):
        def __init__(self, *a, **kw):
            kw["transport"] = httpx.MockTransport(handler)
            super().__init__(*a, **kw)
    monkeypatch.setattr(httpx, "AsyncClient", Client)


# --- SABNZBD_PATH_MAP -----------------------------------------------------------------------------
def test_sab_path_map():
    s = Settings()
    s.sabnzbd_path_map = "/downloads:/media/downloads, C:\\Usenet:/media/usenet, /downloads/music:/media/music/in"
    assert s.sab_path("/downloads/saugstube/Rel") == "/media/downloads/saugstube/Rel"
    assert s.sab_path("/downloads/music/A") == "/media/music/in/A"          # longest prefix wins
    assert s.sab_path("/downloads2/x") == "/downloads2/x"                    # no partial folder names
    assert s.sab_path("C:\\Usenet\\saug\\Rel") == "/media/usenet/saug/Rel"
    s.sabnzbd_path_map = ""
    assert s.sab_path("/media/x") == "/media/x"


def test_suggest_map(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "media_dir", tmp_path)
    (tmp_path / "complete" / "saugstube").mkdir(parents=True)
    assert setup_page.suggest_map("/downloads/complete/saugstube") == f"/downloads:{tmp_path}"
    (tmp_path / "usenet").mkdir()
    assert setup_page.suggest_map("/data/usenet/music") == f"/data:{tmp_path}"   # category folder not created yet
    assert setup_page.suggest_map("/nowhere/at/all") is None


# --- Folder names ------------------------------------------------------------------------------------
def test_folder_names_new_and_legacy(tmp_path):
    s = Settings()
    s.music_dir = tmp_path
    assert s.albums_name == "Albums" and s.trash_dir.name == ".trash"
    (tmp_path / "Saugstube-Alben").mkdir()
    (tmp_path / "Playlists" / ".papierkorb").mkdir(parents=True)
    assert s.albums_name == "Saugstube-Alben" and s.trash_dir.name == ".papierkorb"
    s.albums_name_env = "Alben"
    assert s.albums_dir == tmp_path / "Alben"


# --- Music server ---------------------------------------------------------------------------------------
def test_music_server_choice():
    s = Settings()
    s.navidrome_user = s.navidrome_password = s.jellyfin_api_key = s.plex_token = ""
    s.music_server_env = ""
    assert s.music_server == ""
    s.plex_token = "p"
    assert s.music_server == "plex" and any(c["name"] == "Plex" for c in s.connections())
    s.jellyfin_api_key = "j"
    assert s.music_server == "jellyfin" and not any(c["name"] in ("Plex", "Navidrome") for c in s.connections())
    s.navidrome_user, s.navidrome_password = "u", "p"
    assert s.music_server == "navidrome"
    s.music_server_env = "none"
    assert s.music_server == ""


def test_plex_scan(monkeypatch):
    from saugstube import plex
    seen = []

    def handler(req):
        seen.append(req.url.path)
        if req.url.path == "/library/sections":
            return httpx.Response(200, json={"MediaContainer": {"Directory": [{"key": "3", "type": "artist"}, {"key": "1", "type": "movie"}]}})
        return httpx.Response(200)
    _mock(monkeypatch, handler)
    monkeypatch.setattr(settings, "plex_token", "tok")
    run(plex.scan_music())
    assert seen == ["/library/sections", "/library/sections/3/refresh"]


# --- Update hint -------------------------------------------------------------------------------------
def test_update_hint(monkeypatch):
    from saugstube import db
    assert updates.newer("0.18.0", "0.17.0") and not updates.newer("0.17.0", "0.17.0") and not updates.newer("v0.16.9", "0.17.0")
    _mock(monkeypatch, lambda req: httpx.Response(200, json={"tag_name": "v99.0.0", "html_url": "https://github.com/x/releases/v99.0.0"}))
    monkeypatch.setattr(settings, "update_check", True)
    assert "99.0.0" in run(updates.check(None))
    assert updates.available()["version"] == "99.0.0"
    monkeypatch.setattr(settings, "update_check", False)
    assert updates.available() is None
    db.kv_set(updates.KV, {})


# --- Setup page ----------------------------------------------------------------------------------------
def _probe(monkeypatch, key, **conf):
    for k, v in conf.items():
        monkeypatch.setattr(settings, k, v)
    items = run(setup_page.services())
    return next(i for i in items if i["key"] == key)


def test_setup_unknown_host_means_other_network(monkeypatch):
    async def no(host):
        return False
    monkeypatch.setattr(setup_page, "_resolve", no)
    i = _probe(monkeypatch, "prowlarr", prowlarr_api_key="k", prowlarr_url="http://prowlarr:9696")
    assert i["state"] == "error" and "Docker-Netz" in i["detail"] and i["env"] == ["PROWLARR_URL=http://HOST-IP:9696"]


def test_setup_wrong_key_and_missing_category(monkeypatch):
    async def yes(host):
        return True
    monkeypatch.setattr(setup_page, "_resolve", yes)

    def handler(req):
        if req.url.host == "radarr":
            return httpx.Response(401)
        mode = req.url.params.get("mode")
        return httpx.Response(200, json={"version": "4.4"} if mode == "version" else {"categories": ["*", "movies"]})
    _mock(monkeypatch, handler)
    i = _probe(monkeypatch, "radarr", radarr_api_key="bad", radarr_url="http://radarr:7878")
    assert i["state"] == "error" and "401" in i["detail"] and i["env"] == ["RADARR_API_KEY=…"]
    i = _probe(monkeypatch, "sabnzbd", sabnzbd_api_key="k", sabnzbd_url="http://sabnzbd:8080", sabnzbd_category="saugstube")
    assert i["state"] == "error" and "saugstube" in i["detail"]


def test_setup_sab_folder_needs_mapping(monkeypatch, tmp_path):
    async def yes(host):
        return True
    monkeypatch.setattr(setup_page, "_resolve", yes)
    (tmp_path / "complete" / "saugstube").mkdir(parents=True)
    monkeypatch.setattr(settings, "media_dir", tmp_path)
    monkeypatch.setattr(settings, "sabnzbd_path_map", "")

    def handler(req):
        mode = req.url.params.get("mode")
        body = {"version": {"version": "4.4"}, "get_cats": {"categories": ["saugstube"]},
                "get_config": {"config": {"misc": {"complete_dir": "/downloads/complete"}, "categories": [{"name": "saugstube", "dir": "saugstube"}]}}}
        return httpx.Response(200, json=body[mode])
    _mock(monkeypatch, handler)
    i = _probe(monkeypatch, "sabnzbd", sabnzbd_api_key="k", sabnzbd_url="http://sabnzbd:8080", sabnzbd_category="saugstube")
    assert i["state"] == "error" and i["env"] == [f"SABNZBD_PATH_MAP=/downloads:{tmp_path}"]
    monkeypatch.setattr(settings, "sabnzbd_path_map", f"/downloads:{tmp_path}")
    i = _probe(monkeypatch, "sabnzbd")
    assert i["state"] == "ok", i


def test_setup_page_renders(logged_in):
    r = logged_in.get("/_einrichtung")
    assert r.status_code == 200 and "setup-services" in r.text and "setup-folders" in r.text


# --- Demo mode ---------------------------------------------------------------------------------------------
def test_demo_guard_blocks_changes(logged_in, monkeypatch):
    monkeypatch.setattr(settings, "demo", True)
    r = logged_in.post("/jobs/sync/run", headers={"HX-Request": "true"})
    assert r.status_code == 409 and r.headers.get("X-Saug-Demo") == "1"
    r = logged_in.post("/lang", data={"lang": "en", "next": "/"}, follow_redirects=False)
    assert r.status_code == 303


def test_demo_fakes_and_pictures():
    png = demo.picture("x", 20, 30)
    assert png.startswith(b"\x89PNG") and len(png) > 100
    r = demo.handler(httpx.Request("GET", "https://api.themoviedb.org/3/trending/movie/week"))
    assert len(r.json()["results"]) == 20
    r = demo.handler(httpx.Request("GET", "http://radarr:7878/api/v3/movie"))
    assert r.json() and all("tmdbId" in m for m in r.json())
    r = demo.handler(httpx.Request("GET", "http://prowlarr:9696/api/v1/search?query=lumen%20drift"))
    assert all(x["protocol"] == "usenet" for x in r.json())
