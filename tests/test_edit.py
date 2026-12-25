"""Songs bearbeiten: Tags in die Datei, Playlist-Wechsel verschiebt die Datei, der Sync laedt verschobene Titel nicht erneut."""
import mutagen
import pytest

from helpers import make_flac
from saugstube import db, library, manage, scheduler, sync, ytdlp
from saugstube.config import settings


@pytest.fixture
def lib(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "music_dir", tmp_path / "music")
    (tmp_path / "music" / "Playlists").mkdir(parents=True)

    async def nothing():
        return None
    monkeypatch.setattr(sync, "refresh_music_server", nothing)
    return tmp_path / "music"


def _pl(name):
    return db.ex("INSERT INTO playlists(name,url,created) VALUES(?,?,?)", (name, f"https://soundcloud.com/{name}/likes", db.now_iso()))


def _track(pid, name, sid, lokal=0):
    f = f"Playlists/{name}/X - Y [{sid}].flac"
    make_flac(settings.music_dir / f)
    return db.ex("""INSERT INTO tracks(playlist_id,source,source_id,url,title,artist,status,file,format,lokal,position,added,updated,seen)
                    VALUES(?,'soundcloud',?,?,'Y','X','ok',?,'flac',?,0,?,?,'x')""",
                 (pid, sid, f"https://soundcloud.com/a/{sid}", f, lokal, db.now_iso(), db.now_iso()))


async def test_edit_tags_only(lib):
    a = _pl("EdA")
    tid = _track(a, "EdA", "e1")
    res = await manage.edit_track(tid, "Neuer Titel", "Neue Künstlerin", a)
    assert res == {"id": tid, "changes": ["Tags"]}
    assert library.tags(lib / "Playlists" / "EdA" / "X - Y [e1].flac") == ("Neue Künstlerin", "Neuer Titel")
    t = db.one("SELECT * FROM tracks WHERE id=?", (tid,))
    assert t["title"] == "Neuer Titel" and t["edited"] == 1
    assert "#EXTINF:120,Neue Künstlerin - Neuer Titel" in (lib / "Playlists" / "EdA.m3u").read_text()
    assert (await manage.edit_track(tid, "Neuer Titel", "Neue Künstlerin", a))["changes"] == []


async def test_move_from_source_playlist(lib, monkeypatch):
    a, b = _pl("MvA"), _pl("MvB")
    tid = _track(a, "MvA", "m1")
    res = await manage.edit_track(tid, "Y", "X", b)
    assert res["id"] != tid and "nach „MvB“ verschoben" in res["changes"]
    old, new = db.one("SELECT * FROM tracks WHERE id=?", (tid,)), db.one("SELECT * FROM tracks WHERE id=?", (res["id"],))
    assert old["status"] == "moved" and old["file"] is None
    assert new["playlist_id"] == b and new["lokal"] == 1 and new["file"] == "Playlists/MvB/X - Y [m1].flac"
    assert mutagen.File(lib / new["file"])["album"] == ["MvB"]          # Album-Tag = neue Playlist
    assert "MvB/X - Y [m1].flac" in (lib / "Playlists" / "MvB.m3u").read_text()
    assert "[m1]" not in (lib / "Playlists" / "MvA.m3u").read_text()

    # Der Sync von A sieht den Titel weiter in der Quelle, laedt ihn aber nicht erneut
    downloads = []

    async def list_top(url):
        return [ytdlp.Entry("m1", "https://soundcloud.com/a/m1", "Y", "X", 120.0, "soundcloud")], 0

    async def download(url, dest, album):
        downloads.append(url)
        return ytdlp.Download(False, error="nein")
    monkeypatch.setattr(ytdlp, "list_top", list_top)
    monkeypatch.setattr(ytdlp, "download", download)
    await sync.sync_playlist(db.one("SELECT * FROM playlists WHERE id=?", (a,)), scheduler.Ctx("sync"))
    assert downloads == [] and db.one("SELECT status FROM tracks WHERE id=?", (tid,))["status"] == "moved"


async def test_move_lokal_and_conflicts(lib):
    a, b = _pl("LkA"), _pl("LkB")
    tid = _track(a, "LkA", "l1", lokal=1)
    res = await manage.edit_track(tid, "Y", "X", b)
    assert res["id"] == tid and db.one("SELECT playlist_id FROM tracks WHERE id=?", (tid,))["playlist_id"] == b
    tid2 = _track(a, "LkA", "l1")
    with pytest.raises(manage.UserError, match="gibt es in"):
        await manage.edit_track(tid2, "Y", "X", b)
    with pytest.raises(manage.UserError):
        await manage.edit_track(tid2, "", "X", a)


