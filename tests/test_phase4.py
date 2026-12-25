"""Phase 4: Upgrade-Scan, Pruefung fertiger Kandidaten, Ersetzen/Ablehnen, Fingerabdruck-Vergleich."""
import asyncio
import shutil
from pathlib import Path

import pytest

from helpers import make_flac
from test_phase3 import tagged_flac
from saugstube import albums, analysis, db, downloads, scheduler, services, sync, upgrades
from saugstube.config import settings


def test_compare_fingerprints():
    import random
    random.seed(1)
    a = [random.getrandbits(32) for _ in range(300)]
    assert analysis.compare(a, a) == 1.0
    assert analysis.compare(a, a[17:]) == 1.0                         # verschoben: beste Verschiebung gefunden
    b = [random.getrandbits(32) for _ in range(300)]
    assert analysis.compare(a, b) < 0.6                               # anderes Stueck ~0,5
    noisy = [x ^ (1 << random.randrange(32)) for x in a]               # 1 von 32 Bits anders (andere Kodierung)
    assert 0.95 < analysis.compare(a, noisy) < 0.98
    assert analysis.compare(a, None) is None and analysis.compare(a[:10], a[:10]) is None


def test_score_release():
    r = lambda t, g=0, s=3e8: {"title": t, "grabs": g, "size": s}  # noqa: E731
    assert upgrades.score_release(r("Milky Chance - Sadnecessary (2014) [FLAC]"), "Milky Chance", "Stolen Dance") == 40
    assert upgrades.score_release(r("Milky Chance - Stolen Dance (Single) FLAC"), "Milky Chance", "Stolen Dance") == 48
    assert upgrades.score_release(r("Milky Chance - Album MP3 128"), "Milky Chance", "Stolen Dance") is None
    assert upgrades.score_release(r("Other Band - Album [FLAC]"), "Milky Chance", "Stolen Dance") is None
    assert upgrades.score_release(r("Milky Chance - Album 320kbps"), "Milky Chance", "Stolen Dance") == 30


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "media_dir", tmp_path / "media")
    monkeypatch.setattr(settings, "music_dir", tmp_path / "media" / "music")
    monkeypatch.setattr(settings, "data_dir", tmp_path / "data")
    monkeypatch.setattr(settings, "prowlarr_api_key", "k")
    monkeypatch.setattr(settings, "sabnzbd_api_key", "k")
    (tmp_path / "media" / "music" / "Playlists" / "UpPl").mkdir(parents=True)

    async def nothing():
        return None
    monkeypatch.setattr(sync, "refresh_music_server", nothing)
    monkeypatch.setattr(downloads.scheduler, "trigger", lambda n: True)
    calls = {"del": []}

    async def search(q, categories=services.MUSIC_CATEGORIES, limit=100):
        calls["q"] = q
        return [{"guid": "1", "title": "Milky Chance - Sadnecessary (2014) [FLAC]", "size": 4e8, "indexer": "x",
                 "downloadUrl": "http://prowlarr/1", "grabs": 3},
                {"guid": "2", "title": "Milky Chance - Sadnecessary MP3 128", "size": 1e8, "indexer": "x", "downloadUrl": "http://prowlarr/2"}]

    async def add_url(url, name):
        return "nzo_up_" + url[-1]

    async def delete(nzo, history=True):
        calls["del"].append(nzo)
    monkeypatch.setattr(services, "prowlarr_search", search)
    monkeypatch.setattr(services, "sab_add_url", add_url)
    monkeypatch.setattr(services, "sab_delete", delete)
    return tmp_path, calls


def _track():
    pid = db.one("SELECT id FROM playlists WHERE name='UpPl'")
    pid = pid["id"] if pid else db.ex("INSERT INTO playlists(name,url,created) VALUES('UpPl','https://youtube.com/playlist?list=x',?)", (db.now_iso(),))
    f = "Playlists/UpPl/Milky Chance - Stolen Dance [sd1].opus"
    make_flac(settings.music_dir / f, 313)
    db.ex("DELETE FROM tracks WHERE source_id='sd1'")
    return pid, db.ex("""INSERT INTO tracks(playlist_id,source,source_id,url,title,artist,duration,status,file,format,bitrate,added,updated)
                         VALUES(?,'youtube','sd1','https://youtu.be/sd1','Stolen Dance (Official Video)','Milky Chance',313,'ok',?,'opus',130,?,?)""",
                      (pid, f, db.now_iso(), db.now_iso()))


async def test_scan_complete_replace(env, monkeypatch):
    tmp, calls = env
    pid, tid = _track()
    msg = await upgrades.scan(scheduler.Ctx("upgrade-scan"))
    assert "Kandidaten werden geladen" in msg and calls["q"] == "Milky Chance Stolen Dance"
    u = db.one("SELECT * FROM upgrades WHERE track_id=?", (tid,))
    assert u["status"] == "downloading" and u["fmt"] == "FLAC" and "FLAC" in u["release"]
    assert db.one("SELECT upgrade_checked FROM tracks WHERE id=?", (tid,))["upgrade_checked"]
    # erneuter Scan: Titel hat schon einen offenen Kandidaten
    await upgrades.scan(scheduler.Ctx("upgrade-scan"))
    assert db.one("SELECT COUNT(*) AS n FROM upgrades WHERE track_id=?", (tid,))["n"] == 1

    # Download fertig -> Pruefung (Fingerabdruck/Spektrum/Hoerprobe ohne ffmpeg gefaelscht)
    src = settings.media_dir / "downloads" / "complete" / "saugstube" / "Sadnecessary"
    tagged_flac(src / "01.flac", "Stolen Dance", 1, seconds=314)
    tagged_flac(src / "02.flac", "Anderes", 2)
    monkeypatch.setattr(analysis, "fingerprint", lambda p, seconds=180: [1, 2, 3] * 30)
    monkeypatch.setattr(analysis, "spectrum_cutoff", lambda p, length=None: {"cutoff_khz": 21.5, "drop_db": 3.0, "suspect": False})
    monkeypatch.setattr(analysis, "preview", lambda src, dest, length=None: (dest.parent.mkdir(parents=True, exist_ok=True), dest.write_bytes(b"m4a"))[-1] or True)
    d = dict(db.one("SELECT * FROM downloads WHERE id=?", (u["download_id"],)))
    msg = await upgrades.on_download_complete(d, src)
    u = db.one("SELECT * FROM upgrades WHERE id=?", (u["id"],))
    assert u["status"] == "ready" and u["fp_score"] == 1.0 and u["file"].endswith("01.flac") and u["preview_new"]
    assert upgrades.checks_ok(u) and upgrades.clean_ids() == [u["id"]]

    # Ersetzen: Album importieren (Kopie statt ffmpeg), Playlist-Eintrag zeigt auf Albumtitel, alte Datei im Papierkorb
    def fake_import(path):
        rel = albums.plan_release(path)
        rel.album_dir.mkdir(parents=True, exist_ok=True)
        for t in rel.tracks:
            shutil.copy2(t.src, t.dest)
        return rel
    monkeypatch.setattr(albums, "import_release", fake_import)
    await upgrades.replace(u["id"])
    t = db.one("SELECT * FROM tracks WHERE id=?", (tid,))
    assert t["file"] == "Albums/Milky Chance/Sadnecessary (2014)/01 - Stolen Dance.opus" and t["via"] == "usenet"
    assert not (settings.music_dir / "Playlists/UpPl/Milky Chance - Stolen Dance [sd1].opus").exists()
    m3u = (settings.playlists_dir / "UpPl.m3u").read_text()
    assert "../Albums/Milky Chance/Sadnecessary (2014)/01 - Stolen Dance.opus" in m3u
    # das ganze Album liegt fuer Navidrome unter Albums, in die Playlist kommt nur der verbesserte Titel
    assert (settings.albums_dir / "Milky Chance/Sadnecessary (2014)/02 - Anderes.opus").exists() and "Anderes" not in m3u
    assert db.one("SELECT files FROM albums WHERE path LIKE '%Sadnecessary (2014)'")["files"] == 2
    assert db.one("SELECT status FROM upgrades WHERE id=?", (u["id"],))["status"] == "replaced" and not src.exists()
    # schon Usenet: kein Kandidat mehr
    assert db.one(f"SELECT COUNT(*) AS n FROM ({upgrades.candidates_sql()}) WHERE id=?", (tid,))["n"] == 0


