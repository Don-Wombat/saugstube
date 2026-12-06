"""Bereich Usenet: Zielordner, Planung, Upload, Laden aus der Suche, Verschieben nach dem Download, Seite."""
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from saugstube import db, downloads, services, usenet
from saugstube.config import settings

NZB = b'<?xml version="1.0"?><nzb xmlns="http://www.newzbin.com/DTD/2003/nzb"><file subject="x"></file></nzb>'


@pytest.fixture
def media(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "media_dir", tmp_path / "media")
    monkeypatch.setattr(settings, "data_dir", tmp_path / "data")
    monkeypatch.setattr(settings, "sabnzbd_api_key", "k")
    monkeypatch.setattr(settings, "prowlarr_api_key", "k")
    for d in ("filme/Action", "serien", "downloads/complete/saugstube", "downloads/incomplete", ".versteckt"):
        (tmp_path / "media" / d).mkdir(parents=True)
    monkeypatch.setattr(downloads.scheduler, "trigger", lambda n: True)
    calls = {"url": [], "file": [], "del": []}

    async def add_url(url, name):
        calls["url"].append(url)
        return f"nzo_u{len(calls['url'])}_{name[:5]}"

    async def add_file(path, name):
        calls["file"].append(Path(path).read_bytes())
        return f"nzo_f{len(calls['file'])}"

    async def delete(nzo, history=True, del_files=False):
        calls["del"].append(nzo)
    monkeypatch.setattr(services, "sab_add_url", add_url)
    monkeypatch.setattr(services, "sab_add_file", add_file)
    monkeypatch.setattr(services, "sab_delete", delete)
    db.ex("DELETE FROM downloads WHERE kind='manual'")
    return tmp_path / "media", calls


def test_folders_and_target(media):
    root, _ = media
    f = usenet.folders()
    assert "filme" in f and "filme/Action" in f and "serien" in f and "downloads/complete" in f
    assert "downloads/incomplete" not in f and not any(x.startswith(".") for x in f)
    assert usenet.target_dir("", "") is None                                     # im SABnzbd-Ordner lassen
    assert usenet.target_dir("filme", "") == (root / "filme").resolve()
    assert usenet.target_dir("filme", "Neu (2026)") == (root / "filme" / "Neu (2026)").resolve()
    for bad in (("../etc", ""), ("filme/../../x", ""), ("gibtsnicht", ""), ("filme", "a/b"), ("filme", ".."),
                ("filme/Action", ".."), ("filme/Action", "."), ("filme", ".versteckt")):
        with pytest.raises(usenet.UsenetError):
            usenet.target_dir(*bad)


