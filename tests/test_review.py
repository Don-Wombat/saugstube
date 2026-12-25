"""Fehler aus dem Review vom 2026-11-11 (0.11.2): je Fund ein Test, damit er nicht zurueckkommt."""
import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import mutagen
import pytest

from helpers import make_flac
from test_phase4 import _track, env  # noqa: F401 - env ist ein Fixture
from saugstube import albums, arr, db, downloads, events, library, manage, scheduler, services, sync, upgrades
from saugstube.config import settings


def _ago(**kw) -> str:
    return db.iso(datetime.now(timezone.utc) - timedelta(**kw))


def test_fresh_decisions_survive_more_than_200_old_ones(env, logged_in):
    """Die 15-Minuten-Grenze steht in der Abfrage: frueher fuellten die aeltesten 200 Zeilen das LIMIT, frisch Entschiedenes
    verschwand sofort (Kacheln rueckten unter den Mauszeiger, verworfene Kandidaten ohne Grund weg)."""
    pid, tid = _track()
    old = _ago(days=2)
    for i in range(205):
        db.ex("INSERT INTO upgrades(track_id,release,status,created,decided) VALUES(?,?,'rejected',?,?)", (tid, f"Alt {i}", old, old))
        db.ex("INSERT INTO upgrades(track_id,release,status,created,decided) VALUES(?,?,'nomatch',?,?)", (tid, f"AltN {i}", old, old))
    now = db.now_iso()
    fresh = db.ex("INSERT INTO upgrades(track_id,release,status,created,decided) VALUES(?,'Frisch FLAC','rejected',?,?)", (tid, now, now))
    gone = db.ex("INSERT INTO upgrades(track_id,release,status,message,created,decided) VALUES(?,'Weg FLAC','nomatch','nicht im Release',?,?)",
                 (tid, now, now))
    r = logged_in.get("/upgrades")
    assert f'done" id="up-{fresh}" data-anchor' in r.text
    assert f'id="upl-{gone}" data-anchor class="done"' in r.text


async def test_import_crash_does_not_leave_download_importing(env, monkeypatch):
    did = db.ex("INSERT INTO downloads(nzo_id,kind,title,status,created,updated) VALUES('nzo_crash','add','Kaputt','downloading',?,?)",
                (db.now_iso(), db.now_iso()))

    async def boom(d, storage):
        raise RuntimeError("ffmpeg hängt")
    monkeypatch.setattr(downloads, "_finish_add", boom)
    monkeypatch.setattr(downloads, "_safe_storage", lambda p: p)
    await downloads._complete(dict(db.one("SELECT * FROM downloads WHERE id=?", (did,))), "/x")
    d = db.one("SELECT * FROM downloads WHERE id=?", (did,))
    assert d["status"] == "failed" and "RuntimeError" in d["message"] and d["finished"]


async def test_poll_releases_cancelled_candidate_without_active_download(env, monkeypatch):
    pid, tid = _track()
    db.ex("UPDATE downloads SET status='done' WHERE status IN ('queued','downloading','importing')")
    did = db.ex("INSERT INTO downloads(nzo_id,kind,title,status,message,track_id,created,updated) VALUES('nzo_c','upgrade','R','cancelled','abgebrochen',?,?,?)",
                (tid, db.now_iso(), db.now_iso()))
    uid = db.ex("INSERT INTO upgrades(track_id,download_id,release,status,created) VALUES(?,?,'R','downloading',?)", (tid, did, db.now_iso()))
    monkeypatch.setattr(downloads, "_on_upgrade_failed", None)
    assert await downloads.poll(scheduler.Ctx("downloads")) == "nichts zu tun"
    assert db.one("SELECT status FROM upgrades WHERE id=?", (uid,))["status"] == "failed"