async def test_nomatch_and_reject(env, monkeypatch):
    tmp, calls = env
    pid, tid = _track()
    did = db.ex("""INSERT INTO downloads(nzo_id,kind,title,status,track_id,created,updated) VALUES('nzo_x','upgrade','R','importing',?,?,?)""",
                (tid, db.now_iso(), db.now_iso()))
    uid = db.ex("INSERT INTO upgrades(track_id,download_id,release,status,created) VALUES(?,?,'R','downloading',?)", (tid, did, db.now_iso()))
    src = settings.media_dir / "downloads" / "complete" / "saugstube" / "R"
    tagged_flac(src / "01.flac", "Ganz Anders", 1, seconds=100)
    msg = await upgrades.on_download_complete(dict(db.one("SELECT * FROM downloads WHERE id=?", (did,))), src)
    assert "nicht im Release" in msg and not src.exists()
    assert db.one("SELECT status FROM upgrades WHERE id=?", (uid,))["status"] == "nomatch"
    await upgrades.reject(uid, never=True)
    assert db.one("SELECT upgrade_never FROM tracks WHERE id=?", (tid,))["upgrade_never"] == 1
    upgrades.request_scan([tid])
    assert db.one("SELECT upgrade_never, upgrade_checked FROM tracks WHERE id=?", (tid,))["upgrade_never"] == 0


def test_upgrade_pages(logged_in):
    assert logged_in.get("/upgrades").status_code == 200
    r = logged_in.post("/upgrades/999/replace", headers={"HX-Request": "true"})
    assert "Kein offener Vorschlag" in r.text
    assert logged_in.get("/previews/..%2F..%2Fetc%2Fpasswd").status_code == 404
    r = logged_in.post("/songs/upgrade", data={}, headers={"HX-Request": "true"})
    assert "Keine Titel" in r.text
    assert 'name="ids"' in logged_in.get("/songs").text or "Noch keine Titel" in logged_in.get("/songs").text


def test_version_ok_real_cases():
    """Aus dem ersten echten Scan (2026-11-07): 4 von 5 Kandidaten waren eine andere Fassung."""
    bad = [("Why We Lose [Scheppertus Remix]", "Cartoon-Why We Lose-16BIT-44-KHZ-WEB-FLAC-2015-WALKMAN"),
           ("HAUSVERBOT (Plattenlieferant Edit)", "ono Cliq-HAUSVERBOT-24BIT-44.1KHZ-WEB-FLAC-2025-WALKMAN"),
           ("Was im Club passiert", "2 Engel and Charlie-Was Im Club Passiert (Teknoclash x Lost Identity Remix)-SINGLE-16BIT-WEB-FLAC-DE-2025-MARiBOR")]
    for want, rel in bad:
        assert not upgrades.version_ok(want, rel)[0], want
    good = [("We Do What We Want", "Alan Fitzpatrick-We Do What We Want-24BIT-44.1KHZ-WEB-FLAC-2016-WALKMAN"),
            ("Why We Lose [Scheppertus Remix]", "Cartoon-Why We Lose (Scheppertus Remix)-WEB-FLAC-2015"),
            ("Stolen Dance", "Milky Chance-Stolen Dance (Radio Edit)-WEB-FLAC"),
            ("Track (Original Mix)", "Artist-Track-WEB-FLAC")]
    for want, rel in good:
        assert upgrades.version_ok(want, rel)[0], want
    # score_release laesst andere Fassungen gar nicht erst zu (kein unnoetiger Download)
    r = {"title": "Cartoon-Why We Lose-16BIT-44-KHZ-WEB-FLAC-2015-WALKMAN", "size": 5e7}
    assert upgrades.score_release(r, "Cartoon", "Why We Lose [Scheppertus Remix]") is None


def test_scan_status_on_page(logged_in):
    r = logged_in.get("/upgrades")
    assert "noch nie gesucht" in r.text or "alle mindestens einmal gesucht" in r.text
    r = logged_in.post("/upgrades/scan/cancel", headers={"HX-Request": "true"})
    assert "lief nicht" in r.text


def test_scan_running_view(logged_in, monkeypatch):
    from saugstube import scheduler as sch
    fake = [{"name": "upgrade-scan", "title": "Upgrade-Scan", "running": True, "progress": 0.42, "message": "42/100 · A – B",
             "started": "2026-11-07T20:00:00Z", "status": "running", "hidden": False, "every": 86400}]
    monkeypatch.setattr(sch, "state", lambda: fake)
    r = logged_in.get("/upgrades")
    assert "42/100 · A – B" in r.text and "width: 42%" in r.text and "/upgrades/scan/cancel" in r.text
    assert 'data-topic="upgrades"' in r.text                       # Seite holt sich bei Ereignissen neu
    assert '<time class="ago"' in r.text                           # "seit ..." zaehlt der Browser weiter
    fake[0].update(running=False, status="ok", finished="2026-11-07T20:30:00Z", message="100 Titel gesucht", next_run="2026-11-08T20:30:00Z")
    r = logged_in.get("/upgrades")
    assert "Letzter Scan fertig" in r.text and "nächster Lauf" in r.text


async def test_full_scan_flag(env, monkeypatch):
    tmp, calls = env
    monkeypatch.setattr(upgrades.scheduler, "trigger", lambda n: True)
    monkeypatch.setattr(upgrades.scheduler, "is_running", lambda n: False)
    monkeypatch.setattr(settings, "upgrade_batch", 1)
    pid, tid = _track()
    db.ex("UPDATE tracks SET upgrade_checked=NULL WHERE status='ok'")
    assert upgrades.start_full_scan() and db.kv_get("upgrade_scan_full") is True
    seen = []

    async def search(q, categories=None, limit=100):
        seen.append(q)
        return []
    monkeypatch.setattr(services, "prowlarr_search", search)
    _sleep = asyncio.sleep
    monkeypatch.setattr(upgrades.asyncio, "sleep", lambda s: _sleep(0))
    due = lambda: db.one(f"SELECT COUNT(*) AS n FROM ({upgrades.candidates_sql()}) WHERE upgrade_checked IS NULL")["n"]  # noqa: E731
    n_due = due()
    await upgrades.scan(scheduler.Ctx("upgrade-scan"))
    assert due() == 0 and len(seen) >= n_due and db.kv_get("upgrade_scan_full") is False   # von Hand: alle faelligen
    db.ex("UPDATE tracks SET upgrade_checked=NULL WHERE status='ok'")
    await upgrades.scan(scheduler.Ctx("upgrade-scan"))
    assert due() == n_due - 1                                                 # Tageslauf: UPGRADE_BATCH (1)


def test_selected_actions(logged_in, monkeypatch):
    pid = db.ex("INSERT INTO playlists(name,url,created) VALUES('SelPl','https://youtube.com/playlist?list=s',?)", (db.now_iso(),))
    uids = []
    for i in range(3):
        tid = db.ex("""INSERT INTO tracks(playlist_id,source,source_id,title,artist,status,file,format,bitrate,added,updated)
                       VALUES(?,'youtube',?,'T','A','ok','x','opus',130,?,?)""", (pid, f"sel{i}", db.now_iso(), db.now_iso()))
        uids.append(db.ex("INSERT INTO upgrades(track_id,release,status,created) VALUES(?,'R','ready',?)", (tid, db.now_iso())))
    started = []
    monkeypatch.setattr(upgrades, "start_replace", lambda ids: started.extend(ids) or len(ids))
    r = logged_in.get("/upgrades")
    assert "Ausgewählte ersetzen" in r.text and f'id="upc-{uids[0]}"' in r.text
    r = logged_in.post("/upgrades/selected/replace", data={"ids": [str(uids[0]), str(uids[1])]}, headers={"HX-Request": "true"})
    assert started == uids[:2] and "2 Vorschläge werden ersetzt" in r.text
    r = logged_in.post("/upgrades/selected/replace", data={}, headers={"HX-Request": "true"})
    assert "Keine Vorschläge ausgewählt" in r.text
    r = logged_in.post("/upgrades/selected/reject", data={"ids": [str(uids[2])], "never": "1"}, headers={"HX-Request": "true"})
    assert "1 abgelehnt, nie mehr suchen" in r.text and db.one("SELECT status FROM upgrades WHERE id=?", (uids[2],))["status"] == "never"


