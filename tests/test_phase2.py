"""Phase 2: Qualitaet, Songs-Ansichten, Playlists verwalten, eigener Link, Cookies, Rueckmeldung der Knoepfe."""
import time
from pathlib import Path

import pytest

from helpers import make_flac
from saugstube import catalog, cookies, db, manage, quality, sync, ytdlp
from saugstube.config import settings


@pytest.fixture
def lib(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "music_dir", tmp_path / "music")
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    (tmp_path / "music" / "Playlists").mkdir(parents=True)

    async def nothing():
        return None
    monkeypatch.setattr(sync, "refresh_music_server", nothing)
    return tmp_path / "music"


def _add_pl(name, files=()):
    pid = db.ex("INSERT INTO playlists(name,url,created) VALUES(?,?,?)", (name, "https://www.youtube.com/playlist?list=" + name, db.now_iso()))
    for i, (sid, fmt, br, via) in enumerate(files):
        f = f"Playlists/{name}/A - T{sid} [{sid}].flac"
        make_flac(settings.music_dir / f)
        db.ex("""INSERT INTO tracks(playlist_id,source,source_id,url,title,artist,status,file,format,bitrate,via,position,added,updated)
                 VALUES(?,?,?,?,?,?,'ok',?,?,?,?,?,?,?)""", (pid, "youtube", sid, f"https://youtu.be/{sid}", f"T{sid}", "A", f, fmt, br, via, i,
                                                            db.now_iso(), db.now_iso()))
    return pid


def test_quality_levels():
    assert quality.level("opus", 130) == 1 and quality.level("aac", 160) == 2 and quality.level("mp3", 192) == 2
    assert quality.level("mp3", 320) == 3 and quality.level("flac", 900) == 4 and quality.level("opus", 256) == 4
    assert quality.level(None, None) == 0
    assert quality.label("opus", 256) == "opus 256 (aus FLAC)" and quality.label("aac", 160) == "aac 160"


def test_catalog_views_and_filters(lib):
    pid = _add_pl("Kat", [("k1", "opus", 130, "original"), ("k2", "aac", 160, "ersatz"), ("k3", "mp3", 320, "link")])
    db.ex("""INSERT INTO tracks(playlist_id,source,source_id,url,title,status,reason,added,updated)
             VALUES(?,'youtube','k4','https://youtu.be/k4','Fehlt','missing','privat',?,?)""", (pid, db.now_iso(), db.now_iso()))
    rows, n = catalog.songs("vorhanden", playlist=pid)
    assert n == 3 and {r["level"] for r in rows} == {1, 2, 3}
    assert catalog.songs("vorhanden", playlist=pid, level=3)[1] == 1
    assert catalog.songs("ersetzt", playlist=pid)[1] == 2
    assert catalog.songs("fehlt", playlist=pid)[0][0]["source_id"] == "k4"
    assert catalog.songs("vorhanden", q="Tk2", playlist=pid)[1] == 1
    assert catalog.songs("vorhanden", source="link", playlist=pid)[1] == 1
    d = {x["level"]: x["n"] for x in catalog.distribution()}
    assert d[1] >= 1 and d[3] >= 1
    pls = {p["name"]: p for p in catalog.playlists()}
    assert pls["Kat"]["n_ok"] == 3 and pls["Kat"]["n_missing"] == 1 and pls["Kat"]["n_ersatz"] == 2


async def test_rename_and_delete(lib):
    pid = _add_pl("Alt", [("r1", "opus", 130, "original")])
    (lib / "Playlists" / "Alt.m3u").write_text("#EXTM3U\n")
    assert await manage.rename_playlist(pid, "Neu") == "Neu"
    assert (lib / "Playlists" / "Neu" / "A - Tr1 [r1].flac").exists() and not (lib / "Playlists" / "Alt").exists()
    assert not (lib / "Playlists" / "Alt.m3u").exists() and "Neu/A - Tr1 [r1].flac" in (lib / "Playlists" / "Neu.m3u").read_text()
    assert db.one("SELECT file FROM tracks WHERE playlist_id=?", (pid,))["file"] == "Playlists/Neu/A - Tr1 [r1].flac"
    assert "Alt.m3u" in db.kv_get("nd_cleanup")
    with pytest.raises(manage.UserError):
        await manage.rename_playlist(pid, "../x")
    name, n = await manage.delete_playlist(pid)
    assert (name, n) == ("Neu", 1) and not (lib / "Playlists" / "Neu").exists() and not (lib / "Playlists" / "Neu.m3u").exists()
    assert db.one("SELECT 1 FROM playlists WHERE id=?", (pid,)) is None
    assert any(p.name.endswith("[r1].flac") for p in (lib / "Playlists" / ".trash").rglob("*.flac"))


