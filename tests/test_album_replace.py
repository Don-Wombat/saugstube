"""Review 2026-12-24: Upgrade aus einem anderen Release desselben Albums (V0 liegt schon da, 320 kommt) ersetzt die Datei
an derselben Stelle, statt still die alte zu behalten; Rueckgaengig bringt die alte zurueck. Ohne ffmpeg: die Dateien sind
FLAC-Inhalte mit Endung .mp3 (wird kopiert, nicht gewandelt), die Qualitaet kommt aus einer Tabelle je Dateiinhalt."""
import pytest

from test_phase3 import tagged_flac
from test_phase4 import env  # noqa: F401 - Fixture
from saugstube import albums, db, library, upgrades
from saugstube.config import settings

ARTIST = "Ersatz Band"


@pytest.fixture
def qual(monkeypatch):
    table = {}
    real = library.info

    def info(p):
        try:
            return table.get(p.read_bytes(), None) or real(p)
        except OSError:
            return None, None
    monkeypatch.setattr(library, "info", info)
    return table


def _rel(name, seconds, kbps, qual):
    src = settings.media_dir / "downloads" / "complete" / "saugstube" / name
    f = tagged_flac(src / "01.flac", "Das Lied", 1, artist=ARTIST, album="Platte", seconds=seconds)
    mp3 = f.with_suffix(".mp3")
    f.rename(mp3)
    qual[mp3.read_bytes()] = ("mp3", kbps)
    return src


def test_import_ersetzt_nur_bei_besserer_stufe(env, qual):  # noqa: F811
    v0 = albums.import_release(_rel("Ersatz-Platte-V0", 200, 245, qual))
    dest = v0.tracks[0].dest
    assert dest.exists() and not v0.replaced
    v0_bytes = dest.read_bytes()
    r320 = albums.import_release(_rel("Ersatz-Platte-320", 201, 320, qual))
    key = library.rel(dest)
    assert key in r320.replaced and library.info(dest) == ("mp3", 320)
    tr = db.one("SELECT * FROM trash WHERE trash_path=?", (r320.replaced[key],))
    assert tr and tr["orig_path"] == key and library.absolute(tr["trash_path"]).read_bytes() == v0_bytes
    again = albums.import_release(_rel("Ersatz-Platte-V0b", 202, 245, qual))   # schlechter: 320 bleibt
    assert not again.replaced and library.info(dest) == ("mp3", 320)


async def test_upgrade_an_derselben_stelle_und_rueckgaengig(env, qual, monkeypatch):  # noqa: F811
    monkeypatch.setattr(upgrades, "take_along_bg", lambda *a, **kw: None)
    v0 = albums.import_release(_rel("Ersatz-Platte-V0", 200, 245, qual))
    old = library.rel(v0.tracks[0].dest)
    pid = db.ex("INSERT INTO playlists(name,url,created) VALUES('ErsPl','https://soundcloud.com/e/likes',?)", (db.now_iso(),))
    (settings.playlists_dir / "ErsPl").mkdir(parents=True, exist_ok=True)
    tid = db.ex("""INSERT INTO tracks(playlist_id,source,source_id,title,artist,duration,status,file,format,bitrate,via,lokal,added,updated)
                   VALUES(?,'usenet','usenet:x','Das Lied',?,200,'ok',?,'mp3',245,'usenet',1,?,?)""", (pid, ARTIST, old, db.now_iso(), db.now_iso()))
    src = _rel("Ersatz-Platte-320", 201, 320, qual)
    did = db.ex("INSERT INTO downloads(nzo_id,kind,title,size,status,track_id,created,updated) VALUES('nzo_e','upgrade','Ersatz-Platte-320',1e8,'done',?,?,?)",
                (tid, db.now_iso(), db.now_iso()))
    uid = db.ex("""INSERT INTO upgrades(track_id,download_id,release,fmt,level,status,staged,file,created)
                   VALUES(?,?,'Ersatz-Platte-320','MP3 320',3,'ready',?,?,?)""", (tid, did, str(src), str(src / "01.mp3"), db.now_iso()))
    await upgrades.replace(uid)
    t = db.one("SELECT * FROM tracks WHERE id=?", (tid,))
    assert t["file"] == old and library.info(settings.music_dir / old) == ("mp3", 320) and t["bitrate"] == 320
    u = db.one("SELECT * FROM upgrades WHERE id=?", (uid,))
    assert u["status"] == "replaced" and u["trash_id"] and upgrades.can_undo(u)
    await upgrades.undo(uid)
    assert library.info(settings.music_dir / old) == ("mp3", 245)
    assert db.one("SELECT bitrate FROM tracks WHERE id=?", (tid,))["bitrate"] == 245
    tr = db.one("SELECT * FROM trash WHERE orig_path=? AND track_id=? AND reason LIKE 'Upgrade rückgängig%' AND restored IS NULL", (old, tid))
    assert tr and library.info(library.absolute(tr["trash_path"])) == ("mp3", 320)   # die 320er liegt im Papierkorb, nichts ueberschrieben