def test_other_acts_and_artist_first():
    """Zweiter echter Scan (2026-11-07): Tribute, Nightcore, Streichquartett, Instrumental wurden als Kandidaten geladen."""
    bad = [("Ram Jam", "Black Betty", "Black Betty Bam A Lam-Black Betty (Ram Jam Tribute)-16BIT-44-KHZ-WEB-FLAC-2012-WALKMAN"),
           ("Portugal. The Man", "Feel It Still", "Sped Up Nightcore-Feel It Still (Portugal. The Man) (Sped Up Version)-16BIT-WEB-FLAC-2023"),
           ("Owl City", "Fireflies", "Vitamin String Quartet-Vitamin String Quartet Performs Owl City&39;s Fireflies-16BIT-WEB-FLAC-2010"),
           ("Nickelback", "Rockstar", "Piano Tribute Players-Rockstar (Nickelback Piano Tribute)-16BIT-44-KHZ-WEB-FLAC-2008-WALKMAN"),
           ("Mike Posner", "I Took A Pill In Ibiza (Seeb Remix)", "Mr. Party -I Took a Pill in Ibiza (Seeb Remix) [Originally Performed by Mike Posner] [Instr-16BIT-WEB-FLAC")]
    for artist, title, rel in bad:
        assert upgrades.score_release({"title": rel, "size": 3e8}, artist, title) is None, rel
    assert upgrades.score_release({"title": "Sweet-Ballroom Blitz - The Anthology-16BIT-WEB-FLAC-2008", "size": 3e8}, "Sweet", "Ballroom Blitz")


def test_failed_download_frees_upgrade(env):
    tmp, calls = env
    pid, tid = _track()
    db.ex("UPDATE tracks SET upgrade_checked=? WHERE id=?", (db.now_iso(), tid))
    did = db.ex("""INSERT INTO downloads(nzo_id,kind,title,size,status,message,track_id,created,updated)
                   VALUES('nzo_f','upgrade','Rel F',5e8,'failed','unvollständig im Usenet',?,?,?)""", (tid, db.now_iso(), db.now_iso()))
    uid = db.ex("INSERT INTO upgrades(track_id,download_id,release,status,created) VALUES(?,?,'Rel F','downloading',?)", (tid, did, db.now_iso()))
    before = upgrades.staging_bytes()
    assert downloads.release_failed_upgrades() >= 1
    u = db.one("SELECT * FROM upgrades WHERE id=?", (uid,))
    assert u["status"] == "failed" and "unvollständig" in u["message"] and upgrades.staging_bytes() == before - 5e8
    assert db.one("SELECT upgrade_checked FROM tracks WHERE id=?", (tid,))["upgrade_checked"] is None   # wieder faellig
    assert "unvollständig" in downloads._fail_text("Abgebrochen, kann nicht fertiggestellt werden - https://sabnzbd.org/not-complete")


async def test_scan_skips_failed_release(env, monkeypatch):
    tmp, calls = env
    pid, tid = _track()
    db.ex("UPDATE tracks SET upgrade_checked=NULL WHERE id=?", (tid,))
    db.ex("INSERT INTO upgrades(track_id,release,status,created) VALUES(?,'Milky Chance - Sadnecessary (2014) [FLAC]','failed',?)", (tid, db.now_iso()))
    monkeypatch.setattr(settings, "upgrade_batch", 500)
    await upgrades.scan(scheduler.Ctx("upgrade-scan"))
    rows = db.q("SELECT release FROM upgrades WHERE track_id=? AND status='downloading'", (tid,))
    assert not any("Sadnecessary (2014) [FLAC]" == r["release"] for r in rows)   # fehlgeschlagenes Release nicht noch einmal


def test_previews_survive_polling(logged_in):
    """Das Nachladen alle 4 s ersetzt #up-body: Hoerproben brauchen feste IDs und hx-preserve, sonst bricht die Wiedergabe ab."""
    pid = db.ex("INSERT INTO playlists(name,url,created) VALUES('AudPl','https://youtube.com/playlist?list=a',?)", (db.now_iso(),))
    tid = db.ex("""INSERT INTO tracks(playlist_id,source,source_id,title,artist,status,file,format,bitrate,added,updated)
                   VALUES(?,'youtube','aud1','T','A','ok','x','opus',130,?,?)""", (pid, db.now_iso(), db.now_iso()))
    uid = db.ex("""INSERT INTO upgrades(track_id,release,status,preview_old,preview_new,created)
                   VALUES(?,'R','ready','a.m4a','b.m4a',?)""", (tid, db.now_iso()))
    r = logged_in.get("/upgrades")
    # Morphing statt Austausch: Player behalten feste IDs, kein hx-preserve (das liess Chrome leere Player zeichnen)
    assert f'id="aud-{uid}-old"' in r.text and f'id="aud-{uid}-new"' in r.text and 'hx-preserve="true" aria-label="Hörprobe' not in r.text
    assert "idiomorph-0.8.0.min.js" in r.text and "hx-ext" not in r.text


def test_karaoke_variants():
    for rel in ("Karaoke Hits Band-Stolen Dance (Karaoke Version)-WEB-FLAC", "Milky Chance-Stolen Dance (Karaoké)-WEB-FLAC",
                "Milky Chance-Stolen Dance (Backing Track)-WEB-FLAC", "Milky Chance-Stolen Dance (Sing Along Version)-WEB-FLAC",
                "Milky Chance-Stolen Dance (In the Style of Milky Chance)-WEB-FLAC"):
        assert upgrades.score_release({"title": rel, "size": 3e8}, "Milky Chance", "Stolen Dance") is None, rel
    assert upgrades.score_release({"title": "Milky Chance-Lifestyle of the Rich-WEB-FLAC", "size": 3e8}, "Milky Chance", "Lifestyle of the Rich")


async def test_karaoke_inside_release_detected(env, monkeypatch):
    """Release-Name unauffaellig, aber Album/Datei verraten Karaoke: kein Vorschlag."""
    tmp, calls = env
    pid, tid = _track()
    did = db.ex("""INSERT INTO downloads(nzo_id,kind,title,status,track_id,created,updated) VALUES('nzo_k','upgrade','Hits 2014','importing',?,?,?)""",
                (tid, db.now_iso(), db.now_iso()))
    uid = db.ex("INSERT INTO upgrades(track_id,download_id,release,status,created) VALUES(?,?,'Hits 2014','downloading',?)", (tid, did, db.now_iso()))
    src = settings.media_dir / "downloads" / "complete" / "saugstube" / "Hits 2014"
    tagged_flac(src / "01.flac", "Stolen Dance", 1, artist="Milky Chance", album="Karaoke Hits 2014", seconds=313)
    msg = await upgrades.on_download_complete(dict(db.one("SELECT * FROM downloads WHERE id=?", (did,))), src)
    assert "Karaoke/Cover/Tribute" in msg and db.one("SELECT status FROM upgrades WHERE id=?", (uid,))["status"] == "nomatch"


async def test_drop_existing_karaoke_proposals(env):
    tmp, calls = env
    pid, tid = _track()
    staged = settings.media_dir / "downloads" / "complete" / "saugstube" / "Karaoke Rel"
    staged.mkdir(parents=True, exist_ok=True)
    did = db.ex("INSERT INTO downloads(nzo_id,kind,title,status,track_id,created,updated) VALUES('nzo_d','upgrade','Karaoke Rel','done',?,?,?)",
                (tid, db.now_iso(), db.now_iso()))
    uid = db.ex("""INSERT INTO upgrades(track_id,download_id,release,status,staged,created)
                   VALUES(?,?,'Karaoke Hits-Stolen Dance (Karaoke Version)-WEB-FLAC','ready',?,?)""", (tid, did, str(staged), db.now_iso()))
    assert await upgrades.drop_other_acts() >= 1
    u = db.one("SELECT * FROM upgrades WHERE id=?", (uid,))
    assert u["status"] == "rejected" and "Karaoke" in u["message"] and not staged.exists()
    assert db.one("SELECT upgrade_checked FROM tracks WHERE id=?", (tid,))["upgrade_checked"] is None


def test_decided_cards_stay_in_place(logged_in):
    """Ersetzte/abgelehnte Vorschlaege bleiben 15 min an ihrem Platz (ausgegraut), damit nichts unter den Mauszeiger nachrueckt."""
    pid = db.ex("INSERT INTO playlists(name,url,created) VALUES('StayPl','https://youtube.com/playlist?list=st',?)", (db.now_iso(),))
    ids = []
    for i, (st, decided) in enumerate((("ready", None), ("replaced", db.now_iso()), ("ready", None), ("rejected", "2000-01-01T00:00:00Z"))):
        tid = db.ex("""INSERT INTO tracks(playlist_id,source,source_id,title,artist,status,file,format,bitrate,added,updated)
                       VALUES(?,'youtube',?,'T','A','ok','x','opus',130,?,?)""", (pid, f"stay{i}", db.now_iso(), db.now_iso()))
        ids.append(db.ex("INSERT INTO upgrades(track_id,release,status,decided,created) VALUES(?,'R',?,?,?)", (tid, st, decided, db.now_iso())))
    r = logged_in.get("/upgrades")
    assert f'id="up-{ids[1]}"' in r.text and "done" in r.text.split(f'id="up-{ids[1]}"')[0][-80:]   # bleibt, ausgegraut
    assert r.text.index(f'id="up-{ids[0]}"') < r.text.index(f'id="up-{ids[1]}"') < r.text.index(f'id="up-{ids[2]}"')   # Reihenfolge stabil
    assert f'id="up-{ids[3]}"' not in r.text                                                           # alte Entscheidungen nicht mehr


