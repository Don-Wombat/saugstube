"""Sync von Anfang bis Ende mit gefaelschtem yt-dlp (kein Netz): Laden, Ersatz, Aufraeumen, .m3u, .nsp-Ablosung, Notbremse."""
from pathlib import Path

import pytest

from helpers import make_flac
from saugstube import db, scheduler, sync, ytdlp
from saugstube.config import settings


class FakeYtdlp:
    def __init__(self):
        self.entries = []
        self.broken = {}           # url -> Fehlertext
        self.search_results = []
        self.downloads = []

    async def list_top(self, url):
        if not self.entries:
            raise ytdlp.YtdlpError("Liste leer oder nicht abrufbar: keine Einträge")
        return list(self.entries), 0

    async def download(self, url, dest, album):
        self.downloads.append(url)
        if url in self.broken:
            return ytdlp.Download(False, error=self.broken[url])
        vid = url.rsplit("=", 1)[-1].rsplit("/", 1)[-1]
        f = make_flac(Path(dest) / f"Artist - Titel {vid} [{vid}].flac")
        return ytdlp.Download(True, str(f), vid)

    async def metadata(self, url):
        return "Artist", "Titel", 120.0

    async def search(self, q, n=10):
        return self.search_results


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "music_dir", tmp_path / "music")
    (tmp_path / "music" / "Playlists").mkdir(parents=True)
    fake = FakeYtdlp()
    for name in ("list_top", "download", "metadata", "search"):
        monkeypatch.setattr(ytdlp, name, getattr(fake, name))

    async def no_ytdlp(update=False):
        return "test"
    monkeypatch.setattr(sync.tools, "ensure_ytdlp", no_ytdlp)
    monkeypatch.setattr(sync.services.navidrome, "user", "")   # kein Navidrome im Test
    return fake, tmp_path / "music"


def E(i, src="youtube", dur=120.0):
    url = f"https://www.youtube.com/watch?v={i}" if src == "youtube" else f"https://soundcloud.com/a/{i}"
    return ytdlp.Entry(i, url, f"Titel {i}", "Artist", dur, src)


def _pl(name):
    db.ex("INSERT INTO playlists(name,url,created) VALUES(?,?,?) ON CONFLICT(name) DO NOTHING", (name, "https://x/" + name, db.now_iso()))
    return db.one("SELECT * FROM playlists WHERE name=?", (name,))


async def test_sync_full_cycle(env):
    fake, music = env
    pl = _pl("S1")
    (music / "Playlists" / "S1.nsp").write_text("{}")
    fake.entries = [E("a1"), E("-b2"), E("c3")]
    fake.broken = {"https://www.youtube.com/watch?v=c3": "DRM-geschützt (SoundCloud Go+/Label)"}
    fake.search_results = [{"id": "ers1", "duration": 121, "title": "Artist - Titel c3", "channel": "Artist - Topic"}]
    st = await sync.sync_playlist(pl, scheduler.Ctx("sync"))
    assert st["new"] == 2 and st["failed"] == 1 and st["ersatz"] == 1 and st["changed"]
    rows = {r["source_id"]: r for r in db.q("SELECT * FROM tracks WHERE playlist_id=?", (pl["id"],))}
    assert rows["c3"]["via"] == "ersatz" and rows["c3"]["alt_id"] == "ers1" and rows["c3"]["status"] == "ok"
    assert rows["-b2"]["format"] == "flac"
    m3u = (music / "Playlists" / "S1.m3u").read_text().splitlines()
    assert [ln for ln in m3u if not ln.startswith("#")] == ["S1/Artist - Titel a1 [a1].flac", "S1/Artist - Titel -b2 [-b2].flac",
                                                           "S1/Artist - Titel ers1 [ers1].flac"]
    assert not (music / "Playlists" / "S1.nsp").exists() and "S1.nsp" in db.kv_get("nd_cleanup")

    # Zweiter Lauf: nichts Neues, keine Downloads
    fake.downloads.clear()
    pl = db.one("SELECT * FROM playlists WHERE id=?", (pl["id"],))
    st = await sync.sync_playlist(pl, scheduler.Ctx("sync"))
    assert fake.downloads == [] and st["new"] == 0 and not st["changed"]

    # Titel aus der Playlist entfernt -> Papierkorb; lokal markierte bleiben
    db.ex("UPDATE tracks SET lokal=1 WHERE playlist_id=? AND source_id='a1'", (pl["id"],))
    fake.entries = [E("c3")]
    st = await sync.sync_playlist(pl, scheduler.Ctx("sync"))
    assert st["removed"] == 1
    assert not (music / "Playlists" / "S1" / "Artist - Titel -b2 [-b2].flac").exists()
    assert (music / "Playlists" / "S1" / "Artist - Titel a1 [a1].flac").exists()
    assert db.one("SELECT COUNT(*) n FROM trash WHERE orig_path LIKE 'Playlists/S1/%'")["n"] == 1

    # Wieder in der Playlist -> wird neu geladen
    fake.entries = [E("-b2"), E("c3")]
    st = await sync.sync_playlist(pl, scheduler.Ctx("sync"))
    assert st["new"] == 1


async def test_no_fallback_hit_waits(env):
    fake, music = env
    pl = _pl("S2")
    fake.entries = [E("x1")]
    fake.broken = {"https://www.youtube.com/watch?v=x1": "privat"}
    fake.search_results = [{"id": "zu-lang", "duration": 400, "title": "Artist - Titel x1", "channel": "Artist"}]
    await sync.sync_playlist(pl, scheduler.Ctx("sync"))
    t = db.one("SELECT * FROM tracks WHERE playlist_id=?", (pl["id"],))
    assert t["status"] == "missing" and t["next_try"] and "kein passender Treffer" in t["reason"] and t["reason"].startswith("privat")
    fake.downloads.clear()
    await sync.sync_playlist(db.one("SELECT * FROM playlists WHERE id=?", (pl["id"],)), scheduler.Ctx("sync"))
    assert fake.downloads == []    # weder Original noch Ersatz erneut versucht (next_try in der Zukunft)