async def test_manual_job_does_not_run_by_itself():
    ran = []

    async def work(ctx):
        ran.append(1)
        return "ok"
    job = scheduler.register(scheduler.Job("t-manual", "Nur von Hand", work, first_delay=0))
    job._wake = asyncio.Event()
    task = asyncio.create_task(scheduler._loop(job))
    await asyncio.sleep(0.1)
    assert not ran                                   # frueher: first_delay nach jedem Start
    assert scheduler.trigger("t-manual")
    for _ in range(50):
        await asyncio.sleep(0.02)
        if ran:
            break
    assert ran == [1]
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    scheduler.JOBS.pop("t-manual", None)


async def test_busy_release_is_due_again_next_day(env, monkeypatch):
    """Das beste Release laedt schon fuer einen anderen Titel: nicht 30 Tage warten, sondern am naechsten Tag erneut."""
    tmp, calls = env
    pid, tid = _track()
    monkeypatch.setattr(settings, "upgrade_batch", 500)
    db.ex("UPDATE tracks SET upgrade_checked=? WHERE status='ok'", (db.now_iso(),))
    db.ex("UPDATE tracks SET upgrade_checked=NULL WHERE id=?", (tid,))
    db.ex("INSERT INTO downloads(nzo_id,kind,title,status,created,updated) VALUES('nzo_busy','upgrade','Milky Chance - Sadnecessary (2014) [FLAC]','downloading',?,?)",
          (db.now_iso(), db.now_iso()))
    await upgrades.scan(scheduler.Ctx("upgrade-scan"))
    assert upgrades.BUSY_RELEASE in db.one("SELECT upgrade_note FROM tracks WHERE id=?", (tid,))["upgrade_note"]
    assert db.one("SELECT COUNT(*) AS n FROM upgrades WHERE track_id=?", (tid,))["n"] == 0
    assert "keine fälligen Titel" in await upgrades.scan(scheduler.Ctx("upgrade-scan"))      # am selben Tag nicht
    db.ex("DELETE FROM downloads WHERE nzo_id LIKE 'nzo_up_%'")   # Reste anderer Tests (gleiche gefaelschte SABnzbd-Kennung)
    db.ex("UPDATE downloads SET status='done' WHERE status IN ('queued','downloading','importing')")
    db.ex("UPDATE tracks SET upgrade_checked=? WHERE id=?", (_ago(hours=21), tid))
    await upgrades.scan(scheduler.Ctx("upgrade-scan"))
    assert db.one("SELECT status FROM upgrades WHERE track_id=?", (tid,))["status"] == "downloading"


async def test_arr_network_error_becomes_arr_error(monkeypatch):
    monkeypatch.setattr(settings, "radarr_api_key", "k")

    class Down:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def request(self, *a, **kw):
            raise httpx.ConnectError("refused")
    monkeypatch.setattr(arr.httpx, "AsyncClient", Down)
    with pytest.raises(arr.ArrError, match="Radarr nicht erreichbar"):
        await arr.radarr.call("GET", "system/status")


def test_upgrades_topic_follows_scan_and_download_progress(env):
    pid, tid = _track()
    did = db.ex("INSERT INTO downloads(nzo_id,kind,title,status,progress,track_id,created,updated) VALUES('nzo_p','upgrade','R','downloading',0.1,?,?,?)",
                (tid, db.now_iso(), db.now_iso()))
    db.ex("INSERT INTO upgrades(track_id,download_id,release,status,created) VALUES(?,?,'R','downloading',?)", (tid, did, db.now_iso()))
    db.ex("INSERT INTO jobs(name,status,progress,message) VALUES('upgrade-scan','running',0.1,'1/10') ON CONFLICT(name) DO UPDATE SET progress=0.1, message='1/10'")
    a = events._digest(events._upgrades())
    db.ex("UPDATE downloads SET progress=0.5 WHERE id=?", (did,))
    b = events._digest(events._upgrades())
    db.ex("UPDATE jobs SET progress=0.2, message='2/10' WHERE name='upgrade-scan'")
    c = events._digest(events._upgrades())
    assert a != b and b != c