async def test_previews_kept_until_card_gone(env):
    tmp, calls = env
    pid, tid = _track()
    settings.previews_dir.mkdir(parents=True, exist_ok=True)
    for name in ("pk-old.m4a", "pk-new.m4a", "pq-old.m4a"):
        (settings.previews_dir / name).write_bytes(b"x")
    recent = db.ex("INSERT INTO upgrades(track_id,release,status,preview_old,preview_new,decided,created) VALUES(?,'R','replaced','pk-old.m4a','pk-new.m4a',?,?)",
                   (tid, db.now_iso(), db.now_iso()))
    old = db.ex("INSERT INTO upgrades(track_id,release,status,preview_old,decided,created) VALUES(?,'R','rejected','pq-old.m4a','2000-01-01T00:00:00Z',?)",
                (tid, db.now_iso()))
    await upgrades.cleanup_previews()
    assert (settings.previews_dir / "pk-new.m4a").exists()          # Kachel noch sichtbar: Hoerprobe bleibt
    assert not (settings.previews_dir / "pq-old.m4a").exists()
    assert db.one("SELECT preview_old FROM upgrades WHERE id=?", (old,))["preview_old"] is None


def test_nacht_remixes_and_clear_done(logged_in):
    # bb49: "(Remixes)" ist keine Fassung des Originals
    assert not upgrades.version_ok("Stolen Dance", "Milky Chance-Stolen Dance (Remixes)-WEB-FLAC-2014")[0]
    assert upgrades.score_release({"title": "Milky Chance-Stolen Dance (Remixes)-WEB-FLAC-2014", "size": 2e8}, "Milky Chance", "Stolen Dance") is None
    assert upgrades.version_ok("Stolen Dance (Alle Farben Remix)", "Milky Chance-Stolen Dance (Alle Farben Remix)-WEB-FLAC")[0]
    # b98e: Erledigte wegräumen
    pid = db.ex("INSERT INTO playlists(name,url,created) VALUES('ClrPl','https://youtube.com/playlist?list=c',?)", (db.now_iso(),))
    tid = db.ex("""INSERT INTO tracks(playlist_id,source,source_id,title,artist,status,file,format,bitrate,added,updated)
                   VALUES(?,'youtube','clr1','T','A','ok','x','opus',130,?,?)""", (pid, db.now_iso(), db.now_iso()))
    uid = db.ex("INSERT INTO upgrades(track_id,release,status,decided,created) VALUES(?,'R','replaced',?,?)", (tid, db.now_iso(), db.now_iso()))
    r = logged_in.get("/upgrades")
    assert f'id="up-{uid}"' in r.text and "Erledigte wegräumen" in r.text
    import time
    time.sleep(1.1)
    r = logged_in.post("/upgrades/clear-done", headers={"HX-Request": "true"})
    assert f'id="up-{uid}"' not in r.text and "weggeräumt" in r.text


async def test_album_fallback(env, monkeypatch):
    """d830: Song einzeln nicht im Usenet -> Album laut MusicBrainz suchen und laden."""
    tmp, calls = env
    pid, tid = _track()
    db.ex("UPDATE tracks SET upgrade_checked=NULL WHERE id=?", (tid,))
    db.ex("DELETE FROM upgrades WHERE track_id=?", (tid,))
    queries = []

    async def search(q, categories=None, limit=100):
        queries.append(q)
        if "Sadnecessary" in q:
            return [{"guid": "a", "title": "Milky Chance-Sadnecessary-WEB-FLAC-2014-GRP", "size": 4e8, "indexer": "x",
                     "downloadUrl": "http://prowlarr/a", "grabs": 2},
                    {"guid": "b", "title": "Milky Chance-Other Album-WEB-FLAC", "size": 4e8, "indexer": "x", "downloadUrl": "http://prowlarr/b"}]
        return []

    async def albums_for(artist, title, limit=3, also_artist=""):
        return ["Sadnecessary"] if (artist, title) == ("Milky Chance", "Stolen Dance") else []
    monkeypatch.setattr(services, "prowlarr_search", search)
    monkeypatch.setattr(upgrades.musicbrainz, "albums_for", albums_for)
    _sleep = asyncio.sleep
    monkeypatch.setattr(upgrades.asyncio, "sleep", lambda s: _sleep(0))
    monkeypatch.setattr(settings, "upgrade_batch", 500)
    await upgrades.scan(scheduler.Ctx("upgrade-scan"))
    u = db.one("SELECT * FROM upgrades WHERE track_id=? AND status='downloading'", (tid,))
    assert u and u["release"] == "Milky Chance-Sadnecessary-WEB-FLAC-2014-GRP" and "über Album „Sadnecessary“" in u["message"]
    assert queries.index("Milky Chance Stolen Dance") < queries.index("Milky Chance Sadnecessary")   # Album erst nach Kuenstler + Titel



def test_review_base_title():
    assert upgrades._base_title("Milky Chance", "Milky Chance - Stolen Dance (Official Video)") == "Stolen Dance"
    assert upgrades._base_title("", "Track [Extended Mix] (feat. X)") == "Track"
    assert upgrades._base_title("Muse", "Muscle Museum") == "Muscle Museum"   # Kuenstler nur als ganzes Wort


async def test_review_album_fallback_capped(env, monkeypatch):
    tmp, calls = env
    pid, tid = _track()
    asked = []

    async def search(q, categories=None, limit=100):
        return []

    async def albums_for(artist, title, limit=3, also_artist=""):
        asked.append(title)
        return []
    monkeypatch.setattr(services, "prowlarr_search", search)
    monkeypatch.setattr(upgrades.musicbrainz, "albums_for", albums_for)
    _sleep = asyncio.sleep
    monkeypatch.setattr(upgrades.asyncio, "sleep", lambda s: _sleep(0))
    monkeypatch.setattr(settings, "upgrade_album_fallbacks", 1)
    monkeypatch.setattr(settings, "upgrade_batch", 500)
    db.ex("UPDATE tracks SET upgrade_checked=NULL WHERE status='ok'")
    await upgrades.scan(scheduler.Ctx("upgrade-scan"))
    assert len(asked) == 1                                            # hoechstens UPGRADE_ALBUM_FALLBACKS je Lauf


# --- Rework Upgrade-Scan (2026-11-08) ------------------------------------------------------------------
from saugstube import upmatch  # noqa: E402


def test_identify_artist_from_title():
    i = upmatch.identify("Techno Bunker", "Alan Fitzpatrick - We Do What We Want (Original Mix) [FREE DL]")
    assert (i[0].artist, i[0].base) == ("Alan Fitzpatrick", "We Do What We Want") and i[1].artist == "Techno Bunker"
    i = upmatch.identify("KraftklubVEVO", "Kraftklub - Wie ich (Official Video)")
    assert len(i) == 1 and (i[0].artist, i[0].base) == ("Kraftklub", "Wie ich")
    i = upmatch.identify("Milky Chance - Topic", "Stolen Dance")
    assert (i[0].artist, i[0].base) == ("Milky Chance", "Stolen Dance")
    i = upmatch.identify("Maddix", "Heute Nacht | Premiere")
    assert i[0].base == "Heute Nacht"


def test_queries_like_a_human():
    q = upmatch.queries(upmatch.identify("Bonobo & Totally Enormous Extinct Dinosaurs", "Heartbreak"))
    assert q == ["Bonobo & Totally Enormous Extinct Dinosaurs Heartbreak", "Bonobo Heartbreak"]   # "Heartbreak" allein zu kurz
    q = upmatch.queries(upmatch.identify("Label", "Alan Fitzpatrick - We Do What We Want"))
    assert q[0] == "Alan Fitzpatrick We Do What We Want" and "We Do What We Want" in q and len(q) <= 3


def test_unknown_format_and_category():
    ident = upmatch.Ident("Milky Chance", "Stolen Dance")
    v = upmatch.evaluate({"title": "Milky Chance-Sadnecessary-WEB-2014-GRP", "size": 3e8}, ident)
    assert v.score is not None and v.level == 0                         # Format unbekannt: laden, nach dem Download pruefen
    v = upmatch.evaluate({"title": "Milky Chance-Sadnecessary-WEB-2014-GRP", "size": 3e8, "categories": [{"id": 3040, "name": "Audio/Lossless"}]}, ident)
    assert v.fmt == "FLAC" and v.level == 4
    assert upmatch.evaluate({"title": "Milky Chance - Sadnecessary MP3 128", "size": 1e8}, ident).reason == "format"


