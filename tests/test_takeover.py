"""Album-Mitnahme, Indexer-Ausfall, Upgrade rueckgaengig, Stern/Bewertung in Navidrome (0.12.0)."""
import shutil

import httpx
import pytest

from test_phase3 import tagged_flac
from test_phase4 import env  # noqa: F401 - Fixture
from saugstube import albums, analysis, db, downloads, navidrome_marks, scheduler, services, upgrades
from saugstube.config import settings
from helpers import make_flac

ARTIST = "Mitnahme Band"


@pytest.fixture
def quiet_checks(monkeypatch):
    """Pruefungen ohne ffmpeg: gleicher Fingerabdruck, kein Spektrum, Hoerproben als Platzhalter."""
    monkeypatch.setattr(analysis, "fingerprint", lambda p, seconds=180: [1, 2, 3] * 30)
    monkeypatch.setattr(analysis, "spectrum_cutoff", lambda p, length=None: None)
    monkeypatch.setattr(analysis, "preview", lambda src, dest, length=None: False)

    def fake_import(path):
        rel = albums.plan_release(path)
        rel.album_dir.mkdir(parents=True, exist_ok=True)
        for t in rel.tracks:
            if not t.dest.exists():
                shutil.copy2(t.src, t.dest)
        return rel
    monkeypatch.setattr(albums, "import_release", fake_import)


def _pl(name="MitPl"):
    row = db.one("SELECT id FROM playlists WHERE name=?", (name,))
    if row:
        return row["id"]
    (settings.playlists_dir / name).mkdir(parents=True, exist_ok=True)
    return db.ex("INSERT INTO playlists(name,url,created) VALUES(?,'https://youtube.com/playlist?list=m',?)", (name, db.now_iso()))


def _yt(title, sid, seconds=200, artist=ARTIST, pl="MitPl"):
    pid = _pl(pl)
    f = f"Playlists/{pl}/{artist} - {title} [{sid}].opus"
    make_flac(settings.music_dir / f, seconds)
    db.ex("DELETE FROM tracks WHERE source_id=?", (sid,))
    return db.ex("""INSERT INTO tracks(playlist_id,source,source_id,url,title,artist,duration,status,file,format,bitrate,added,updated)
                    VALUES(?,'youtube',?,'https://youtu.be/x',?,?,?,'ok',?,'opus',130,?,?)""",
                 (pid, sid, title, artist, seconds, f, db.now_iso(), db.now_iso()))


def _release(name, titles, album="Gemeinsam"):
    src = settings.media_dir / "downloads" / "complete" / "saugstube" / name
    for i, (title, sec) in enumerate(titles, start=1):
        tagged_flac(src / f"{i:02d}.flac", title, i, artist=ARTIST, album=album, seconds=sec)
    return src


def _download(tid, name):
    did = db.ex("INSERT INTO downloads(nzo_id,kind,title,size,status,track_id,created,updated) VALUES(?,'upgrade',?,4e8,'importing',?,?,?)",
                (f"nzo_{name}", name, tid, db.now_iso(), db.now_iso()))
    uid = db.ex("INSERT INTO upgrades(track_id,download_id,release,fmt,level,status,created) VALUES(?,?,?,'FLAC',4,'downloading',?)",
                (tid, did, name, db.now_iso()))
    return did, uid


def _open(tid):
    return db.one("SELECT * FROM upgrades WHERE track_id=? AND status='ready' ORDER BY id DESC", (tid,))