# --- Dateien aus einem Album gehoeren nicht der Playlist -----------------------------------------------------------------

@pytest.fixture
def lib(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "music_dir", tmp_path / "music")
    (tmp_path / "music" / "Playlists").mkdir(parents=True)

    async def nothing():
        return None
    monkeypatch.setattr(sync, "refresh_music_server", nothing)
    return tmp_path / "music"


def _album_track(name: str, sid: str, source: str = "soundcloud", status: str = "ok") -> tuple[int, int, str]:
    pid = db.ex("INSERT INTO playlists(name,url,created) VALUES(?,?,?)", (name, f"https://soundcloud.com/{name}/likes", db.now_iso()))
    f = f"Albums/Band/Album {sid}/01 - Lied.flac"
    make_flac(settings.music_dir / f)
    tid = db.ex("""INSERT INTO tracks(playlist_id,source,source_id,url,title,artist,status,file,format,via,position,added,updated,seen)
                   VALUES(?,?,?,?,'Lied','Band',?,?,'flac','usenet',0,?,?,'x')""",
                (pid, source, sid, f"https://soundcloud.com/a/{sid}", status, f, db.now_iso(), db.now_iso()))
    return pid, tid, f


async def test_delete_track_keeps_album_file(lib):
    pid, tid, f = _album_track("RvA", "rv1")
    msg = await manage.delete_track(tid)
    assert (lib / f).exists() and "Papierkorb" not in msg
    assert db.one("SELECT status, file FROM tracks WHERE id=?", (tid,))["status"] == "deleted"
    assert not db.one("SELECT 1 FROM trash WHERE orig_path=?", (f,))


async def test_delete_playlist_keeps_album_file(lib):
    pid, tid, f = _album_track("RvB", "rv2")
    own = "Playlists/RvB/X - Y [rv2b].flac"
    make_flac(lib / own)
    db.ex("""INSERT INTO tracks(playlist_id,source,source_id,title,artist,status,file,format,added,updated)
             VALUES(?,'soundcloud','rv2b','Y','X','ok',?,'flac',?,?)""", (pid, own, db.now_iso(), db.now_iso()))
    await manage.delete_playlist(pid)
    assert (lib / f).exists() and not (lib / own).exists()


async def test_move_keeps_album_file_in_place(lib):
    pid, tid, f = _album_track("RvC", "rv3")
    target = db.ex("INSERT INTO playlists(name,url,created) VALUES('RvD','https://soundcloud.com/rvd/likes',?)", (db.now_iso(),))
    res = await manage.edit_track(tid, "Lied", "Band", target)
    assert (lib / f).exists() and not (lib / "Playlists" / "RvD" / "01 - Lied.flac").exists()
    t = db.one("SELECT * FROM tracks WHERE id=?", (res["id"],))
    assert t["playlist_id"] == target and t["file"] == f
    assert "../Albums/Band/Album rv3/01 - Lied.flac" in (lib / "Playlists" / "RvD.m3u").read_text()
    assert mutagen.File(lib / f).tags.get("album") is None        # Album-Tag der Albumdatei bleibt unberuehrt