def test_artist_matching_robust():
    assert upmatch.artist_match("Beyoncé", "Beyonce-Lemonade-WEB-FLAC-2016") == "front"
    assert upmatch.artist_match("K.I.Z", "K I Z-Hurra die Welt geht unter-WEB-FLAC") == "front"
    assert upmatch.artist_match("M83", "M83 - Hurry Up We're Dreaming (2011) [FLAC]") == "front"
    assert upmatch.artist_match("Simon & Garfunkel", "Simon and Garfunkel - Bookends FLAC") == "front"
    assert upmatch.artist_match("A", "Milky Chance - Sadnecessary FLAC") == ""     # kurze Namen nur als ganzes Wort
    assert upmatch.artist_match("Milky Chance", "VA-Summer Hits 2014-WEB-FLAC") == ""            # Compilation ohne Kuenstler im Namen
    assert upmatch.artist_match("Milky Chance", "VA-Summer Hits-Milky Chance-WEB-FLAC") == "va"
    ident = upmatch.Ident("Milky Chance", "Stolen Dance")
    assert upmatch.evaluate({"title": "VA-Summer Hits 2014-WEB-FLAC", "size": 3e8}, ident).reason == "kuenstler"   # Compilation nur mit Titel
    assert upmatch.evaluate({"title": "VA-Milky Chance Stolen Dance-Summer Hits-WEB-FLAC", "size": 3e8}, ident).score is not None


async def test_scan_notes_reason_and_tries_more_queries(env, monkeypatch):
    tmp, calls = env
    pid, tid = _track()
    db.ex("UPDATE tracks SET upgrade_checked=NULL, artist='Promo Channel', title='Milky Chance - Stolen Dance' WHERE id=?", (tid,))
    db.ex("DELETE FROM upgrades WHERE track_id=?", (tid,))
    asked = []

    async def search(q, categories=None, limit=100):
        asked.append(q)
        if q == "Milky Chance Stolen Dance":
            return [{"guid": "k", "title": "Milky Chance - Stolen Dance (Karaoke Version) FLAC", "size": 3e7, "indexer": "x", "downloadUrl": "http://p/k"},
                    {"guid": "o", "title": "Other Band - Stolen Dance FLAC", "size": 3e7, "indexer": "x", "downloadUrl": "http://p/o"}]
        return []

    async def albums_for(artist, title, limit=3, also_artist=""):
        return []
    monkeypatch.setattr(services, "prowlarr_search", search)
    monkeypatch.setattr(upgrades.musicbrainz, "albums_for", albums_for)
    _sleep = asyncio.sleep
    monkeypatch.setattr(upgrades.asyncio, "sleep", lambda s: _sleep(0))
    t = db.one("SELECT * FROM tracks WHERE id=?", (tid,))
    r = await upgrades.search_track(t)
    assert asked[0] == "Milky Chance Stolen Dance" and len(asked) >= 2 and not r["found"]   # Kuenstler aus dem Titel, dann weitere Anfragen
    assert "2 Treffer, keiner passt" in r["note"] and "Karaoke" in r["note"] and "anderer Künstler" in r["note"]


async def test_rescan_all_and_misses(env, monkeypatch):
    tmp, calls = env
    monkeypatch.setattr(upgrades.scheduler, "trigger", lambda n: True)
    monkeypatch.setattr(upgrades.scheduler, "is_running", lambda n: False)
    pid, tid = _track()
    db.ex("UPDATE tracks SET upgrade_checked=?, upgrade_note='keine Treffer im Usenet' WHERE id=?", (db.now_iso(), tid))
    assert any(m["id"] == tid and m["query"] == "Milky Chance Stolen Dance" for m in upgrades.misses())
    assert upgrades.rescan_all() >= 1 and db.kv_get("upgrade_scan_full") is True
    assert db.one("SELECT upgrade_checked FROM tracks WHERE id=?", (tid,))["upgrade_checked"] is None


async def test_not_better_after_download(env, monkeypatch):
    """Format stand nicht im Namen: die geladene Datei ist nicht besser -> kein Vorschlag."""
    tmp, calls = env
    pid, tid = _track()
    db.ex("UPDATE tracks SET format='mp3', bitrate=320 WHERE id=?", (tid,))
    t = dict(db.one("SELECT * FROM tracks WHERE id=?", (tid,)))
    rel = tmp / "rel"
    make_flac(rel / "01 - Stolen Dance.flac", 313)

    class Hit:
        src, title, artist, album, albumartist, length = rel / "01 - Stolen Dance.flac", "Stolen Dance", "Milky Chance", "Sadnecessary", "Milky Chance", 313
    monkeypatch.setattr(upgrades.albums, "plan_release", lambda p: type("R", (), {"tracks": [Hit]})())
    monkeypatch.setattr(upgrades.albums, "match_track", lambda *a, **k: Hit)
    monkeypatch.setattr(upgrades.library, "info", lambda p: ("mp3", 256))
    res = upgrades._analyse({"id": 1}, t, rel)
    assert res["status"] == "nomatch" and "nicht besser" in res["message"]


def test_add_page_upgrade_mode(logged_in):
    tid = db.one("SELECT id FROM tracks WHERE status='ok' LIMIT 1")["id"]
    r = logged_in.get(f"/add?src=usenet&up={tid}")
    assert r.status_code == 200 and "Upgrade für" in r.text and f'name="up" value="{tid}"' in r.text and 'hx-trigger="submit, load"' in r.text
    r = logged_in.get("/upgrades")
    assert "Alle neu scannen" in r.text and "/upgrades/rescan" in r.text


def test_va_needs_artist():
    """Scan 2026-11-08: "VA-Cups (...)" war die Fassung eines anderen Interpreten; Compilation nur mit Kuenstler im Namen."""
    ident = upmatch.Ident("Anna Kendrick", "Cups (You're Gonna Miss Me When I'm Gone)")
    v = upmatch.evaluate({"title": "VA-Cups (You&39;re Gonna Miss Me When I&39;m Gone)-16BIT-44-KHZ-WEB-FLAC-2013-WALKMAN", "size": 5e7}, ident)
    assert v.score is None and v.reason == "kuenstler"
    v = upmatch.evaluate({"title": "VA-Anna Kendrick-Cups-Pitch Perfect OST-WEB-FLAC-2013", "size": 5e7}, ident)
    assert v.score is not None


async def test_rejected_candidate_stays_visible(env, monkeypatch, logged_in):
    tmp, calls = env
    pid, tid = _track()
    did = db.ex("INSERT INTO downloads(nzo_id,kind,title,status,track_id,created,updated) VALUES('nzo_vis','upgrade','Rel X FLAC','done',?,?,?)", (tid, db.now_iso(), db.now_iso()))
    uid = db.ex("INSERT INTO upgrades(track_id,download_id,release,status,created) VALUES(?,?,'Rel X FLAC','downloading',?)", (tid, did, db.now_iso()))
    monkeypatch.setattr(upgrades, "_analyse", lambda *a: {"status": "nomatch", "message": "nicht besser als jetzt (mp3 192 statt opus 130)"})
    monkeypatch.setattr(upgrades, "schedule_retry", lambda ids: None)
    d = dict(db.one("SELECT * FROM downloads WHERE id=?", (did,)))
    (tmp / "st").mkdir(exist_ok=True)
    await upgrades.on_download_complete(d, tmp / "st")
    assert db.one("SELECT upgrade_note FROM tracks WHERE id=?", (tid,))["upgrade_note"].startswith("Verworfen: Rel X FLAC")
    r = logged_in.get("/upgrades")
    assert f'id="upl-{uid}" data-anchor class="done"' in r.text and "verworfen: nicht besser" in r.text
    assert any(m["id"] == tid for m in upgrades.misses())      # erscheint unter "Ohne Treffer"


def test_video_releases_rejected():
    ident = upmatch.Ident("Dominic Fike", "3 Nights")
    assert upmatch.evaluate({"title": "Dominic Fike-3 Nights-DVDRip-x264-2019-SRPx", "size": 3e8}, ident).reason == "video"
    assert upmatch.evaluate({"title": "DTS Video Clip Boney M - Ma Baker (1977) met DTS", "size": 3e8},
                            upmatch.Ident("Boney M", "Ma Baker")).reason == "video"
    assert upmatch.evaluate({"title": "Dominic Fike-3 Nights-WEB-FLAC-2019", "size": 3e8}, ident).score is not None


