"""Phase 5: Papierkorb wiederherstellen, Duplikate, Statistik, /api fuer den Watchdog."""
import random

import pytest

from helpers import make_flac
from saugstube import db, extras, library, sync
from saugstube.config import settings


@pytest.fixture
def lib(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "music_dir", tmp_path / "music")
    (tmp_path / "music" / "Playlists").mkdir(parents=True)

    async def nothing():
        return None
    monkeypatch.setattr(sync, "refresh_music_server", nothing)
    return tmp_path / "music"


async def test_restore_makes_track_local(lib):
    pid = db.ex("INSERT INTO playlists(name,url,created) VALUES('Tr','https://soundcloud.com/t/likes',?)", (db.now_iso(),))
    f = "Playlists/Tr/A - B [tr1].flac"
    make_flac(lib / f)
    tid = db.ex("""INSERT INTO tracks(playlist_id,source,source_id,status,file,added,updated) VALUES(?,'soundcloud','tr1','removed',?,?,?)""",
                (pid, f, db.now_iso(), db.now_iso()))
    library.to_trash(f, "Test", tid)
    db.ex("UPDATE tracks SET file=NULL WHERE id=?", (tid,))
    row = [r for r in extras.trash_rows() if r["track_id"] == tid][0]
    assert await extras.restore(row["id"]) == f and (lib / f).exists()
    t = db.one("SELECT * FROM tracks WHERE id=?", (tid,))
    assert t["status"] == "ok" and t["lokal"] == 1 and t["file"] == f
    assert "Tr/A - B [tr1].flac" in (lib / "Playlists" / "Tr.m3u").read_text()


def test_find_duplicates():
    random.seed(5)
    base = [random.getrandbits(32) for _ in range(200)]
    other = [random.getrandbits(32) for _ in range(200)]
    pid = db.ex("INSERT INTO playlists(name,url,created) VALUES('Dup','https://soundcloud.com/d/likes',?)", (db.now_iso(),))
    ids = []
    for sid, fp, dur in (("d1", base, 200), ("d2", base[5:], 201), ("d3", other, 200), ("d4", base, 260)):
        ids.append(db.ex("""INSERT INTO tracks(playlist_id,source,source_id,status,file,duration,fingerprint,added,updated)
                            VALUES(?,'youtube',?,'ok','x',?,?,?,?)""", (pid, sid, dur, extras._pack(fp), db.now_iso(), db.now_iso())))
    groups = [sorted(g) for g in extras.find_duplicates() if set(g) & set(ids)]
    assert groups == [sorted(ids[:2])]          # d3 anderer Klang, d4 andere Laenge


def test_stats_and_status():
    st = extras.stats()
    assert {"sources", "playlists", "reasons", "months", "albums"} <= set(st)
    s = extras.status()
    assert {"ok", "tracks", "missing", "upgrades_ready", "errors", "connections"} <= set(s)


def test_api_token(client, monkeypatch):
    monkeypatch.setattr(settings, "api_token", "")
    assert client.get("/api/status").status_code == 404
    monkeypatch.setattr(settings, "api_token", "geheim-token")
    assert client.get("/api/status").status_code == 401
    assert client.get("/api/status", headers={"Authorization": "Bearer falsch"}).status_code == 401
    assert client.get("/api/status", headers={"Authorization": "Bearer tökén".encode("latin-1")}).status_code == 401   # nicht 500
    r = client.get("/api/status", headers={"Authorization": "Bearer geheim-token"})
    assert r.status_code == 200 and "upgrades_ready" in r.json()
    # Freigabe per Telegram ist entfernt (Nutzer, 2026-11-08): die Schnittstelle ist nur noch lesend
    r = client.post("/api/upgrades/1/replace", headers={"Authorization": "Bearer geheim-token"})
    assert r.status_code in (404, 405)


def test_stats_page(logged_in):
    r = logged_in.get("/stats")
    assert r.status_code == 200 and "Papierkorb" in r.text and "Duplikate" in r.text
    r = logged_in.post("/jobs/duplikate/run?mini=1", headers={"HX-Request": "true"})
    assert 'class="note' in r.text


