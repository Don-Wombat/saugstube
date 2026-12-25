"""Phase 3: Release-Format, Album-Plan, Titelsuche im Release, Download-Ablauf mit gefaelschtem SABnzbd/Prowlarr, Seite Hinzufuegen."""
import shutil
from pathlib import Path

import mutagen
import pytest

from helpers import make_flac
from saugstube import albums, db, downloads, library, manage, services, sync, ytdlp
from saugstube.config import settings


@pytest.fixture
def media(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "media_dir", tmp_path / "media")
    monkeypatch.setattr(settings, "music_dir", tmp_path / "media" / "music")
    (tmp_path / "media" / "music" / "Playlists").mkdir(parents=True)

    async def nothing():
        return None
    monkeypatch.setattr(sync, "refresh_music_server", nothing)
    return tmp_path / "media"


def tagged_flac(path: Path, title, number, artist="Milky Chance", album="Sadnecessary", date="2014", seconds=200):
    make_flac(path, seconds)
    f = mutagen.File(path)
    f["title"], f["artist"], f["albumartist"], f["album"], f["date"], f["tracknumber"] = title, artist, artist, album, date, str(number)
    f.save()
    return path


def test_release_format():
    assert albums.release_format("Milky Chance - Sadnecessary (2014) [FLAC 16bit]") == ("FLAC", 4)
    assert albums.release_format("Artist - Album 2019 MP3 320kbps") == ("MP3 320", 3)
    assert albums.release_format("Artist-Album-WEB-2019-V0") == ("MP3 V0", 2)
    assert albums.release_format("Artist - Album") == (None, 0)


def test_plan_and_match(media):
    src = media / "downloads" / "complete" / "saugstube" / "Milky Chance - Sadnecessary"
    tagged_flac(src / "01.flac", "Stolen Dance", 1, seconds=313)
    tagged_flac(src / "02.flac", "Flashed Junk Mind", 2, seconds=220)
    (src / "x.nfo").write_text("x")
    rel = albums.plan_release(src)
    assert rel.album_dir == settings.albums_dir / "Milky Chance" / "Sadnecessary (2014)"
    assert [t.dest.name for t in rel.tracks] == ["01 - Stolen Dance.opus", "02 - Flashed Junk Mind.opus"]
    assert albums.match_track(rel.tracks, "Milky Chance Stolen Dance", 313).title == "Stolen Dance"
    assert albums.match_track(rel.tracks, "Stolen Dance (Official Video)", None, "Milky Chance").title == "Stolen Dance"
    assert albums.match_track(rel.tracks, "Etwas ganz anderes", 100) is None
    assert albums.safe('AC/DC: "Best?"') == "AC_DC_ _Best__"


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg fehlt (läuft im Image)")
def test_import_converts(media):
    src = media / "downloads" / "rel"
    tagged_flac(src / "01.flac", "Song", 1)
    rel = albums.import_release(src)
    assert rel.tracks[0].dest.exists()


async def test_download_flow(media, monkeypatch):
    pid = db.ex("INSERT INTO playlists(name,url,created) VALUES('DlPl','https://soundcloud.com/x/likes',?)", (db.now_iso(),))
    calls = {"add": [], "del": []}

    async def search(q, categories=services.MUSIC_CATEGORIES, limit=100):
        return [{"guid": "g1", "title": "Milky Chance - Sadnecessary (2014) [FLAC]", "size": 3e8, "indexer": "NZBgeek",
                 "publishDate": "2026-01-01", "downloadUrl": "http://prowlarr:9696/1/download?apikey=GEHEIM", "grabs": 5}]

    async def add_url(url, name):
        calls["add"].append(url)
        return "SABnzbd_nzo_1"
    state = {"queue": {"SABnzbd_nzo_1": {"nzo_id": "SABnzbd_nzo_1", "percentage": "40", "status": "Downloading", "timeleft": "0:01:00"}},
             "hist": {}}

    async def queue():
        return state["queue"]

    async def history(limit=200):
        return state["hist"]

    async def delete(nzo, history=True):
        calls["del"].append(nzo)
    monkeypatch.setattr(services, "prowlarr_search", search)
    monkeypatch.setattr(services, "sab_add_url", add_url)
    monkeypatch.setattr(services, "sab_queue", queue)
    monkeypatch.setattr(services, "sab_history", history)
    monkeypatch.setattr(services, "sab_delete", delete)
    monkeypatch.setattr(downloads.scheduler, "trigger", lambda n: True)

    res = downloads.remember(await services.prowlarr_search("x"))
    assert "downloadUrl" not in res[0] and res[0]["fmt"] == "FLAC"      # API-Key von Prowlarr nie im Browser
    did = await downloads.start(res[0]["token"], "add", pid, want_title="Milky Chance Stolen Dance")
    assert calls["add"] == ["http://prowlarr:9696/1/download?apikey=GEHEIM"]
    with pytest.raises(downloads.DownloadError):
        await downloads.start(res[0]["token"], "add", pid)            # dasselbe Release nicht doppelt
    await downloads.poll(None)
    d = db.one("SELECT * FROM downloads WHERE id=?", (did,))
    assert d["status"] == "downloading" and abs(d["progress"] - 0.4) < 1e-6

    # fertig: Release liegt im SABnzbd-Ordner; Import ohne ffmpeg (Plan + Kopie) simulieren
    src = media / "downloads" / "complete" / "saugstube" / "Milky Chance - Sadnecessary"
    tagged_flac(src / "01.flac", "Stolen Dance", 1, seconds=313)
    tagged_flac(src / "02.flac", "Flashed Junk Mind", 2)

    def fake_import(path):
        rel = albums.plan_release(path)
        rel.album_dir.mkdir(parents=True, exist_ok=True)
        for t in rel.tracks:
            shutil.copy2(t.src, t.dest)
        return rel
    monkeypatch.setattr(albums, "import_release", fake_import)
    state["queue"], state["hist"] = {}, {"SABnzbd_nzo_1": {"nzo_id": "SABnzbd_nzo_1", "status": "Completed", "storage": str(src)}}
    await downloads.poll(None)
    d = db.one("SELECT * FROM downloads WHERE id=?", (did,))
    assert d["status"] == "done", d["message"]
    assert "„Stolen Dance“ in DlPl" in d["message"] and not src.exists() and calls["del"] == ["SABnzbd_nzo_1"]
    t = db.one("SELECT * FROM tracks WHERE playlist_id=?", (pid,))
    assert t["lokal"] == 1 and t["source"] == "usenet" and t["file"] == "Albums/Milky Chance/Sadnecessary (2014)/01 - Stolen Dance.opus"
    assert "../Albums/Milky Chance/Sadnecessary (2014)/01 - Stolen Dance.opus" in (settings.playlists_dir / "DlPl.m3u").read_text()
    assert db.one("SELECT files FROM albums WHERE path LIKE 'Albums/Milky Chance/%'")["files"] == 2