async def test_incomplete_release_retried_at_other_indexer(env, monkeypatch):
    """Teile fehlten im Usenet: dasselbe Release bei einem anderen Indexer ist eine andere NZB und darf versucht werden."""
    tmp, calls = env
    pid, tid = _track()
    db.ex("DELETE FROM upgrades WHERE track_id=?", (tid,))
    did = db.ex("INSERT INTO downloads(nzo_id,kind,title,status,track_id,indexer,created,updated) VALUES('nzo_inc','upgrade','Milky Chance - Sadnecessary (2014) [FLAC]','failed',?,'x',?,?)",
                (tid, db.now_iso(), db.now_iso()))
    db.ex("INSERT INTO upgrades(track_id,download_id,release,status,message,created) VALUES(?,?,'Milky Chance - Sadnecessary (2014) [FLAC]','failed','Abgebrochen, kann nicht fertiggestellt werden - https://sabnzbd.org/not-complete',?)",
          (tid, did, db.now_iso()))
    tried = upgrades._tried(tid)
    r = {"title": "Milky Chance - Sadnecessary (2014) [FLAC]"}
    assert upgrades._was_tried({**r, "indexer": "x"}, tried) and not upgrades._was_tried({**r, "indexer": "y"}, tried)
    db.ex("UPDATE upgrades SET status='nomatch', message='nicht im Release' WHERE download_id=?", (did,))
    assert upgrades._was_tried({**r, "indexer": "y"}, upgrades._tried(tid))   # inhaltlich unpassend: bei keinem Indexer mehr


# --- Album-Suche und Fassungspruefung (2026-11-10) -------------------------------------------------------
MB_HIT = {"recordings": [{"score": 100, "releases": [
    {"status": "Official", "date": "2023-08-18", "title": "Women in Technology", "release-group": {"primary-type": "Album"}},
    {"status": "Official", "date": "2024", "title": "Hits Live", "release-group": {"primary-type": "Album", "secondary-types": ["Live"]}}]}]}


def _fake_musicbrainz(monkeypatch, replies):
    """HTTP-Client von musicbrainz.py durch eine Liste fertiger Antworten (Status, JSON) ersetzen; liefert die Anfragen."""
    import httpx
    from saugstube import musicbrainz
    asked = []

    class Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params=None):
            asked.append(params["query"])
            code, data = replies.pop(0)
            return httpx.Response(code, json=data, request=httpx.Request("GET", url))
    monkeypatch.setattr(musicbrainz.httpx, "AsyncClient", Client)
    _sleep = asyncio.sleep
    monkeypatch.setattr(musicbrainz.asyncio, "sleep", lambda s: _sleep(0))
    db.ex("DELETE FROM mb_albums")
    return musicbrainz, musicbrainz.albums_for.real, asked


async def test_musicbrainz_busy_is_retried_and_cached(monkeypatch):
    mb, albums_for, asked = _fake_musicbrainz(monkeypatch, [(503, {}), (503, {}), (200, MB_HIT)])
    assert await albums_for("White Lies", "Tokyo") == ["Women in Technology"]      # Live-Album zaehlt nicht
    assert len(asked) == 3                                                         # zweimal "busy", dann die Antwort
    assert await albums_for("white lies", "TOKYO") == ["Women in Technology"] and len(asked) == 3   # aus dem Cache


async def test_musicbrainz_down_is_not_no_album(monkeypatch):
    mb, albums_for, asked = _fake_musicbrainz(monkeypatch, [(503, {})] * 4 + [(200, MB_HIT)])
    with pytest.raises(mb.Unavailable):
        await albums_for("White Lies", "Tokyo")
    assert len(asked) == 4 and not db.q("SELECT 1 FROM mb_albums")                 # nichts gemerkt: Antwort unbekannt
    assert await albums_for("White Lies", "Tokyo") == ["Women in Technology"]


async def test_musicbrainz_second_spelling_and_empty_cache(monkeypatch):
    mb, albums_for, asked = _fake_musicbrainz(monkeypatch, [(200, {"recordings": []}), (200, MB_HIT), (200, {"recordings": []})])
    assert await albums_for("JAY-Z", "Empire State of Mind", also_artist="JAY-Z, Alicia Keys") == ["Women in Technology"]
    assert 'artist:"JAY-Z"' in asked[0] and 'artist:"JAY-Z, Alicia Keys"' in asked[1]
    assert await albums_for("Niemand", "Nichts") == [] and len(asked) == 3
    assert await albums_for("Niemand", "Nichts") == [] and len(asked) == 3         # auch "kein Album" wird gemerkt
    db.ex("UPDATE mb_albums SET fetched='2020-01-01T00:00:00Z'")                   # veraltet: neu fragen
    assert mb._cached(mb._key("Niemand", "Nichts")) is None and mb._cached(mb._key("JAY-Z", "Empire State of Mind")) is None


async def test_scan_musicbrainz_down_retried_next_day(env, monkeypatch):
    tmp, calls = env
    pid, tid = _track()
    asked = []

    async def search(q, categories=None, limit=100):
        return []

    async def albums_for(artist, title, limit=3, also_artist=""):
        asked.append(title)
        raise upgrades.musicbrainz.Unavailable("HTTP 503")
    monkeypatch.setattr(services, "prowlarr_search", search)
    monkeypatch.setattr(upgrades.musicbrainz, "albums_for", albums_for)
    monkeypatch.setattr(settings, "upgrade_batch", 500)
    db.ex("UPDATE tracks SET upgrade_checked=? WHERE status='ok'", (db.now_iso(),))
    db.ex("UPDATE tracks SET upgrade_checked=NULL WHERE id=?", (tid,))
    await upgrades.scan(scheduler.Ctx("upgrade-scan"))
    note = db.one("SELECT upgrade_note FROM tracks WHERE id=?", (tid,))["upgrade_note"]
    assert asked == ["Stolen Dance"] and upgrades.MB_PENDING in note and "gesucht: Milky Chance Stolen Dance" in note
    # am selben Tag nicht erneut, nach 20 h schon (statt erst nach UPGRADE_RECHECK_DAYS)
    assert "keine fälligen Titel" in await upgrades.scan(scheduler.Ctx("upgrade-scan"))
    from datetime import datetime, timedelta, timezone
    old = db.iso(datetime.now(timezone.utc) - timedelta(hours=21))
    db.ex("UPDATE tracks SET upgrade_checked=? WHERE id=?", (old, tid))
    await upgrades.scan(scheduler.Ctx("upgrade-scan"))
    assert asked == ["Stolen Dance"] * 2
    db.ex("UPDATE tracks SET upgrade_checked=?, upgrade_note='keine Treffer' WHERE id=?", (old, tid))
    assert "keine fälligen Titel" in await upgrades.scan(scheduler.Ctx("upgrade-scan"))


async def test_search_order_album_before_title_only(env, monkeypatch):
    """Kuenstler + Titel, dann das Album laut MusicBrainz, erst zuletzt nur der Titel (lieferte fast nur fremde Kuenstler)."""
    tmp, calls = env
    pid, tid = _track()
    db.ex("DELETE FROM upgrades WHERE track_id=?", (tid,))
    queries = []

    async def search(q, categories=None, limit=100):
        queries.append(q)
        if q == "Milky Chance Stolen Dance":      # Single schon versucht (inhaltlich unpassend): frueher blieb die Album-Suche dann aus
            return [{"guid": "s", "title": "Milky Chance-Stolen Dance-SINGLE-WEB-FLAC-2013", "size": 4e7, "indexer": "x", "downloadUrl": "http://prowlarr/s"}]
        return []

    async def albums_for(artist, title, limit=3, also_artist=""):
        return ["Sadnecessary"]
    did = db.ex("INSERT INTO downloads(nzo_id,kind,title,status,track_id,indexer,created,updated) VALUES('nzo_ord','upgrade','Milky Chance-Stolen Dance-SINGLE-WEB-FLAC-2013','done',?,'x',?,?)",
                (tid, db.now_iso(), db.now_iso()))
    db.ex("INSERT INTO upgrades(track_id,download_id,release,status,message,created) VALUES(?,?,'Milky Chance-Stolen Dance-SINGLE-WEB-FLAC-2013','nomatch','nicht im Release',?)",
          (tid, did, db.now_iso()))
    monkeypatch.setattr(services, "prowlarr_search", search)
    monkeypatch.setattr(upgrades.musicbrainz, "albums_for", albums_for)
    t = db.one("SELECT * FROM tracks WHERE id=?", (tid,))
    r = await upgrades.search_track(t, fallback_ok=True)
    assert queries == ["Milky Chance Stolen Dance", "Milky Chance Sadnecessary", "Stolen Dance"]
    assert not r["found"] and r["fallback"] and "schon versucht" in r["note"]
    queries.clear()
    r = await upgrades.search_track(t, fallback_ok=False)
    assert queries == ["Milky Chance Stolen Dance", "Stolen Dance"] and not r["fallback"]


