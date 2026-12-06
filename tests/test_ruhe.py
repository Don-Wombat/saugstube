"""Ruhe-Audit 2026-11-12: serverseitige Teile (Kacheln behalten ihren Aufbau, Erledigtes bleibt an seinem Platz).
Das Verhalten im Browser misst .audit/refresh-audit.js und .audit/click-audit.js (Playwright, siehe .audit/README.md)."""
from saugstube import db, downloads, extras
from saugstube.config import settings


def test_trash_restored_row_stays_with_state(logged_in):
    (settings.music_dir / ".trash/r").mkdir(parents=True, exist_ok=True)
    (settings.music_dir / ".trash/r/ruhe.opus").write_bytes(b"x")
    tid = db.ex("INSERT INTO trash(orig_path,trash_path,reason,deleted,purge_after) VALUES('Playlists/R/ruhe.opus','.trash/r/ruhe.opus','t',?,'2999-01-01T00:00:00Z')",
                (db.now_iso(),))
    r = logged_in.post(f"/trash/{tid}/restore", headers={"HX-Request": "true"})
    assert f'id="trash-{tid}"' in r.text and "wiederhergestellt" in r.text            # Zeile bleibt, Zustand in der Zeile
    assert any(x["id"] == tid for x in extras.trash_rows())                          # 15 min lang weiter in der Liste
    db.ex("UPDATE trash SET restored='2000-01-01T00:00:00Z' WHERE id=?", (tid,))
    assert not any(x["id"] == tid for x in extras.trash_rows())


def test_trash_purge_keeps_rows_and_button(logged_in):
    tid = db.ex("INSERT INTO trash(orig_path,trash_path,reason,deleted,purge_after) VALUES('Playlists/R/weg.opus','.trash/r/weg.opus','t',?,'2999-01-01T00:00:00Z')",
                (db.now_iso(),))
    r = logged_in.post("/trash/purge", headers={"HX-Request": "true"})
    assert f'id="trash-{tid}"' in r.text and "gelöscht" in r.text and 'hx-post="/trash/purge"' in r.text


def test_cancelled_download_stays_15_min():
    now = db.now_iso()
    did = db.ex("INSERT INTO downloads(nzo_id,kind,title,status,finished,created,updated) VALUES('ruhe1','add','R','cancelled',?,?,?)", (now, now, now))
    assert did in [d["id"] for d in downloads.active()]


def test_decided_upgrade_tile_keeps_buttons(logged_in):
    pid = db.ex("INSERT INTO playlists(name,url,created) VALUES('RuhePl','https://youtube.com/playlist?list=r',?)", (db.now_iso(),))
    t = db.ex("""INSERT INTO tracks(playlist_id,source,source_id,title,artist,status,file,format,bitrate,added,updated)
                 VALUES(?,'youtube','ruhe','T','A','ok','Playlists/RuhePl/x.opus','opus',130,?,?)""", (pid, db.now_iso(), db.now_iso()))
    uid = db.ex("INSERT INTO upgrades(track_id,release,status,created,decided) VALUES(?,'R','rejected',?,?)", (t, db.now_iso(), db.now_iso()))
    html = logged_in.get("/upgrades", headers={"HX-Request": "true"}).text
    tile = html[html.index(f'id="up-{uid}"'):]
    tile = tile[:tile.index("</li>")]
    # gleicher Aufbau wie offen: drei (gesperrte) Knoepfe, Zustand darueber
    assert tile.count("disabled") == 3 and "up-state-over" in tile and "is-state" in tile