async def test_takeover_from_staging(env, quiet_checks, monkeypatch):  # noqa: F811
    """Ein geladenes Release bringt Vorschlaege fuer weitere Titel mit; das Staging bleibt, bis alle entschieden sind."""
    monkeypatch.setattr(upgrades, "schedule_retry", lambda ids: None)
    a, b, c = _yt("Erstes Lied", "mt1"), _yt("Zweites Lied", "mt2"), _yt("Ganz Woanders", "mt3")
    name = "Mitnahme_Band-Gemeinsam-2020-FLAC"
    src = _release(name, [("Erstes Lied", 200), ("Zweites Lied", 200), ("Drittes", 180)])
    did, uid = _download(a, name)
    msg = await upgrades.on_download_complete(dict(db.one("SELECT * FROM downloads WHERE id=?", (did,))), src)
    assert "+1 weitere" in msg
    ua, ub = _open(a), _open(b)
    assert ua["id"] == uid and ub and ub["staged"] == str(src) and ub["download_id"] == did and upgrades.TAKEN in ub["message"]
    assert not _open(c)
    assert "aus vorhandenem Album" in db.one("SELECT upgrade_note FROM tracks WHERE id=?", (b,))["upgrade_note"]
    assert upgrades.staging_bytes() >= 4e8 and upgrades.staging_bytes() < 8e8 + 1   # einmal gezaehlt
    # Ablehnen des ersten: Staging bleibt fuer den zweiten
    await upgrades.reject(uid)
    assert src.exists()
    # Ersetzen des zweiten: importiert das Album, raeumt das Staging
    await upgrades.replace(ub["id"])
    t = db.one("SELECT * FROM tracks WHERE id=?", (b,))
    assert t["file"].startswith("Albums/Mitnahme Band/Gemeinsam") and "Zweites" in t["file"] and not src.exists()


async def test_sibling_follows_import(env, quiet_checks, monkeypatch):  # noqa: F811
    """Wird ein Titel aus dem Release ersetzt, zeigt der Vorschlag des anderen auf die importierte Datei und bleibt ersetzbar."""
    monkeypatch.setattr(upgrades, "schedule_retry", lambda ids: None)
    a, b = _yt("Lied Eins", "mf1"), _yt("Lied Zwei", "mf2")
    name = "Mitnahme_Band-Folge-FLAC"
    src = _release(name, [("Lied Eins", 200), ("Lied Zwei", 200)], album="Folge")
    did, uid = _download(a, name)
    await upgrades.on_download_complete(dict(db.one("SELECT * FROM downloads WHERE id=?", (did,))), src)
    ub = _open(b)
    await upgrades.replace(uid)
    ub = db.one("SELECT * FROM upgrades WHERE id=?", (ub["id"],))
    assert ub["status"] == "ready" and ub["staged"] is None and "/Albums/" in ub["file"] and not src.exists()
    await upgrades.replace(ub["id"])
    assert "Lied Zwei" in db.one("SELECT file FROM tracks WHERE id=?", (b,))["file"]