async def test_busy_while_sync(lib):
    pid = _add_pl("Busy")
    async with sync.LOCK:
        with pytest.raises(manage.UserError, match="Sync läuft"):
            await manage.delete_playlist(pid)


async def test_add_playlist_validation(lib, monkeypatch):
    monkeypatch.setattr(manage.scheduler, "trigger", lambda name: True)
    with pytest.raises(manage.UserError):
        await manage.add_playlist("X", "https://example.com/list")
    with pytest.raises(manage.UserError):
        await manage.add_playlist(".versteckt", "https://soundcloud.com/a/likes")
    pid = await manage.add_playlist("Neue Liste", "https://soundcloud.com/a/likes")
    assert db.one("SELECT name FROM playlists WHERE id=?", (pid,))["name"] == "Neue Liste"
    with pytest.raises(manage.UserError, match="gibt es schon"):
        await manage.add_playlist("neue liste", "https://soundcloud.com/b/likes")


async def test_load_link(lib, monkeypatch):
    pid = _add_pl("Link")
    tid = db.ex("""INSERT INTO tracks(playlist_id,source,source_id,url,title,status,reason,added,updated)
                   VALUES(?,'soundcloud','99','https://soundcloud.com/x/y','Song','missing','DRM',?,?)""", (pid, db.now_iso(), db.now_iso()))

    async def fake_download(url, dest, album):
        f = make_flac(Path(dest) / "B - Song [zz].flac")
        return ytdlp.Download(True, str(f), "zz")
    monkeypatch.setattr(ytdlp, "download", fake_download)
    with pytest.raises(manage.UserError):
        await manage.load_link(tid, "javascript:alert(1)")
    assert await manage.load_link(tid, "https://www.youtube.com/watch?v=zz") == "B - Song [zz].flac"
    t = db.one("SELECT * FROM tracks WHERE id=?", (tid,))
    assert t["status"] == "ok" and t["via"] == "link" and t["alt_id"] == "https://www.youtube.com/watch?v=zz"
    assert "Link/B - Song [zz].flac" in (lib / "Playlists" / "Link.m3u").read_text()


def test_cookies(lib):
    good = "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t%d\tLOGIN_INFO\tabc\n#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tx\n" % (time.time() + 40 * 86400)
    st = cookies.save(good.encode())
    assert st["count"] == 2 and st["days"] in (39, 40) and st["domains"] == ["youtube.com"]
    assert oct(settings.cookies_file.stat().st_mode)[-3:] == "600"
    with pytest.raises(cookies.CookieError):
        cookies.save(b"kein cookie\n")
    with pytest.raises(cookies.CookieError):
        cookies.save(b"\xff\xfe")
    cookies.remove()
    assert cookies.status() is None


# --- Oberflaeche ------------------------------------------------------------------------------------
def test_pages_render(logged_in):
    for url in ("/songs", "/songs?view=fehlt", "/songs?view=ersetzt&q=x&ql=4&src=link", "/playlists", "/"):
        r = logged_in.get(url)
        assert r.status_code == 200, url
    r = logged_in.get("/songs?view=fehlt", headers={"HX-Request": "true", "HX-Target": "song-list"})
    assert r.text.lstrip().startswith('<div id="song-list">')
    assert "/static/saugstube.js" in logged_in.get("/songs").text


def test_job_button_feedback(logged_in):
    r = logged_in.post("/jobs/papierkorb/run", headers={"HX-Request": "true"})
    assert 'class="just"' in r.text and 'class="note' in r.text   # Zeile hervorgehoben, Rueckmeldung am Knopf