async def test_delete_duplicate(lib):
    """fcf0: Duplikat entfernen: Datei in den Papierkorb, Quell-Titel bleibt 'deleted' (kein Neu-Download), gemeinsame Datei bleibt."""
    from saugstube import manage
    pid = db.ex("INSERT INTO playlists(name,url,created) VALUES('DupDel','https://soundcloud.com/dd/likes',?)", (db.now_iso(),))
    f = "Playlists/DupDel/A - B [dd1].flac"
    make_flac(lib / f)
    t1 = db.ex("""INSERT INTO tracks(playlist_id,source,source_id,status,file,title,artist,added,updated)
                  VALUES(?,'soundcloud','dd1','ok',?,'B','A',?,?)""", (pid, f, db.now_iso(), db.now_iso()))
    shared = "Albums/X/Y/01 - B.flac"
    make_flac(lib / shared)
    t2 = db.ex("INSERT INTO tracks(playlist_id,source,source_id,status,file,lokal,added,updated) VALUES(?,'usenet','u:1','ok',?,1,?,?)", (pid, shared, db.now_iso(), db.now_iso()))
    t3 = db.ex("INSERT INTO tracks(playlist_id,source,source_id,status,file,lokal,added,updated) VALUES(?,'usenet','u:2','ok',?,1,?,?)", (pid, shared, db.now_iso(), db.now_iso()))
    db.kv_set("duplicates", {"at": db.now_iso(), "groups": [[t1, t2, t3]]})
    msg = await manage.delete_track(t1)
    assert "Papierkorb" in msg and not (lib / f).exists()
    assert db.one("SELECT status FROM tracks WHERE id=?", (t1,))["status"] == "deleted"
    await manage.delete_track(t2)
    assert (lib / shared).exists()                                                 # Datei von t3 noch genutzt
    assert db.one("SELECT status FROM tracks WHERE id=?", (t2,))["status"] == "deleted"   # bleibt (Wiederherstellen kann verknuepfen)
    assert db.kv_get("duplicates")["groups"] == []


def test_logs_page(logged_in, monkeypatch):
    """c4e7: Logs gruppiert je Quelle, Saugstube-Meldungen aus dem Speicher, Arr ueber die API."""
    import logging
    from saugstube import logs
    logging.getLogger("saugstube.test").warning("Testmeldung fuer die Log-Seite")
    logging.getLogger("uvicorn.access").info('127.0.0.1 - "GET /healthz HTTP/1.1" 200')   # wird ausgefiltert
    r = logged_in.get("/logs")
    assert r.status_code == 200 and "Testmeldung fuer die Log-Seite" in r.text and "GET /healthz" not in r.text
    r = logged_in.get("/_logs?src=saugstube&level=error", headers={"HX-Request": "true"})
    assert "Testmeldung" not in r.text and 'data-morph' in r.text
    monkeypatch.setattr(settings, "radarr_api_key", "r")

    async def fake_fetch():
        return [logs._norm_arr({"time": "2026-11-08T03:00:00.123Z", "level": "Error", "logger": "DownloadService", "message": "Kaputt"})]
    monkeypatch.setitem(logs.SOURCES, "radarr", ("Radarr", lambda: True, fake_fetch))
    logs._cache.clear()
    r = logged_in.get("/logs?src=radarr")
    assert "Kaputt" in r.text and "DownloadService" in r.text and 'aria-current="page">Radarr' in r.text



async def test_review_delete_restore_and_upgrades(lib):
    """Review: lokale Titel nach dem Loeschen wiederherstellbar; offene Upgrades werden geschlossen."""
    from saugstube import extras, manage, upgrades
    pid = db.ex("INSERT INTO playlists(name,url,created) VALUES('RevDel','https://soundcloud.com/rv/likes',?)", (db.now_iso(),))
    f = "Playlists/RevDel/L - T [rv1].flac"
    make_flac(lib / f)
    tid = db.ex("INSERT INTO tracks(playlist_id,source,source_id,status,file,lokal,title,artist,added,updated) VALUES(?,'youtube','rv1','ok',?,1,'T','L',?,?)",
                (pid, f, db.now_iso(), db.now_iso()))
    uid = db.ex("INSERT INTO upgrades(track_id,release,status,created) VALUES(?,'R','replacing',?)", (tid, db.now_iso()))
    with pytest.raises(manage.UserError, match="ersetzt"):   # laufendes Ersetzen: nicht darunter wegloeschen
        await manage.delete_track(tid)
    db.ex("UPDATE upgrades SET status='ready' WHERE id=?", (uid,))
    chk = db.ex("INSERT INTO upgrades(track_id,release,status,created) VALUES(?,'R2','checking',?)", (tid, db.now_iso()))
    await manage.delete_track(tid)
    assert db.one("SELECT status FROM upgrades WHERE id=?", (uid,))["status"] == "rejected"
    assert db.one("SELECT status FROM upgrades WHERE id=?", (chk,))["status"] == "rejected"
    try:
        await upgrades.replace(uid)
    except ValueError:
        pass
    trash = [r for r in extras.trash_rows() if r["track_id"] == tid][0]
    await extras.restore(trash["id"])
    t = db.one("SELECT * FROM tracks WHERE id=?", (tid,))
    assert t["status"] == "ok" and t["file"] == f and "RevDel/L - T [rv1].flac" in (lib / "Playlists" / "RevDel.m3u").read_text()