async def test_scan_uses_existing_album_without_search(env, quiet_checks, monkeypatch):  # noqa: F811
    tmp, calls = env
    db.ex("UPDATE tracks SET upgrade_checked=? WHERE upgrade_checked IS NULL", (db.now_iso(),))   # nur unser Titel ist faellig
    tid = _yt("Schon Da", "ms1", seconds=190)
    album = settings.albums_dir / ARTIST / "Bibliothek (2019)"
    tagged_flac(album / "01 - Schon Da.flac", "Schon Da", 1, artist=ARTIST, album="Bibliothek", seconds=190)
    db.ex("INSERT OR IGNORE INTO albums(path,artist,album,year,files,fmt,added) VALUES(?,?,?,?,1,'FLAC',?)",
          (f"Albums/{ARTIST}/Bibliothek (2019)", ARTIST, "Bibliothek", "2019", db.now_iso()))
    calls.pop("q", None)
    msg = await upgrades.scan(scheduler.Ctx("upgrade-scan"))
    assert "1 aus vorhandenen Alben" in msg and "q" not in calls   # keine Indexer-Abfrage
    u = _open(tid)
    assert u and u["staged"] is None and u["download_id"] is None and u["file"].endswith("01 - Schon Da.flac")
    await upgrades.replace(u["id"])
    t = db.one("SELECT * FROM tracks WHERE id=?", (tid,))
    assert t["file"] == f"Albums/{ARTIST}/Bibliothek (2019)/01 - Schon Da.flac" and album.exists()
    # Abgelehnt/andere Aufnahme: derselbe Treffer wird nicht bei jedem Scan neu geprueft
    tid2 = _yt("Anders Klingend", "ms2", seconds=150)
    tagged_flac(album / "02 - Anders Klingend.flac", "Anders Klingend", 2, artist=ARTIST, album="Bibliothek", seconds=150)
    monkeypatch.setattr(analysis, "compare", lambda a, b: 0.3)
    srcs = upgrades.local_sources()
    assert upgrades._take_from(dict(db.one("SELECT * FROM tracks WHERE id=?", (tid2,))), srcs) is None
    checked = []
    monkeypatch.setattr(upgrades, "_check", lambda *a, **k: checked.append(1) or {"status": "nomatch"})
    assert upgrades._take_from(dict(db.one("SELECT * FROM tracks WHERE id=?", (tid2,))), srcs) is None and not checked
    assert not db.one("SELECT 1 FROM upgrades WHERE track_id=? AND status='checking'", (tid2,))
    # Pruefung wirft: keine Zeile bleibt auf 'checking', der Treffer gilt nicht als geprueft
    tid3 = _yt("Wirft Fehler", "ms3", seconds=140)
    tagged_flac(album / "03 - Wirft Fehler.flac", "Wirft Fehler", 3, artist=ARTIST, album="Bibliothek", seconds=140)
    srcs = upgrades.local_sources()

    def boom(*a, **k):
        raise OSError("kaputt")
    monkeypatch.setattr(upgrades, "_check", boom)
    assert upgrades._take_from(dict(db.one("SELECT * FROM tracks WHERE id=?", (tid3,))), srcs) is None
    assert not db.one("SELECT 1 FROM upgrades WHERE track_id=?", (tid3,))
    assert not db.one("SELECT 1 FROM takeover_seen WHERE track_id=?", (tid3,))
    # Inzwischen offener Vorschlag (paralleler Scan): kein zweiter
    db.ex("INSERT INTO upgrades(track_id,release,fmt,level,status,created) VALUES(?,'x','FLAC',4,'downloading',?)", (tid3, db.now_iso()))
    checked.clear()
    monkeypatch.setattr(upgrades, "_check", lambda *a, **k: checked.append(1) or {"status": "ready", "fp_score": 1.0})
    assert upgrades._take_from(dict(db.one("SELECT * FROM tracks WHERE id=?", (tid3,))), srcs) is None
    assert db.one("SELECT COUNT(*) AS n FROM upgrades WHERE track_id=?", (tid3,))["n"] == 1 and not checked


async def test_imported_add_album_takes_along(env, quiet_checks, monkeypatch):  # noqa: F811
    """Album ueber "Hinzufuegen" geladen: Kandidaten daraus werden vorgeschlagen."""
    tid = _yt("Beim Hinzufuegen", "ma1", seconds=170)
    seen = []
    monkeypatch.setattr(upgrades, "take_along_bg", lambda path, release, *a, **k: seen.append((path, release)))
    monkeypatch.setattr(downloads, "_on_album", lambda path, release: upgrades.take_along_bg(path, release))
    src = _release("Mitnahme_Band-Neu-FLAC", [("Beim Hinzufuegen", 170)], album="Neu")
    did = db.ex("INSERT INTO downloads(nzo_id,kind,title,status,created,updated) VALUES('nzo_add_m','add','Mitnahme_Band-Neu-FLAC','importing',?,?)",
                (db.now_iso(), db.now_iso()))
    await downloads._finish_add(dict(db.one("SELECT * FROM downloads WHERE id=?", (did,))), src)
    assert seen and seen[0][1] == "Mitnahme_Band-Neu-FLAC"
    assert upgrades.take_along(seen[0][0], seen[0][1]) == 1 and _open(tid)["staged"] is None