async def test_storage_outside_media_rejected(media):
    with pytest.raises(downloads.DownloadError):
        downloads._safe_storage("/etc")
    with pytest.raises(downloads.DownloadError):
        downloads._safe_storage(str(media))


async def test_add_media(media, monkeypatch):
    pid = db.ex("INSERT INTO playlists(name,url,created) VALUES('AddPl','https://soundcloud.com/y/likes',?)", (db.now_iso(),))

    async def fake_download(url, dest, album):
        f = make_flac(Path(dest) / "K - T [vid1].flac")
        return ytdlp.Download(True, str(f), "vid1")
    monkeypatch.setattr(ytdlp, "download", fake_download)
    t = await manage.add_media("https://www.youtube.com/watch?v=vid1", pid)
    assert t["lokal"] == 1 and t["source"] == "youtube" and t["status"] == "ok"
    assert "AddPl/K - T [vid1].flac" in (settings.playlists_dir / "AddPl.m3u").read_text()
    with pytest.raises(manage.UserError, match="schon"):
        await manage.add_media("https://www.youtube.com/watch?v=vid1", pid)


def test_add_page(logged_in, monkeypatch):
    async def search(q, n=10, prefix="ytsearch"):
        return [{"id": "abc", "title": "Treffer " + prefix, "duration": 200, "channel": "Kanal"}]
    monkeypatch.setattr(ytdlp, "search", search)
    assert logged_in.get("/add").status_code == 200
    r = logged_in.post("/add/search", data={"q": "milky", "src": "soundcloud", "pl": ""}, headers={"HX-Request": "true"})
    assert "Treffer scsearch" in r.text
    r = logged_in.post("/add/search", data={"q": "x", "src": "youtube"}, headers={"HX-Request": "true"})
    assert "Suchbegriff" in r.text
    r = logged_in.post("/add/usenet", data={"token": "falsch", "pl": ""}, headers={"HX-Request": "true"})
    assert "abgelaufen" in r.text and "note warn" in r.text


def test_lifecycle_cleanup(media):
    """f780: nichts Abgebrochenes bleibt haengen."""
    now = db.now_iso()
    d_imp = db.ex("INSERT INTO downloads(nzo_id,kind,title,status,created,updated) VALUES('lc1','add','Imp','importing',?,?)", (now, now))
    d_can = db.ex("INSERT INTO downloads(nzo_id,kind,title,status,finished,created,updated) VALUES('lc2','add','Can','cancelled',?,?,?)", (now, now, now))
    assert downloads.recover() >= 1 and db.one("SELECT status FROM downloads WHERE id=?", (d_imp,))["status"] == "downloading"
    # abgebrochene stehen 15 min mit Zustand an ihrem Platz (ruhige Seite), danach nicht mehr in der Liste
    assert d_can in [d["id"] for d in downloads.active()]
    db.ex("UPDATE downloads SET finished='2000-01-01T00:00:00Z' WHERE id=?", (d_can,))
    assert d_can not in [d["id"] for d in downloads.active()]
    pid = db.ex("INSERT INTO playlists(name,url,created) VALUES('LcPl','https://soundcloud.com/lc/likes',?)", (now,))
    tid = db.ex("INSERT INTO tracks(playlist_id,source,source_id,status,added,updated) VALUES(?,'youtube','lc','ok',?,?)", (pid, now, now))
    d_done = db.ex("INSERT INTO downloads(nzo_id,kind,title,status,track_id,created,updated) VALUES('lc3','upgrade','Up','done',?,?,'2000-01-01T00:00:00Z')", (tid, now))
    uid = db.ex("INSERT INTO upgrades(track_id,download_id,release,status,created) VALUES(?,?,'Up','downloading',?)", (tid, d_done, now))
    downloads.release_failed_upgrades()
    u = db.one("SELECT * FROM upgrades WHERE id=?", (uid,))
    assert u["status"] == "failed" and "Prüfung" in u["message"]