def test_edit_routes(logged_in, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "music_dir", tmp_path / "m")
    (tmp_path / "m" / "Playlists").mkdir(parents=True)

    async def nothing():
        return None
    monkeypatch.setattr(sync, "refresh_music_server", nothing)
    a = _pl("UiA")
    tid = _track(a, "UiA", "u1")
    r = logged_in.get(f"/tracks/{tid}/edit", headers={"HX-Request": "true"})
    assert 'name="title"' in r.text and 'class="editing"' in r.text
    r = logged_in.post(f"/tracks/{tid}/edit", data={"title": "T2", "artist": "K2", "playlist": a}, headers={"HX-Request": "true"})
    assert "Gespeichert: Tags" in r.text and 'class="just"' in r.text
    r = logged_in.post(f"/tracks/{tid}/edit", data={"title": "", "artist": "K2", "playlist": a}, headers={"HX-Request": "true"})
    assert "Titel: 1–200 Zeichen" in r.text and 'class="editing"' in r.text
    assert 'id="song-' in logged_in.get(f"/tracks/{tid}/row").text


def test_delete_from_song_list(logged_in, lib):
    """Wunsch 2026-12-05: Songs in der Songliste loeschen (Papierkorb), Rueckgaengig, Auswahl loeschen."""
    a = _pl("DelA")
    t1, t2, t3 = _track(a, "DelA", "d1"), _track(a, "DelA", "d2"), _track(a, "DelA", "d3")
    r = logged_in.get(f"/songs?pl={a}")
    assert f'hx-post="/tracks/{t1}/delete"' in r.text and 'hx-post="/songs/delete"' in r.text
    assert 'hx-target="#sel-note" hx-swap="innerHTML"' in r.text and 'id="sel-note"' in r.text      # Knoepfe bleiben (Review 2026-12-06)
    r = logged_in.post(f"/tracks/{t1}/delete", headers={"HX-Request": "true"})
    assert r.status_code == 200 and "trash-done" in r.text and "14 Tage im Papierkorb" in r.text and f'/tracks/{t1}/restore' in r.text
    assert db.one("SELECT status, file FROM tracks WHERE id=?", (t1,))["status"] == "deleted"
    assert not (lib / "Playlists" / "DelA" / "X - Y [d1].flac").exists()
    assert "[d1]" not in (lib / "Playlists" / "DelA.m3u").read_text()
    # Rueckgaengig: Datei zurueck, Titel wieder da (lokal)
    r = logged_in.post(f"/tracks/{t1}/restore", headers={"HX-Request": "true"})
    assert "Wiederhergestellt" in r.text and "trash-done" not in r.text
    t = db.one("SELECT * FROM tracks WHERE id=?", (t1,))
    assert t["status"] == "ok" and t["lokal"] == 1 and (lib / t["file"]).exists()
    # Auswahl loeschen: Hinweis + ausgegraute Zeilen out-of-band
    r = logged_in.post("/songs/delete", data={"ids": [str(t2), str(t3)]}, headers={"HX-Request": "true"})
    assert "2 Titel gelöscht" in r.text and "Papierkorb" in r.text and r.text.count('hx-swap-oob="true"') == 2 and f'id="song-{t3}"' in r.text
    # schon geloescht: Warnung statt Fehler
    r = logged_in.post(f"/tracks/{t2}/delete", headers={"HX-Request": "true"})
    assert "Nur vorhandene Titel" in r.text
    assert "Keine Titel ausgewählt" in logged_in.post("/songs/delete", headers={"HX-Request": "true"}).text