async def test_indexer_gap_not_counted_as_no_hits(env, monkeypatch):  # noqa: F811
    tmp, calls = env

    async def empty(q, categories=None, limit=100):
        calls["q"] = q
        return []
    monkeypatch.setattr(services, "prowlarr_search", empty)
    state = {"total": 2, "blocked": ["NZBgeek (Abfragelimit 100/Tag erreicht)"]}

    async def blocked():
        return state
    monkeypatch.setattr(services, "prowlarr_blocked", blocked)
    db.ex("UPDATE tracks SET upgrade_checked=? WHERE upgrade_checked IS NULL", (db.now_iso(),))
    tid = _yt("Leere Antwort", "mi1")
    await upgrades.scan(scheduler.Ctx("upgrade-scan"))
    note = db.one("SELECT upgrade_note FROM tracks WHERE id=?", (tid,))["upgrade_note"]
    assert upgrades.INDEXER_GAP in note and "erneut in einem Tag" in note
    # nach einem Tag wieder faellig (SOON), nicht erst nach 30
    db.ex("UPDATE tracks SET upgrade_checked='2000-01-01T00:00:00Z' WHERE id=?", (tid,))
    db.ex("UPDATE tracks SET upgrade_checked=? WHERE id<>? AND upgrade_checked < ?", (db.now_iso(), tid, "2001"))
    # alle gesperrt: Scan startet gar nicht erst, Titel bleibt faellig
    state["blocked"] = ["NZBgeek (Abfragelimit)", "DrunkenSlug (pausiert nach Fehlern)"]
    with pytest.raises(upgrades.IndexersDown):
        await upgrades.scan(scheduler.Ctx("upgrade-scan"))
    assert db.one("SELECT upgrade_checked FROM tracks WHERE id=?", (tid,))["upgrade_checked"].startswith("2000")


async def test_scan_aborts_mid_run(env, monkeypatch):  # noqa: F811
    tmp, calls = env
    db.ex("UPDATE tracks SET upgrade_checked=? WHERE upgrade_checked IS NULL", (db.now_iso(),))
    ids = [_yt(f"Abbruch {i}", f"mx{i}") for i in range(8)]
    n = {"q": 0}

    async def broken(q, categories=None, limit=100):
        n["q"] += 1
        raise services.ServiceError("HTTP 429")
    monkeypatch.setattr(services, "prowlarr_search", broken)
    with pytest.raises(RuntimeError, match="5 Suchen in Folge"):
        await upgrades.scan(scheduler.Ctx("upgrade-scan"))
    assert n["q"] == 5
    assert all(db.one("SELECT upgrade_checked FROM tracks WHERE id=?", (i,))["upgrade_checked"] is None for i in ids)

    # mitten im Lauf alle Indexer gesperrt: sofort abbrechen
    async def empty(q, categories=None, limit=100):
        n["q"] += 1
        return []
    seq = iter([None, {"total": 1, "blocked": ["X (Abfragelimit)"]}])

    async def blocked():
        return next(seq, {"total": 1, "blocked": ["X"]})
    monkeypatch.setattr(services, "prowlarr_search", empty)
    monkeypatch.setattr(services, "prowlarr_blocked", blocked)
    n["q"] = 0
    with pytest.raises(upgrades.IndexersDown, match="abgebrochen"):
        await upgrades.scan(scheduler.Ctx("upgrade-scan"))
    assert db.one("SELECT COUNT(*) AS n FROM tracks WHERE id IN (%s) AND upgrade_checked IS NULL" % ",".join(map(str, ids)))["n"] == 8
    db.ex("UPDATE tracks SET upgrade_never=1 WHERE id IN (%s)" % ",".join(map(str, ids)))