def test_search_preview(logged_in, monkeypatch, tmp_path):
    """Hörprobe in der Suche: YouTube über die Route von Entdecken, SoundCloud über /add/hoerprobe (nur SoundCloud-Adressen)."""
    from saugstube import discover

    async def search(q, n=10, prefix="ytsearch"):
        if prefix == "scsearch":
            return [{"id": "123", "url": "https://api.soundcloud.com/tracks/soundcloud%3Atracks%3A123",
                     "webpage_url": "https://soundcloud.com/kuenstler/titel", "title": "SC", "duration": 50},
                    {"id": "124", "url": "https://evil.example/soundcloud.com/x", "title": "Fremd", "duration": 200}]
        return [{"id": "dQw4w9WgXcQ", "title": "YT", "duration": 212}, {"id": "kurz", "title": "Ohne", "duration": 1},
                {"id": "shortsvid01", "title": "Short", "duration": 35.0}]
    monkeypatch.setattr(ytdlp, "search", search)
    r = logged_in.post("/add/search", data={"q": "milky", "src": "youtube"}, headers={"HX-Request": "true"})
    assert 'src="/entdecken/hoerprobe/dQw4w9WgXcQ?d=212"' in r.text and r.text.count("<audio") == 2
    assert 'src="/entdecken/hoerprobe/shortsvid01?d=35"' in r.text
    assert 'id="aud-add-youtube-dQw4w9WgXcQ"' in r.text                    # stabile id je Titel, nicht je Position
    r = logged_in.post("/add/search", data={"q": "milky", "src": "soundcloud"}, headers={"HX-Request": "true"})
    assert 'src="/add/hoerprobe?u=https%3A%2F%2Fsoundcloud.com%2Fkuenstler%2Ftitel&amp;d=50"' in r.text
    assert r.text.count("<audio") == 1 and 'preload="none"' in r.text      # erst beim Abspielen laden
    assert 'href="https://soundcloud.com/kuenstler/titel"' in r.text                     # Link auf die Seite, nicht auf die API
    assert 'name="url" value="https://api.soundcloud.com/tracks/' in r.text             # Hinzufügen unverändert

    calls = []

    async def call(*args, timeout=None):
        calls.append(args)
        out = args[args.index("-o") + 1].replace("%(ext)s", "m4a")
        Path(out).write_bytes(b"audio")
        return 0, "", ""
    monkeypatch.setattr(ytdlp, "call", call)
    monkeypatch.setattr(discover, "_preview_dir", lambda: tmp_path)
    for bad in ("https://evil.example/x", "http://soundcloud.com/a/b", "https://soundcloud.com.evil.example/a/b",
                "https://soundcloud.com/", "file:///etc/passwd", "https://soundcloud.com/x/sets/big",
                "https://soundcloud.com/x/likes", "https://soundcloud.com/x/tracks", "https://soundcloud.com/a/b/c"):
        assert logged_in.get("/add/hoerprobe", params={"u": bad}).status_code == 404, bad
    assert not calls
    from saugstube import add
    assert add._soundcloud("https://soundcloud.com/kuenstler/titel/s-AbC12")                 # privater Titel mit Token
    u = "https://soundcloud.com/kuenstler/titel"
    r = logged_in.get("/add/hoerprobe", params={"u": u, "d": "50"})
    assert r.status_code == 200 and r.content == b"audio" and r.headers["content-type"] == "audio/mp4"
    assert calls[0][-1] == u and "*20-50" in calls[0]                       # kurzer Titel: ab 40 % statt ab 40 s
    assert logged_in.get("/add/hoerprobe", params={"u": u}).status_code == 200 and len(calls) == 1   # aus dem Zwischenspeicher
    assert discover.preview_start(None) == 40 and discover.preview_start(300) == 40 and discover.preview_start(10) == 4
    for bad in (float("nan"), float("inf"), -50, 0):                       # Query-Parameter: kein 500, kein negativer Beginn
        assert discover.preview_start(bad) == 40, bad
    assert logged_in.get("/add/hoerprobe", params={"u": u + "2", "d": "nan"}).status_code == 200 and "*40-70" in calls[-1]
    assert logged_in.get("/entdecken/hoerprobe/shortsvid01", params={"d": "35"}).status_code == 200
    assert calls[-1][-1].endswith("v=shortsvid01") and "*14-44" in calls[-1]   # YouTube-Short: ab 40 %, nicht hinter dem Ende