def test_delete_ignores_older_trash_rows(logged_in, lib, monkeypatch):
    """Review 2026-12-06: "Rueckgaengig" gehoert nur zum Papierkorb-Eintrag dieses Loeschens, nie zur alten Datei eines
    Upgrades desselben Titels. Auswahl loeschen frischt Navidrome einmal auf, nicht je Titel."""
    from saugstube import manage
    a = _pl("DelB")
    t1, t2, t3 = _track(a, "DelB", "b1"), _track(a, "DelB", "b2"), _track(a, "DelB", "b3")
    # frueheres Upgrade: alte Datei im Papierkorb, die aktuelle Datei fehlt schon
    db.ex("INSERT INTO trash(track_id,orig_path,trash_path,reason,deleted,purge_after) VALUES(?,?,?,?,?,?)",
          (t1, "Playlists/DelB/alt.mp3", ".trash/x/alt.mp3", "ersetzt durch Release", db.now_iso(), db.now_iso()))
    (lib / "Playlists" / "DelB" / "X - Y [b1].flac").unlink()
    r = logged_in.post(f"/tracks/{t1}/delete", headers={"HX-Request": "true"})
    assert "trash-done" in r.text and "Datei bleibt bzw. fehlte" in r.text and f"/tracks/{t1}/restore" not in r.text
    r = logged_in.post(f"/tracks/{t1}/restore", headers={"HX-Request": "true"})
    assert "Nicht mehr im Papierkorb" in r.text
    calls = []
    monkeypatch.setattr(manage, "_after_change", lambda: calls.append(1))
    r = logged_in.post("/songs/delete", data={"ids": [str(t2), str(t3)]}, headers={"HX-Request": "true"})
    assert "2 Titel gelöscht, 2 Dateien" in r.text and calls == [1]


async def test_review_rename_and_move_keep_upgrades_and_foreign_m3u(lib, monkeypatch):
    """Review 2026-12-24: fremde .m3u beim Umbenennen nicht ueberschreiben; Papierkorb zeigt danach in den neuen Ordner;
    offene Upgrade-Vorschlaege gehen beim Verschieben mit; Playlist entfernen schliesst sie."""
    a, b = _pl("RvA"), _pl("RvB")
    tid = _track(a, "RvA", "r1")
    tid2 = _track(a, "RvA", "r2")
    (lib / "Playlists" / "Handarbeit.m3u").write_text("#EXTM3U\n")
    with pytest.raises(manage.UserError):
        await manage.rename_playlist(a, "Handarbeit")
    assert (lib / "Playlists" / "Handarbeit.m3u").read_text() == "#EXTM3U\n"
    db.ex("""INSERT INTO trash(track_id,orig_path,trash_path,deleted,purge_after) VALUES(?,'Playlists/RvA/alt.flac','.trash/alt.flac',?,?)""",
          (tid2, db.now_iso(), db.now_iso()))
    await manage.rename_playlist(a, "RvNeu")
    assert db.one("SELECT orig_path FROM trash WHERE track_id=?", (tid2,))["orig_path"] == "Playlists/RvNeu/alt.flac"
    uid = db.ex("INSERT INTO upgrades(track_id,release,status,created) VALUES(?,'R FLAC','downloading',?)", (tid, db.now_iso()))
    dl = db.ex("INSERT INTO downloads(nzo_id,kind,title,status,track_id,created,updated) VALUES('nzo_rvm','upgrade','R','downloading',?,?,?)",
               (tid, db.now_iso(), db.now_iso()))
    res = await manage.edit_track(tid, "Y", "X", b)
    assert db.one("SELECT track_id FROM upgrades WHERE id=?", (uid,))["track_id"] == res["id"]
    assert db.one("SELECT track_id FROM downloads WHERE id=?", (dl,))["track_id"] == res["id"]
    db.ex("UPDATE downloads SET status='done' WHERE id=?", (dl,))
    from saugstube import services
    deleted = []

    async def sab_delete(nzo, history=True, del_files=False):
        deleted.append(nzo)
    monkeypatch.setattr(services, "sab_delete", sab_delete)
    did = db.ex("INSERT INTO downloads(nzo_id,kind,title,status,created,updated) VALUES('nzo_rv','upgrade','R','downloading',?,?)",
                (db.now_iso(), db.now_iso()))
    db.ex("UPDATE upgrades SET download_id=? WHERE id=?", (did, uid))
    await manage.delete_playlist(b)
    assert db.one("SELECT status FROM downloads WHERE id=?", (did,))["status"] == "cancelled" and "nzo_rv" in deleted


async def test_review_rename_moves_pending_marks(lib):
    a = _pl("NmA")
    tid = _track(a, "NmA", "n1")
    db.ex("INSERT INTO nd_marks(track_id,from_file,to_file,starred,created,deadline) VALUES(?,'alt','Playlists/NmA/X - Y [n1].flac',1,?,?)",
          (tid, db.now_iso(), db.now_iso()))
    await manage.rename_playlist(a, "NmB")
    assert db.one("SELECT to_file FROM nd_marks WHERE track_id=?", (tid,))["to_file"] == "Playlists/NmB/X - Y [n1].flac"