async def test_move_into_playlist_with_removed_entry_of_same_title(lib):
    """Im Ziel steht derselbe Titel noch als 'removed': frueher scheiterte das INSERT an UNIQUE, die Datei war da schon verschoben."""
    a = db.ex("INSERT INTO playlists(name,url,created) VALUES('RvF','https://soundcloud.com/rvf/likes',?)", (db.now_iso(),))
    b = db.ex("INSERT INTO playlists(name,url,created) VALUES('RvG','https://soundcloud.com/rvg/likes',?)", (db.now_iso(),))
    f = "Playlists/RvF/X - Y [rv6].flac"
    make_flac(lib / f)
    tid = db.ex("""INSERT INTO tracks(playlist_id,source,source_id,url,title,artist,status,file,format,position,added,updated,seen)
                   VALUES(?,'soundcloud','rv6','https://soundcloud.com/a/rv6','Y','X','ok',?,'flac',0,?,?,'x')""", (a, f, db.now_iso(), db.now_iso()))
    db.ex("""INSERT INTO tracks(playlist_id,source,source_id,title,artist,status,added,updated)
             VALUES(?,'soundcloud','rv6','Y','X','removed',?,?)""", (b, db.now_iso(), db.now_iso()))
    res = await manage.edit_track(tid, "Y", "X", b)
    t = db.one("SELECT * FROM tracks WHERE id=?", (res["id"],))
    assert t["playlist_id"] == b and t["status"] == "ok" and (lib / t["file"]).exists() and t["file"].startswith("Playlists/RvG/")
    assert db.one("SELECT COUNT(*) AS n FROM tracks WHERE playlist_id=? AND source_id='rv6'", (b,))["n"] == 1


async def test_sync_cleanup_keeps_album_file(lib, monkeypatch):
    """Titel nicht mehr in der Quelle: der Eintrag loest sich, die Datei im Album bleibt (kein Papierkorb)."""
    from saugstube import ytdlp
    pid, tid, f = _album_track("RvE", "rv5")

    async def list_top(url):
        return [], []
    monkeypatch.setattr(ytdlp, "list_top", list_top)
    await sync.sync_playlist(dict(db.one("SELECT * FROM playlists WHERE id=?", (pid,))), scheduler.Ctx("sync"))
    t = db.one("SELECT status, file FROM tracks WHERE id=?", (tid,))
    assert t["status"] == "removed" and t["file"] is None and (lib / f).exists()


# --- Tags atomar schreiben ---------------------------------------------------------------------------------------------

def test_retag_and_fix_swapped_write_via_copy(tmp_path, monkeypatch):
    p = make_flac(tmp_path / "a.flac")
    f = mutagen.File(p)
    f.add_tags()
    f.tags["artist"], f.tags["title"], f.tags["date"] = ["Lied"], ["Kanal"], ["2020"]
    f.save()
    seen = []
    real = library.os.replace

    def spy(src, dst):
        seen.append((str(src), str(dst)))
        return real(src, dst)
    monkeypatch.setattr(library.os, "replace", spy)
    assert library.retag(p, "Meine Playlist") and library.fix_swapped(p, "Kanal")
    assert len(seen) == 2 and all(s.endswith(".a.flac.tmp") and d.endswith("a.flac") for s, d in seen)
    t = mutagen.File(p).tags
    assert t["album"] == ["Meine Playlist"] and "date" not in t and (t["artist"], t["title"]) == (["Kanal"], ["Lied"])
    assert not library.retag(p, "Meine Playlist") and [x.name for x in tmp_path.iterdir()] == ["a.flac"]


def test_album_cover_written_via_temp_file(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "music_dir", tmp_path / "music")
    from test_phase3 import tagged_flac
    src = tmp_path / "rel"
    tagged_flac(src / "01.flac", "Eins", 1)
    (src / "cover.jpg").write_bytes(b"\xff\xd8jpg")
    monkeypatch.setattr(albums, "convert_to_opus", lambda s, d: d.write_bytes(s.read_bytes()))
    rel = albums.import_release(src)
    assert (rel.album_dir / "cover.jpg").read_bytes() == b"\xff\xd8jpg"
    assert not list(rel.album_dir.glob(".*.tmp"))


async def test_arr_html_answer_is_arr_error(monkeypatch):
    """200 mit HTML (Login-Seite eines Proxys) wird ArrError statt ValueError/500."""
    from saugstube import arr
    monkeypatch.setattr(arr.settings, "radarr_api_key", "k")
    real = httpx.AsyncClient
    monkeypatch.setattr(arr.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(lambda req: httpx.Response(200, text="<html>Login</html>")), **kw))
    with pytest.raises(arr.ArrError, match="unerwartete Antwort"):
        await arr.radarr.call("GET", "system/status")