def test_review_access_log_filter(logged_in):
    import logging
    from saugstube import logs
    acc = logging.getLogger("uvicorn.access")
    rec = lambda m, p, st: logging.LogRecord("uvicorn.access", 20, "", 0, '%s - "%s %s HTTP/%s" %d', ("1.2.3.4", m, p, "1.1", st), None)  # noqa: E731
    assert logs._quiet_access(rec("GET", "/video/filme/3/stage", 200)) and logs._quiet_access(rec("GET", "/upgrades", 200))
    assert not logs._quiet_access(rec("POST", "/upgrades/3/replace", 200)) and not logs._quiet_access(rec("GET", "/x", 500))


def test_api_downloads_and_upgrades(client, monkeypatch):
    """Lesende Schnittstelle fuer den Watchdog: Download-Verlauf und Upgrade-Liste (mit Token, ohne Links/Schluessel)."""
    from saugstube import db
    monkeypatch.setattr(settings, "api_token", "geheim-token")
    h = {"Authorization": "Bearer geheim-token"}
    assert client.get("/api/downloads").status_code == 401 and client.get("/api/upgrades").status_code == 401
    db.ex("INSERT INTO downloads(nzo_id,kind,title,status,message,created,updated) VALUES('nzo_api','upgrade','Api Rel FLAC','failed','unvollständig',?,?)",
          (db.now_iso(), db.now_iso()))
    r = client.get("/api/downloads?status=failed&limit=5", headers=h).json()
    assert r["downloads"] and all(d["status"] == "failed" for d in r["downloads"]) and "downloadUrl" not in r["downloads"][0]
    assert r["counts"].get("failed", 0) >= 1
    r = client.get("/api/upgrades?misses=1", headers=h).json()
    assert {"counts", "candidates", "scan", "upgrades", "misses"} <= set(r)
    assert client.get("/api/upgrades?limit=abc", headers=h).status_code == 200


def test_container_logs_via_watchdog(logged_in, monkeypatch):
    """Container-Ausgabe ueber die Logs-API des homelab-watchdog (eigenes Token, feste Liste)."""
    import httpx
    from saugstube import logs
    from saugstube.config import settings
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"], seen["url"] = request.headers.get("authorization"), str(request.url)
        if request.url.path.endswith("/navidrome"):
            return httpx.Response(200, json={"container": "navidrome", "lines": [
                {"ts": "2026-12-05T08:00:00.123Z", "level": "info", "text": "Scan fertig"},
                {"ts": "2026-12-05T08:01:00Z", "level": "error", "text": "<b>kaputt</b>"},
                {"ts": "2026-12-05T08:02:00Z", "level": None, "text": "ohne Stufe"}]})
        if request.url.path.endswith("/jellyfin"):   # Review 2026-12-06: FastAPI-422 (detail als Liste), Antwort ohne Objekt
            return httpx.Response(422, json={"detail": [{"type": "int_parsing", "loc": ["query", "lines"]}]})
        if request.url.path.endswith("/altmount"):
            return httpx.Response(200, json=["kein", "objekt"])
        return httpx.Response(404, json={"detail": "Container nicht freigegeben"})
    real = httpx.AsyncClient
    monkeypatch.setattr(logs.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(settings, "watchdog_logs_token", "")
    logs._cache.clear()
    assert "navidrome" not in dict(logs.services())                     # ohne Token: keine Container-Reiter
    monkeypatch.setattr(settings, "watchdog_logs_token", "t" * 32)
    assert dict(logs.services())["navidrome"] == "Navidrome" and logs.arten("saugstube") == ["programm", "container"]
    r = logged_in.get("/logs?src=navidrome")
    assert seen["auth"] == "Bearer " + "t" * 32 and seen["url"].startswith("http://homelab-watchdog:8080/api/logs/navidrome?lines=300")
    html = r.text
    assert "Container-Ausgabe" in html and "&lt;b&gt;kaputt&lt;/b&gt;" in html and "<b>kaputt</b>" not in html
    assert html.index("ohne Stufe") < html.index("Scan fertig")         # neueste zuerst
    r = logged_in.get("/_logs?src=navidrome&art=container&level=error", headers={"HX-Request": "true"})
    assert "kaputt" in r.text and "Scan fertig" not in r.text
    logs._cache.clear()
    r = logged_in.get("/logs?src=lidarr")
    assert "Logs-API aus oder Container nicht freigegeben" in r.text
    r = logged_in.get("/logs?src=saugstube&art=container")
    assert 'art=container' in r.text and "Programm-Log" in r.text      # Umschalter bei Diensten mit beiden Arten
    r = logged_in.get("/_logs?src=jellyfin&art=container", headers={"HX-Request": "true"})
    assert r.status_code == 200 and "HTTP 422" in r.text and "int_parsing" not in r.text
    r = logged_in.get("/_logs?src=altmount&art=container", headers={"HX-Request": "true"})
    assert r.status_code == 200 and "unerwartete Antwort" in r.text