def test_parse_start():
    assert usenet.parse_start("") is None
    assert usenet.parse_start("2000-01-01T10:00") is None                        # vorbei = sofort
    later = (datetime.now(ZoneInfo(settings.tz)) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")
    iso = usenet.parse_start(later)
    assert iso and iso.endswith("Z") and iso > db.now_iso()
    with pytest.raises(usenet.UsenetError):
        usenet.parse_start("morgen")


async def test_grab_now_and_scheduled(media):
    root, calls = media
    tok = downloads.remember([{"title": "Ein.Film.2024.1080p", "size": 5e9, "indexer": "geek", "downloadUrl": "http://prowlarr/1"}])[0]["token"]
    did = await usenet.grab(tok, root / "filme", None)
    d = db.one("SELECT * FROM downloads WHERE id=?", (did,))
    assert d["status"] == "queued" and d["nzo_id"] and d["kind"] == "manual" and calls["url"] == ["http://prowlarr/1"]
    assert d["nzb_url"] is None and d["target"] == str(root / "filme")           # NZB-Link mit API-Key nicht liegen lassen
    with pytest.raises(usenet.UsenetError):                                     # dasselbe Release laeuft schon
        await usenet.grab(tok, None, None)
    # geplant: erst zur Startzeit an SABnzbd
    tok2 = downloads.remember([{"title": "Andere.Serie.S01", "size": 1e9, "downloadUrl": "http://prowlarr/2"}])[0]["token"]
    later = db.iso(datetime.now(timezone.utc) + timedelta(hours=1))
    did2 = await usenet.grab(tok2, None, later)
    assert db.one("SELECT status, nzb_url FROM downloads WHERE id=?", (did2,))["status"] == "scheduled"
    assert await usenet.plan() == "nichts fällig" and len(calls["url"]) == 1
    db.ex("UPDATE downloads SET start_at='2000-01-01T00:00:00Z' WHERE id=?", (did2,))
    assert await usenet.plan() == "1 gestartet"
    assert db.one("SELECT status FROM downloads WHERE id=?", (did2,))["status"] == "queued" and calls["url"][-1] == "http://prowlarr/2"


async def test_upload_schedule_cancel_and_start_now(media):
    root, calls = media
    with pytest.raises(usenet.UsenetError):
        await usenet.upload("bild.jpg", b"x", None, None)
    with pytest.raises(usenet.UsenetError):
        await usenet.upload("kaputt.nzb", b"kein xml", None, None)
    later = db.iso(datetime.now(timezone.utc) + timedelta(hours=3))
    did = await usenet.upload("Mein Release.nzb", NZB, root / "serien", later)
    d = db.one("SELECT * FROM downloads WHERE id=?", (did,))
    assert d["status"] == "scheduled" and Path(d["nzb_file"]).read_bytes() == NZB and d["title"] == "Mein Release"
    await usenet.start_now(did)                                                 # "Jetzt" statt warten
    d = db.one("SELECT * FROM downloads WHERE id=?", (did,))
    assert d["status"] == "queued" and calls["file"] == [NZB] and d["nzb_file"] is None
    # geplant und abgebrochen: NZB-Datei wird geloescht
    did2 = await usenet.upload("Zweites.nzb", NZB, None, later)
    f = Path(db.one("SELECT nzb_file FROM downloads WHERE id=?", (did2,))["nzb_file"])
    await usenet.cancel(did2)
    assert db.one("SELECT status FROM downloads WHERE id=?", (did2,))["status"] == "cancelled" and not f.exists()


async def test_finish_moves_folder(media):
    root, calls = media
    for name, target in (("Film.A", root / "filme"), ("Film.A", root / "filme"), ("Ohne.Ziel", None)):
        src = root / "downloads/complete/saugstube" / name
        src.mkdir(parents=True, exist_ok=True)
        (src / "film.mkv").write_bytes(b"v")
        did = db.ex("""INSERT INTO downloads(nzo_id,kind,title,status,target,created,updated) VALUES(?,'manual',?,'downloading',?,?,?)""",
                    (f"nzo_fin_{name}_{target is None}_{len(calls['del'])}", name, str(target) if target else None, db.now_iso(), db.now_iso()))
        await downloads._complete(dict(db.one("SELECT * FROM downloads WHERE id=?", (did,))), str(src))
        d = db.one("SELECT * FROM downloads WHERE id=?", (did,))
        assert d["status"] == "done", d["message"]
        if target:
            assert not src.exists() and Path(d["moved_to"]).is_dir() and (Path(d["moved_to"]) / "film.mkv").exists()
        else:
            assert src.exists() and d["moved_to"] == str(src)
    assert (root / "filme/Film.A").is_dir() and (root / "filme/Film.A (2)").is_dir()   # gleicher Name: nicht ueberschreiben
    assert len(calls["del"]) == 3                                                 # SABnzbd-Verlauf bereinigt
    assert not any(d["kind"] == "manual" for d in downloads.active())            # nicht auf der Seite Hinzufuegen


async def test_submit_once_while_sabnzbd_answers(media, monkeypatch):
    """Waehrend der Uebergabe an SABnzbd: plan() und Abbrechen duerfen die Zeile nicht noch einmal anfassen."""
    import asyncio
    root, calls = media
    gate = asyncio.Event()

    async def slow_add_file(path, name):
        calls["file"].append(Path(path).read_bytes())
        await gate.wait()
        return "nzo_slow"
    monkeypatch.setattr(services, "sab_add_file", slow_add_file)
    task = asyncio.create_task(usenet.upload("Langsam.nzb", NZB, None, None))
    while not calls["file"]:
        await asyncio.sleep(0)
    did = db.one("SELECT id FROM downloads WHERE title='Langsam'")["id"]
    assert await usenet.plan() == "1 gestartet" and len(calls["file"]) == 1     # faellig, aber schon in Uebergabe
    with pytest.raises(usenet.UsenetError):
        await usenet.cancel(did)
    gate.set()
    await task
    d = db.one("SELECT * FROM downloads WHERE id=?", (did,))
    assert d["status"] == "queued" and d["nzo_id"] == "nzo_slow" and len(calls["file"]) == 1


async def test_failed_submit_drops_nzb(media, monkeypatch):
    async def broken(path, name):
        raise RuntimeError("SABnzbd weg")
    monkeypatch.setattr(services, "sab_add_file", broken)
    did = await usenet.upload("Kaputt.nzb", NZB, None, None)
    d = db.one("SELECT * FROM downloads WHERE id=?", (did,))
    assert d["status"] == "failed" and d["nzb_file"] is None and not list((settings.data_dir / "nzb").glob("*Kaputt*"))


async def test_finish_after_restart_already_moved(media):
    """Neustart nach dem Verschieben: recover() setzt 'importing' zurueck, der Verlaufseintrag kommt erneut - kein Fehler."""
    root, calls = media
    dest = root / "filme" / "Schon.Da"
    dest.mkdir(parents=True)
    src = root / "downloads/complete/saugstube/Schon.Da"                       # gibt es nicht mehr
    did = db.ex("""INSERT INTO downloads(nzo_id,kind,title,status,target,moved_to,created,updated)
                   VALUES('nzo_moved','manual','Schon.Da','downloading',?,?,?,?)""", (str(root / "filme"), str(dest), db.now_iso(), db.now_iso()))
    await downloads._complete(dict(db.one("SELECT * FROM downloads WHERE id=?", (did,))), str(src))
    d = db.one("SELECT * FROM downloads WHERE id=?", (did,))
    assert d["status"] == "done" and str(dest) in d["message"] and "nzo_moved" in calls["del"]


def test_rows_keep_newest(media, monkeypatch):
    now = db.now_iso()
    for i in range(205):
        db.ex("INSERT INTO downloads(kind,title,status,start_at,created,updated) VALUES('manual',?,'scheduled',?,?,?)", (f"R{i}", now, now, now))
    titles = [r["title"] for r in usenet.rows()]
    assert len(titles) == 200 and titles[0] == "R5" and titles[-1] == "R204"     # neueste dabei, aelteste oben


def test_usenet_page(logged_in, media):
    r = logged_in.get("/usenet")
    assert r.status_code == 200 and 'id="ud-opts"' in r.text and 'name="nzb"' in r.text and 'id="ud-card"' in r.text
    assert '<option value="filme">' in r.text
    tabs = r.text.split('aria-label="Hauptnavigation"', 1)[1].split("</nav>", 1)[0]
    assert ">Usenet<" in tabs
    r = logged_in.post("/usenet/upload", files={"nzb": ("Test Upload.nzb", NZB, "application/x-nzb")},
                       data={"target": "serien", "new_dir": "", "start_at": ""}, headers={"HX-Request": "true"})
    assert "an SABnzbd übergeben" in r.text and r.headers.get("HX-Trigger") == "usenet-changed"
    r = logged_in.get("/_usenet/downloads", headers={"HX-Request": "true"})
    assert "Test Upload" in r.text and "Ziel: serien" in r.text
    r = logged_in.post("/usenet/upload", data={"target": "../x", "start_at": ""}, files={"nzb": ("a.nzb", NZB, "application/x-nzb")},
                       headers={"HX-Request": "true"})
    assert "note" in r.text and "warn" in r.text


def test_usenet_shows_add_and_video(logged_in, media, monkeypatch):
    """Wunsch 2026-12-05: Songs aus "Hinzufuegen" und Filme/Serien aus Radarr/Sonarr stehen ebenfalls unter Usenet."""
    from saugstube import arr
    db.ex("DELETE FROM downloads WHERE kind='add'")
    pid = db.ex("INSERT INTO playlists(name,url,created) VALUES('UsenetPL','https://soundcloud.com/upl/likes',?)", (db.now_iso(),))
    now = db.now_iso()
    db.ex("INSERT INTO downloads(kind,title,status,playlist_id,created,updated) VALUES('add','Hinzu Song','downloading',?,?,?)", (pid, now, now))
    r = logged_in.get("/_usenet/downloads", headers={"HX-Request": "true"})
    assert "Hinzu Song" in r.text and "für UsenetPL" in r.text

    async def vq():
        return [{"id": 7, "kind": "movie", "label": "Film", "title": "Ein Film", "progress": 0.5, "timeleft": "00:10:00",
                 "status": "downloading", "state": "downloading", "problem": False, "message": "", "client": "SABnzbd"}], None
    monkeypatch.setattr(usenet, "video_queue", vq)
    monkeypatch.setattr(usenet, "video_on", lambda: True)
    r = logged_in.get("/usenet")
    assert 'id="uv-card"' in r.text and 'id="uv-movie-7"' in r.text and "Ein Film" in r.text and "SABnzbd" in r.text
    r = logged_in.get("/_usenet/video", headers={"HX-Request": "true"})
    assert 'id="uv-movie-7"' in r.text and "50 %" in r.text

    async def vq_err():
        return [], "Radarr: weg"
    monkeypatch.setattr(usenet, "video_queue", vq_err)
    r = logged_in.get("/_usenet/video", headers={"HX-Request": "true"})
    assert "Radarr: weg" in r.text and "laden gerade nichts" in r.text

    async def vq_slow():   # Review 2026-12-06: haengendes Radarr haelt die Seite nicht auf, die Karte laedt nach
        await asyncio.sleep(5)
        return [], None
    monkeypatch.setattr(usenet, "video_queue", vq_slow)
    monkeypatch.setattr(usenet, "VIDEO_PAGE_WAIT", 0.05)
    r = logged_in.get("/usenet")
    assert 'id="uv-card"' in r.text and 'hx-trigger="load, saug:refresh' in r.text and "antworten langsam" in r.text
    monkeypatch.setattr(usenet, "video_on", lambda: False)
    assert 'id="uv-card"' not in logged_in.get("/usenet").text
    db.ex("DELETE FROM downloads WHERE kind='add'")