async def test_list_error_and_shrink_guard(env):
    fake, music = env
    pl = _pl("S3")
    fake.entries = []
    st = await sync.sync_playlist(pl, scheduler.Ctx("sync"))
    assert st["error"] and db.one("SELECT last_error FROM playlists WHERE id=?", (pl["id"],))["last_error"]
    fake.entries = [E(f"t{i}") for i in range(30)]
    await sync.sync_playlist(db.one("SELECT * FROM playlists WHERE id=?", (pl["id"],)), scheduler.Ctx("sync"))
    fake.entries = [E("t0")]
    st = await sync.sync_playlist(db.one("SELECT * FROM playlists WHERE id=?", (pl["id"],)), scheduler.Ctx("sync"))
    assert st["removed"] == 0
    assert db.one("SELECT COUNT(*) n FROM tracks WHERE playlist_id=? AND status='ok'", (pl["id"],))["n"] == 30


async def test_shrink_guard_haelt_ueber_mehrere_laeufe(env):
    """Review 2026-12-24: zwei kurze Laeufe hintereinander raeumen nicht auf (Massstab bleibt), erst nach Uebernahme."""
    fake, music = env
    pl = _pl("S4")
    get = lambda: db.one("SELECT * FROM playlists WHERE id=?", (pl["id"],))
    fake.entries = [E(f"u{i}") for i in range(30)]
    await sync.sync_playlist(get(), scheduler.Ctx("sync"))
    fake.entries = [E(f"u{i}") for i in range(5)]
    n0 = (db.recent_events(1) or [{"id": 0}])[0]["id"]
    for _ in range(2):
        st = await sync.sync_playlist(get(), scheduler.Ctx("sync"))
        assert st["removed"] == 0 and get()["entries"] == 30
    assert sync.shrink_hold(pl["id"])["n"] == 5
    warn = [e for e in db.q("SELECT text FROM events WHERE id>?", (n0,)) if "Aufräumen ausgesetzt" in e["text"]]
    assert len(warn) == 1   # Ereignis nur beim ersten Mal
    sync.shrink_accept(pl["id"])
    assert get()["entries"] == 5 and sync.shrink_hold(pl["id"]) is None
    st = await sync.sync_playlist(get(), scheduler.Ctx("sync"))
    assert st["removed"] == 25
    assert db.one("SELECT COUNT(*) n FROM tracks WHERE playlist_id=? AND status='ok'", (pl["id"],))["n"] == 5


async def test_shrink_guard_normaler_lauf_hebt_auf(env):
    fake, music = env
    pl = _pl("S5")
    get = lambda: db.one("SELECT * FROM playlists WHERE id=?", (pl["id"],))
    fake.entries = [E(f"v{i}") for i in range(30)]
    await sync.sync_playlist(get(), scheduler.Ctx("sync"))
    fake.entries = [E("v0")]
    await sync.sync_playlist(get(), scheduler.Ctx("sync"))
    assert sync.shrink_hold(pl["id"])
    fake.entries = [E(f"v{i}") for i in range(29)]   # Konto wieder da, ein Titel echt entfernt
    st = await sync.sync_playlist(get(), scheduler.Ctx("sync"))
    assert st["removed"] == 1 and sync.shrink_hold(pl["id"]) is None and get()["entries"] == 29
    with pytest.raises(ValueError):
        sync.shrink_accept(pl["id"])


async def test_review_deleted_stays_deleted(env):
    """Von Hand entfernter Quell-Titel faellt kurz aus der Quelle und kommt zurueck: kein Neu-Download."""
    fake, music = env
    pl = _pl("Keep")
    fake.entries = [E("k1"), E("k2")]
    await sync.sync_playlist(pl, scheduler.Ctx("sync"))
    db.ex("UPDATE tracks SET status='deleted', file=NULL WHERE source_id='k1'")
    fake.entries = [E("k2")]
    await sync.sync_playlist(db.one("SELECT * FROM playlists WHERE id=?", (pl["id"],)), scheduler.Ctx("sync"))
    fake.entries = [E("k1"), E("k2")]
    fake.downloads.clear()
    await sync.sync_playlist(db.one("SELECT * FROM playlists WHERE id=?", (pl["id"],)), scheduler.Ctx("sync"))
    assert fake.downloads == [] and db.one("SELECT status FROM tracks WHERE source_id='k1'")["status"] == "deleted"


async def test_partial_list_keeps_tracks(env, monkeypatch):
    """yt-dlp endete mit Fehler (Teilantwort): fehlende Titel nicht als entfernt werten, nichts in den Papierkorb."""
    fake, music = env
    pl = _pl("S4")
    fake.entries = [E("p1"), E("p2"), E("p3")]
    await sync.sync_playlist(pl, scheduler.Ctx("sync"))

    async def partial(url):
        out = ytdlp.Entries([E("p1"), E("p2")])
        out.partial = "HTTP Error 502"
        return out, 0
    monkeypatch.setattr(ytdlp, "list_top", partial)
    st = await sync.sync_playlist(db.one("SELECT * FROM playlists WHERE id=?", (pl["id"],)), scheduler.Ctx("sync"))
    assert st["removed"] == 0
    assert db.one("SELECT COUNT(*) n FROM tracks WHERE playlist_id=? AND status='ok'", (pl["id"],))["n"] == 3