async def test_poll_does_not_revive_download_cancelled_meanwhile(env, monkeypatch):
    """Review 2026-12-24: poll schrieb mit der alten Momentaufnahme 'downloading' ueber einen inzwischen abgebrochenen Download;
    Abbruch in der Nachbearbeitung raeumt auch den Verlauf (mit Dateien) weg."""
    db.ex("UPDATE downloads SET status='done' WHERE status IN ('queued','downloading','importing')")
    a = db.ex("INSERT INTO downloads(nzo_id,kind,title,status,created,updated) VALUES('nzo_pa','add','A','downloading',?,?)", (db.now_iso(), db.now_iso()))
    b = db.ex("INSERT INTO downloads(nzo_id,kind,title,status,created,updated) VALUES('nzo_pb','add','B','downloading',?,?)", (db.now_iso(), db.now_iso()))
    deleted = []

    async def sab_delete(nzo, history=True, del_files=False):
        deleted.append((nzo, history, del_files))

    async def queue():
        return {"nzo_pb": {"percentage": "50", "status": "Downloading", "timeleft": "1:00"}}

    async def hist():
        return {"nzo_pa": {"status": "Completed", "storage": "/x"}}

    async def complete(d, storage):   # langer Import der ersten Zeile; dabei bricht der Nutzer die zweite ab
        await downloads.cancel(b)
        downloads._set(d["id"], status="done")
    monkeypatch.setattr(services, "sab_delete", sab_delete)
    monkeypatch.setattr(services, "sab_queue", queue)
    monkeypatch.setattr(services, "sab_history", hist)
    monkeypatch.setattr(downloads, "_complete", complete)
    await downloads.poll(scheduler.Ctx("downloads"))
    assert db.one("SELECT status FROM downloads WHERE id=?", (b,))["status"] == "cancelled"
    assert ("nzo_pb", True, True) in deleted


async def test_replace_failing_trash_changes_nothing(env, monkeypatch):
    """Review 2026-12-24: scheiterte der Papierkorb, zeigte der Titel schon auf die neue Datei, der Vorschlag stand ohne
    old_file wieder auf 'ready' (zweites Ersetzen merkte sich die neue Datei als alte)."""
    from saugstube import navidrome_marks
    pid, tid = _track()
    old = db.one("SELECT file FROM tracks WHERE id=?", (tid,))["file"]
    new = settings.albums_dir / "Milky Chance" / "X (2014)" / "01 - Stolen Dance.flac"
    make_flac(new, 313)
    uid = db.ex("INSERT INTO upgrades(track_id,release,fmt,level,status,file,created) VALUES(?,'X FLAC','FLAC',4,'replacing',?,?)",
                (tid, str(new), db.now_iso()))

    async def marks(path):
        return None
    monkeypatch.setattr(navidrome_marks, "read", marks)

    def boom(*a, **k):
        raise OSError("Papierkorb voll")
    monkeypatch.setattr(library, "to_trash", boom)
    await upgrades._replace_bg(uid)
    assert db.one("SELECT file FROM tracks WHERE id=?", (tid,))["file"] == old
    u = db.one("SELECT * FROM upgrades WHERE id=?", (uid,))
    assert u["status"] == "ready" and "Papierkorb voll" in u["message"] and not u["old_file"]


def test_identify_title_equals_artist():
    """Review 2026-12-24: "Black Sabbath – Black Sabbath" ergab keinen Suchtitel (Kuenstler aus dem Titel entfernt -> leer)."""
    from saugstube import upmatch
    assert [i.base for i in upmatch.identify("Black Sabbath", "Black Sabbath")] == ["Black Sabbath"]
    assert upmatch.identify("Bad Company", "Bad Company (2015 Remaster)")[0].base == "Bad Company"
    assert upmatch.base_title("Muse", "Muse - Uprising") == "Uprising"