async def test_prowlarr_blocked_reads_limits(monkeypatch):
    blocked = services.prowlarr_blocked.real
    monkeypatch.setattr(services, "_blocked_cache", None)
    monkeypatch.setattr(settings, "prowlarr_api_key", "k")
    f = lambda q, u=0: [{"name": "baseSettings.queryLimit", "value": q}, {"name": "baseSettings.limitsUnit", "value": u}]  # noqa: E731

    def handler(req: httpx.Request):
        p = req.url.path
        if p.endswith("/indexer"):
            return httpx.Response(200, json=[{"id": 1, "name": "A", "enable": True, "protocol": "usenet", "fields": f(100)},
                                             {"id": 2, "name": "B", "enable": True, "protocol": "usenet", "fields": f(None)},
                                             {"id": 3, "name": "C", "enable": True, "protocol": "usenet", "fields": f(50, 1)},
                                             {"id": 4, "name": "T", "enable": True, "protocol": "torrent", "fields": []}])
        if p.endswith("/indexerstatus"):
            return httpx.Response(200, json=[{"indexerId": 2, "disabledTill": "2999-01-01T00:00:00Z"}])
        if p.endswith("/indexerstats"):
            return httpx.Response(200, json={"indexers": [{"indexerId": 1, "numberOfQueries": 99, "numberOfRssQueries": 1},
                                                          {"indexerId": 3, "numberOfQueries": 10}]})
        return httpx.Response(404)
    real = httpx.AsyncClient
    monkeypatch.setattr(services.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    st = await blocked()
    assert st["total"] == 3 and len(st["blocked"]) == 2
    assert st["blocked"][0].startswith("A (Abfragelimit 100/Tag") and st["blocked"][1].startswith("B (pausiert")


async def test_undo_upgrade(env, quiet_checks, monkeypatch, logged_in):  # noqa: F811
    monkeypatch.setattr(upgrades, "schedule_retry", lambda ids: None)
    tid = _yt("Zurueck Bitte", "mu1")
    old = db.one("SELECT file FROM tracks WHERE id=?", (tid,))["file"]
    name = "Mitnahme_Band-Zurueck-FLAC"
    src = _release(name, [("Zurueck Bitte", 200)], album="Zurueck")
    did, uid = _download(tid, name)
    await upgrades.on_download_complete(dict(db.one("SELECT * FROM downloads WHERE id=?", (did,))), src)
    await upgrades.replace(uid)
    new = db.one("SELECT file FROM tracks WHERE id=?", (tid,))["file"]
    assert not (settings.music_dir / old).exists()
    u = db.one("SELECT * FROM upgrades WHERE id=?", (uid,))
    assert u["old_file"] == old and u["trash_id"] and upgrades.can_undo(u)
    r = logged_in.get("/upgrades")
    assert f'hx-post="/upgrades/{uid}/undo"' in r.text
    r = logged_in.post(f"/upgrades/{uid}/undo", headers={"HX-Request": "true"})
    # gerade ersetzt: Kachel steht noch oben (15 min), die Bestaetigung kommt dort an
    assert "alte Datei ist zurück" in r.text and f'id="up-{uid}"' in r.text and "rückgängig" in r.text
    t = db.one("SELECT * FROM tracks WHERE id=?", (tid,))
    assert t["file"] == old and t["via"] == "original" and t["format"] == "flac" and (settings.music_dir / old).exists()
    assert (settings.music_dir / new).exists()                                    # Albumdatei bleibt im Album
    assert old.split("/")[-1] in (settings.playlists_dir / "MitPl.m3u").read_text()
    assert db.one("SELECT status FROM upgrades WHERE id=?", (uid,))["status"] == "undone"
    assert not upgrades.can_undo(db.one("SELECT * FROM upgrades WHERE id=?", (uid,)))
    assert name in upgrades._tried(tid)[0]                                        # dasselbe Release nicht wieder vorschlagen
    r = logged_in.post(f"/upgrades/{uid}/undo", headers={"HX-Request": "true"})
    assert "Nicht mehr rückgängig" in r.text
    # unter „Erledigt“ (nach dem Wegräumen): Zeile mit Zustand, ohne Knopf
    db.kv_set("upgrades_cleared_at", "2999-01-01T00:00:00Z")   # wie "Erledigte wegräumen", ohne Sekunden-Gleichstand
    r = logged_in.get("/upgrades", headers={"HX-Request": "true"})
    assert f'id="upr-{uid}"' in r.text and "rückgängig gemacht" in r.text and f'/upgrades/{uid}/undo"' not in r.text
    db.kv_set("upgrades_cleared_at", "")


async def test_undo_expires_with_trash(env, quiet_checks, monkeypatch):  # noqa: F811
    monkeypatch.setattr(upgrades, "schedule_retry", lambda ids: None)
    tid = _yt("Zu Spaet", "mu2")
    name = "Mitnahme_Band-Spaet-FLAC"
    src = _release(name, [("Zu Spaet", 200)], album="Spaet")
    did, uid = _download(tid, name)
    await upgrades.on_download_complete(dict(db.one("SELECT * FROM downloads WHERE id=?", (did,))), src)
    await upgrades.replace(uid)
    db.ex("UPDATE upgrades SET decided='2000-01-01T00:00:00Z' WHERE id=?", (uid,))
    assert not upgrades.can_undo(db.one("SELECT * FROM upgrades WHERE id=?", (uid,)))
    db.ex("UPDATE upgrades SET decided=? WHERE id=?", (db.now_iso(), uid))
    db.ex("UPDATE trash SET purge_after='2000-01-01T00:00:00Z' WHERE id=(SELECT trash_id FROM upgrades WHERE id=?)", (uid,))
    from saugstube import library
    library.purge_trash()
    assert not upgrades.can_undo(db.one("SELECT * FROM upgrades WHERE id=?", (uid,)))


async def test_star_and_rating_follow(env, quiet_checks, monkeypatch):  # noqa: F811
    monkeypatch.setattr(upgrades, "schedule_retry", lambda ids: None)
    monkeypatch.setattr(services.navidrome, "user", "u")
    monkeypatch.setattr(services.navidrome, "password", "p")
    monkeypatch.setattr(navidrome_marks.scheduler, "trigger", lambda n: True)
    known = {}
    done = []

    async def find(relpath, title):
        return known.get(relpath)

    async def star(sid):
        done.append(("star", sid))

    async def rate(sid, n):
        done.append(("rate", sid, n))
    monkeypatch.setattr(services.navidrome, "find_song", find)
    monkeypatch.setattr(services.navidrome, "star", star)
    monkeypatch.setattr(services.navidrome, "set_rating", rate)
    tid = _yt("Lieblingslied", "mn1")
    old = db.one("SELECT file FROM tracks WHERE id=?", (tid,))["file"]
    known[old] = {"id": "old", "starred": "2026-01-01T00:00:00Z", "userRating": 4}
    name = "Mitnahme_Band-Liebling-FLAC"
    src = _release(name, [("Lieblingslied", 200)], album="Liebling")
    did, uid = _download(tid, name)
    await upgrades.on_download_complete(dict(db.one("SELECT * FROM downloads WHERE id=?", (did,))), src)
    await upgrades.replace(uid)
    new = db.one("SELECT file FROM tracks WHERE id=?", (tid,))["file"]
    m = db.one("SELECT * FROM nd_marks WHERE track_id=? ORDER BY id DESC", (tid,))
    assert m["starred"] == 1 and m["rating"] == 4 and m["to_file"] == new
    assert "warten" in await navidrome_marks.apply()                             # Navidrome hat noch nicht gescannt
    known[new] = {"id": "new"}
    assert await navidrome_marks.apply() == "1 übertragen"
    assert done == [("star", "new"), ("rate", "new", 4)]
    assert await navidrome_marks.apply() == "nichts zu tun"
    # ohne Stern/Bewertung: nichts vormerken
    assert await navidrome_marks.read("Playlists/gibtsnicht.opus") is None


async def test_find_song_checks_real_path(monkeypatch):
    nd = services.Navidrome("http://nd", "u", "p")

    def handler(req: httpx.Request):
        p = req.url.path
        if p.endswith("/rest/search3"):
            return httpx.Response(200, json={"subsonic-response": {"status": "ok", "searchResult3": {"song": [
                {"id": "a", "path": "Mitnahme Band/Album/01 - Lied.opus"}, {"id": "b", "path": "Mitnahme Band/Album/01 - Lied.opus"}]}}})
        if p.endswith("/auth/login"):
            return httpx.Response(200, json={"token": "t"})
        if p.endswith("/api/song/a"):
            return httpx.Response(200, json={"path": "/music/Playlists/X/anders.opus"})
        if p.endswith("/api/song/b"):
            return httpx.Response(200, json={"path": "/music/Playlists/X/Lied [id].opus"})
        return httpx.Response(404)
    real = httpx.AsyncClient
    monkeypatch.setattr(services.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    assert (await nd.find_song("Playlists/X/Lied [id].opus", "Lied"))["id"] == "b"
    assert await nd.find_song("Playlists/X/fehlt.opus", "Lied") is None