def test_playlist_actions_feedback(logged_in, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "music_dir", tmp_path / "m")
    (tmp_path / "m" / "Playlists").mkdir(parents=True)
    monkeypatch.setattr(manage.scheduler, "trigger", lambda name: True)
    r = logged_in.post("/playlists", data={"name": "UI", "url": "https://soundcloud.com/x/likes"}, headers={"HX-Request": "true"})
    assert r.status_code == 200 and "Playlist angelegt" in r.text and 'class="just' in r.text and r.text.lstrip().startswith("<div id=\"pl-body\"")
    r = logged_in.post("/playlists", data={"name": "UI", "url": "https://soundcloud.com/x/likes"}, headers={"HX-Request": "true"})
    assert "gibt es schon" in r.text and "flash warn" in r.text
    r = logged_in.post("/cookies", files={"file": ("cookies.txt", b"murks", "text/plain")}, headers={"HX-Request": "true"})
    assert "Keine gültige cookies.txt" in r.text


def test_playlist_shrink_accept_route(logged_in, monkeypatch):
    """Notbremse: Hinweis mit Knopf in der Zeile, Uebernehmen setzt den Massstab und startet den Sync."""
    from saugstube import pages
    started = []
    monkeypatch.setattr(pages.scheduler, "trigger", lambda name: started.append(name) or True)
    pid = db.ex("INSERT INTO playlists(name,url,created,entries) VALUES('Schrumpf','https://soundcloud.com/s/likes',?,400)", (db.now_iso(),))
    db.kv_set(f"shrink:{pid}", {"n": 30, "before": 400, "at": db.now_iso()})
    r = logged_in.get("/playlists")
    assert "nur 30 statt 400 Einträge" in r.text and f"/playlists/{pid}/shrink-accept" in r.text
    r = logged_in.post(f"/playlists/{pid}/shrink-accept", headers={"HX-Request": "true"})
    assert "Kürzere Liste übernommen (30 statt 400" in r.text and 'class="just' in r.text and started == ["sync"]
    assert db.one("SELECT entries FROM playlists WHERE id=?", (pid,))["entries"] == 30 and db.kv_get(f"shrink:{pid}") is None
    r = logged_in.post(f"/playlists/{pid}/shrink-accept", headers={"HX-Request": "true"})
    assert "Keine zurückgehaltene Liste" in r.text and "flash warn" in r.text


def test_missing_row_actions(logged_in):
    pid = db.ex("INSERT INTO playlists(name,url,created) VALUES('Row','https://soundcloud.com/r/likes',?)", (db.now_iso(),))
    tid = db.ex("""INSERT INTO tracks(playlist_id,source,source_id,url,title,status,reason,added,updated)
                   VALUES(?,'youtube','h1','https://youtu.be/h1','Weg','missing','privat',?,?)""", (pid, db.now_iso(), db.now_iso()))
    r = logged_in.post(f"/tracks/{tid}/hide", headers={"HX-Request": "true"})
    assert "Ausgeblendet" in r.text and f'id="tr-{tid}" class="just"' in r.text
    assert db.one("SELECT hidden FROM tracks WHERE id=?", (tid,))["hidden"] == 1
    r = logged_in.post(f"/tracks/{tid}/link", data={"url": "ftp://x"}, headers={"HX-Request": "true"})
    assert "vollständigen Link" in r.text


def test_overview_refreshes_on_events(logged_in):
    """Seit dem UI-Rework: Uebersicht und Aufgaben-Karte holen sich bei Ereignissen neu (data-topic), nicht mehr per Takt."""
    r = logged_in.get("/uebersicht")
    assert 'hx-trigger="saug:refresh" data-topic="overview video"' in r.text
    assert 'id="jobs" hx-get="/_jobs" hx-trigger="saug:refresh"' in r.text and 'data-topic="jobs"' in r.text
    assert "HX-Trigger" not in logged_in.get("/_jobs", headers={"HX-Request": "true"}).headers


def test_htmx_partials_have_no_leading_whitespace(logged_in):
    """Morphing braucht genau einen Knoten: HTMX-Antworten beginnen direkt mit dem Element."""
    for url in ("/_jobs", "/_downloads", "/upgrades"):
        r = logged_in.get(url, headers={"HX-Request": "true"})
        assert r.text[:1] == "<", url
    r = logged_in.post("/jobs/papierkorb/run", headers={"HX-Request": "true"})
    assert r.text.startswith('<div class="card" id="jobs"')


def test_overview_does_not_leak_hx_select(logged_in):
    """#overview frischt sich mit hx-select auf; ohne hx-disinherit erbten alle Knoepfe darin hx-select="#overview" und
    ersetzten ihr Ziel (z. B. die Aufgaben-Karte) durch nichts."""
    r = logged_in.get("/uebersicht")
    assert '<div id="overview" hx-disinherit="*"' in r.text