async def test_full_scan_has_no_album_limit(env, monkeypatch):
    tmp, calls = env
    pid, tid = _track()
    asked = []

    async def search(q, categories=None, limit=100):
        return []

    async def albums_for(artist, title, limit=3, also_artist=""):
        asked.append(title)
        return []
    monkeypatch.setattr(services, "prowlarr_search", search)
    monkeypatch.setattr(upgrades.musicbrainz, "albums_for", albums_for)
    monkeypatch.setattr(settings, "upgrade_album_fallbacks", 0)
    monkeypatch.setattr(settings, "upgrade_batch", 500)
    db.ex("UPDATE tracks SET upgrade_checked=NULL WHERE status='ok'")
    await upgrades.scan(scheduler.Ctx("upgrade-scan"))
    assert asked == []                                                # Tageslauf: Grenze gilt
    db.ex("UPDATE tracks SET upgrade_checked=NULL WHERE status='ok'")
    db.kv_set("upgrade_scan_full", True)
    await upgrades.scan(scheduler.Ctx("upgrade-scan"))
    assert "Stolen Dance" in asked                                    # von Hand gestartet: fuer jeden Titel


def test_version_ok_original_wanted():
    """Aus den abgelehnten Vorschlaegen (2026-11-10): andere Fassungen, obwohl das Original gesucht war."""
    bad = [("Losing It", "FISHER-Losing It (Remixed)-WEB-FLAC-2019"),
           ("Hey Brother", "Avicii-Hey Brother (Remixes)-WEB-FLAC-2013"),
           ("Bodies", "Drowning Pool-Bodies (Crossroads Mix)-WEB-FLAC"),
           ("Riptide", "Vance Joy-Riptide (chill)-SINGLE-WEB-FLAC-2023"),
           ("Sweater Weather", "The Neighbourhood-Sweater Weather (Guitar Version)-WEB-FLAC"),
           ("Fast Car", "Tracy Chapman-Fast Car (Acoustic)-WEB-FLAC"),
           ("Wake Me Up", "Avicii-Wake_Me_Up_(Country_Version)-WEB-FLAC-2014"),
           ("Wake Me Up", "Avicii-Wake Me Up Country Version-WEB-FLAC-2014"),          # auch ohne Klammern
           ("Zombie", "The Cranberries-Zombie-Live-FLAC-1995"),
           ("In the End", "Linkin Park-In the End (Demo)-WEB-FLAC-2020")]
    for want, rel in bad:
        assert not upgrades.version_ok(want, rel)[0], rel
        assert upmatch.evaluate({"title": rel, "size": 4e7}, upmatch.Ident(rel.split("-")[0], want)).reason == "fassung", rel
    good = [("Live Forever", "Oasis-Live Forever-WEB-FLAC-1994", "Oasis"),             # Wort gehoert zum Titel
            ("Dub Be Good to Me", "Beats International-Dub Be Good to Me-FLAC", "Beats International"),
            ("Whistle", "Flo Rida-Whistle (Album Version)-WEB-FLAC-2012", "Flo Rida"),
            ("Insomnia", "Faithless-Insomnia (Radio Edit)-WEB-FLAC", "Faithless"),
            ("Stolen Dance", "Milky Chance-Stolen Dance (2013 Single Version)-FLAC", "Milky Chance"),
            ("Cover Me", "Bruce Springsteen-Cover Me-FLAC-1984", "Bruce Springsteen"),
            ("Valerie", "Mark Ronson-Version-CD-FLAC-2007", "Mark Ronson"),              # Albumname "Version"
            ("Whistle", "Flo Rida-Wild Ones Deluxe Version-WEB-FLAC-2012", "Flo Rida"),
            ("Tokyo", "Live-Throwing Copper-FLAC-1994", "Live")]                        # Wort gehoert zum Kuenstler
    for want, rel, artist in good:
        assert upgrades.version_ok(want, rel, artist)[0], rel
    # gesuchter Remix: wie bisher muss der Remixer im Release stehen
    assert upgrades.version_ok("Losing It (Remixed)", "FISHER-Losing It (Remixed)-WEB-FLAC-2019")[0]


def test_other_act_parody_and_remake():
    ident = upmatch.Ident("Avicii", "Wake Me Up")
    for rel in ("Avicii-Wake Me Up (Deluxe Remake)-WEB-FLAC-2014", "Wake Me Up (Parody of Avicii)-WEB-FLAC",
                "Wake Me Up (As Made Famous By Avicii)-FLAC", "Avicii-Wake Me Up (Performance Track)-FLAC"):
        assert upmatch.evaluate({"title": rel, "size": 4e7}, ident).score is None, rel
    assert upmatch.evaluate({"title": "Avicii-Wake Me Up-WEB-FLAC-2013", "size": 4e7}, ident).score is not None


def test_score_prefers_plain_release_and_leading_artist():
    ident = upmatch.Ident("Faithless", "Insomnia")
    plain = upmatch.evaluate({"title": "Faithless-Insomnia-WEB-FLAC-1995", "size": 4e7}, ident).score
    odd = upmatch.evaluate({"title": "Faithless-Insomnia (Sunset Session)-WEB-FLAC-2025", "size": 4e7}, ident).score
    inside = upmatch.evaluate({"title": "Sasha-Insomnia with Faithless-WEB-FLAC-2001", "size": 4e7}, ident).score
    assert plain > odd and (inside is None or plain - inside >= 12)   # unbekannter Zusatz bzw. Kuenstler nicht vorn: Abzug


def test_same_artist_from_tags():
    assert upmatch.same_artist("Timbaland, Keri Hilson", "Timbaland feat. Keri Hilson & D.O.E.")
    assert upmatch.same_artist("P!nk", "Pink") and upmatch.same_artist("Ke$ha", "Kesha")
    assert upmatch.same_artist("Sweet", "The Sweet") and upmatch.same_artist("Milky Chance", "", "")   # ohne Tags nicht pruefbar
    assert upmatch.same_artist("David Guetta", "Various Artists", "David Guetta")
    assert upmatch.same_artist("David Guetta", "", "Various Artists")       # Sampler ohne Interpret am Stueck: nicht pruefbar
    assert not upmatch.same_artist("Kesha", "Weird Al Yankovic", "Weird Al Yankovic")
    assert not upmatch.same_artist("Avicii", "Deluxe Karaoke Band")


def test_clean_artist_numbering_and_wide_comma():
    assert upmatch.clean_artist("1. Blue Swede") == "Blue Swede"
    assert upmatch.split_artists(upmatch.clean_artist("DUEJA，KXXMA")) == ["DUEJA", "KXXMA"]


def test_match_track_needs_similar_title():
    tr = [albums.Track(src=Path("/x/01.flac"), title="Your Love Is My Drug", length=187),
          albums.Track(src=Path("/x/02.flac"), title="Tik Tok", length=200)]
    assert albums.match_track(tr, "Love Takes Over", 187) is None     # gleiche Laenge reicht nicht
    assert albums.match_track(tr, "TiK ToK", 199).title == "Tik Tok"


async def test_only_other_take_in_release(env, monkeypatch):
    """Anthologie mit "Stolen Dance (Live 2015)": nicht als Vorschlag fuer das Original."""
    tmp, calls = env
    pid, tid = _track()
    did = db.ex("INSERT INTO downloads(nzo_id,kind,title,status,track_id,created,updated) VALUES('nzo_live','upgrade','Milky Chance-Anthology-FLAC','importing',?,?,?)",
                (tid, db.now_iso(), db.now_iso()))
    uid = db.ex("INSERT INTO upgrades(track_id,download_id,release,status,created) VALUES(?,?,'Milky Chance-Anthology-FLAC','downloading',?)", (tid, did, db.now_iso()))
    src = settings.media_dir / "downloads" / "complete" / "saugstube" / "Milky Chance-Anthology-FLAC"
    tagged_flac(src / "01.flac", "Stolen Dance (Live 2015)", 1, seconds=313)
    tagged_flac(src / "02.flac", "Flashed Junk Mind", 2, seconds=250)
    msg = await upgrades.on_download_complete(dict(db.one("SELECT * FROM downloads WHERE id=?", (did,))), src)
    u = db.one("SELECT status, message FROM upgrades WHERE id=?", (uid,))
    assert u["status"] == "nomatch" and "nur als andere Fassung im Release: Stolen Dance (Live 2015)" in u["message"], msg


async def test_other_artist_in_tags(env, monkeypatch):
    tmp, calls = env
    for by_hand, want in ((False, "nomatch"), (True, "ready")):
        pid, tid = _track()
        db.ex("DELETE FROM upgrades WHERE track_id=?", (tid,))
        name = f"Hits of the Year FLAC {int(by_hand)}"
        did = db.ex("INSERT INTO downloads(nzo_id,kind,title,status,track_id,created,updated) VALUES(?,'upgrade',?,'importing',?,?,?)",
                    (f"nzo_tag{int(by_hand)}", name, tid, db.now_iso(), db.now_iso()))
        uid = db.ex("INSERT INTO upgrades(track_id,download_id,release,status,message,created) VALUES(?,?,?,'downloading',?,?)",
                    (tid, did, name, upgrades.BY_HAND if by_hand else None, db.now_iso()))
        src = settings.media_dir / "downloads" / "complete" / "saugstube" / name
        tagged_flac(src / "01.flac", "Stolen Dance", 1, artist="The Studio Sound Ensemble", album="Hits of the Year", seconds=313)
        await upgrades.on_download_complete(dict(db.one("SELECT * FROM downloads WHERE id=?", (did,))), src)
        u = db.one("SELECT status, message FROM upgrades WHERE id=?", (uid,))
        assert u["status"] == want, u["message"]
        if not by_hand:
            assert "anderer Interpret laut Tags (The Studio Sound Ensemble" in u["message"]


async def test_low_fingerprint_rejected_and_next_tried(env, monkeypatch):
    """Fingerabdruck unter UPGRADE_FP_REJECT: andere Aufnahme, ohne Rueckfrage verwerfen und den naechsten Kandidaten suchen."""
    tmp, calls = env
    monkeypatch.setattr(analysis, "spectrum_cutoff", lambda p, length=None: None)
    monkeypatch.setattr(analysis, "preview", lambda src, dest, length=None: False)
    monkeypatch.setattr(analysis, "fingerprint", lambda p, seconds=180: [1])
    retried = []
    monkeypatch.setattr(upgrades, "schedule_retry", lambda ids: retried.extend(ids))
    for case, fp, by_hand, want in (("a", 0.55, False, "nomatch"), ("b", 0.61, False, "ready"), ("c", 0.55, True, "ready"), ("d", None, False, "ready")):
        monkeypatch.setattr(analysis, "compare", lambda a, b, fp=fp: fp)
        pid, tid = _track()
        name = f"Milky Chance-Sadnecessary-FLAC-{case}"
        did = db.ex("INSERT INTO downloads(nzo_id,kind,title,status,track_id,created,updated) VALUES(?,'upgrade',?,'importing',?,?,?)",
                    (f"nzo_fp{case}", name, tid, db.now_iso(), db.now_iso()))
        uid = db.ex("INSERT INTO upgrades(track_id,download_id,release,status,message,created) VALUES(?,?,?,'downloading',?,?)",
                    (tid, did, name, upgrades.BY_HAND if by_hand else None, db.now_iso()))
        src = settings.media_dir / "downloads" / "complete" / "saugstube" / name
        tagged_flac(src / "01.flac", "Stolen Dance", 1, seconds=313)
        retried.clear()
        await upgrades.on_download_complete(dict(db.one("SELECT * FROM downloads WHERE id=?", (did,))), src)
        u = db.one("SELECT * FROM upgrades WHERE id=?", (uid,))
        assert u["status"] == want, (case, u["message"])
        if want == "nomatch":
            assert u["message"].startswith("andere Aufnahme (Fingerabdruck 0,55") and u["fp_score"] == 0.55
            assert retried == [tid] and not src.exists()                      # Staging geraeumt, naechster Kandidat
            assert "andere Aufnahme" in db.one("SELECT upgrade_note FROM tracks WHERE id=?", (tid,))["upgrade_note"]
        else:
            assert retried == [] and src.exists()
    monkeypatch.setattr(settings, "upgrade_fp_reject", 0)                     # abgeschaltet: wieder nur Warnung
    monkeypatch.setattr(analysis, "compare", lambda a, b: 0.3)
    pid, tid = _track()
    did = db.ex("INSERT INTO downloads(nzo_id,kind,title,status,track_id,created,updated) VALUES('nzo_fpoff','upgrade','R off','importing',?,?,?)",
                (tid, db.now_iso(), db.now_iso()))
    uid = db.ex("INSERT INTO upgrades(track_id,download_id,release,status,created) VALUES(?,?,'R off','downloading',?)", (tid, did, db.now_iso()))
    src = settings.media_dir / "downloads" / "complete" / "saugstube" / "R off"
    tagged_flac(src / "01.flac", "Stolen Dance", 1, seconds=313)
    await upgrades.on_download_complete(dict(db.one("SELECT * FROM downloads WHERE id=?", (did,))), src)
    assert db.one("SELECT status FROM upgrades WHERE id=?", (uid,))["status"] == "ready"


async def test_waiting_low_fingerprint_dropped_at_start(env, monkeypatch):
    tmp, calls = env
    retried = []
    monkeypatch.setattr(upgrades, "schedule_retry", lambda ids: retried.extend(ids))
    db.ex("UPDATE upgrades SET status='rejected' WHERE status='ready'")
    pid, tid = _track()
    ids = {}
    for key, fp in (("low", 0.52), ("ok", 0.9), ("none", None)):
        ids[key] = db.ex("INSERT INTO upgrades(track_id,release,status,fp_score,message,created) VALUES(?,?,'ready',?,'Treffer: Stolen Dance',?)",
                         (tid, f"Rel {key}", fp, db.now_iso()))
    assert await upgrades.drop_low_fingerprint() == 1 and retried == [tid]
    st = {k: db.one("SELECT status, message FROM upgrades WHERE id=?", (v,)) for k, v in ids.items()}
    assert st["low"]["status"] == "nomatch" and "Fingerabdruck 0,52" in st["low"]["message"]
    assert st["ok"]["status"] == "ready" and st["none"]["status"] == "ready"
    # von Hand gewaehlt: bleibt stehen
    hand = db.ex("INSERT INTO upgrades(track_id,release,status,fp_score,message,created) VALUES(?,'Rel hand','ready',0.4,'Treffer: Stolen Dance',?)",
                 (tid, db.now_iso()))
    db.ex("UPDATE tracks SET upgrade_note='Kandidat: Rel hand (von Hand)' WHERE id=?", (tid,))
    assert await upgrades.drop_low_fingerprint() == 0
    assert db.one("SELECT status FROM upgrades WHERE id=?", (hand,))["status"] == "ready"
    db.ex("UPDATE upgrades SET status='rejected' WHERE track_id=? AND status='ready'", (tid,))


async def test_complete_after_close_keeps_proposal_closed(env, monkeypatch):
    """Waehrend der Pruefung geschlossen (Titel entfernt): der fertige Download oeffnet den Vorschlag nicht wieder."""
    tmp, calls = env
    pid, tid = _track()
    did = db.ex("""INSERT INTO downloads(nzo_id,kind,title,status,track_id,created,updated) VALUES('nzo_cl','upgrade','R','importing',?,?,?)""",
                (tid, db.now_iso(), db.now_iso()))
    uid = db.ex("INSERT INTO upgrades(track_id,download_id,release,status,created) VALUES(?,?,'R','downloading',?)", (tid, did, db.now_iso()))
    src = settings.media_dir / "downloads" / "complete" / "saugstube" / "Rcl"
    tagged_flac(src / "01.flac", "Stolen Dance", 1, seconds=314)
    real = upgrades._analyse

    def closing(u, t, storage, want=None):
        db.ex("UPDATE upgrades SET status='rejected', message='Titel entfernt' WHERE id=?", (uid,))
        return real(u, t, storage, want)
    monkeypatch.setattr(upgrades, "_analyse", closing)
    monkeypatch.setattr(analysis, "fingerprint", lambda p, seconds=180: [1, 2, 3] * 30)
    monkeypatch.setattr(analysis, "spectrum_cutoff", lambda p, length=None: None)
    monkeypatch.setattr(analysis, "preview", lambda src, dest, length=None: False)
    msg = await upgrades.on_download_complete(dict(db.one("SELECT * FROM downloads WHERE id=?", (did,))), src)
    assert "geschlossen" in msg and not src.exists()
    assert db.one("SELECT status FROM upgrades WHERE id=?", (uid,))["status"] == "rejected"
