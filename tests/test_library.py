import mutagen
import pytest

from helpers import make_flac
from saugstube import db, library, quality
from saugstube.config import settings


@pytest.fixture
def music(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "music_dir", tmp_path / "music")
    (tmp_path / "music" / "Playlists").mkdir(parents=True)
    return tmp_path / "music"


def test_id_from_name():
    assert library.id_from_name("A - B [-_t7YnKZOUc].opus") == "-_t7YnKZOUc"
    assert library.id_from_name("A - B [x] (Remix) [123456].m4a") == "123456"
    assert library.id_from_name("ohne id.opus") is None


def test_retag_and_info(music):
    f = make_flac(music / "Playlists" / "Techno" / "A - B [abc].flac")
    t = mutagen.File(f)
    t["date"] = "2021-01-01"
    t["album"] = "Upload"
    t.save()
    assert library.retag(f, "Techno") is True
    assert library.retag(f, "Techno") is False          # zweiter Lauf aendert nichts
    t = mutagen.File(f)
    assert t["album"] == ["Techno"] and t["albumartist"] == ["Various Artists"] and "date" not in t
    assert library.info(f)[0] == "flac"


def test_m3u_relative_paths(music):
    tracks = [{"file": "Playlists/Techno/A - B [1].opus", "artist": "A", "title": "B", "duration": 200.4},
              {"file": "Albums/K/Album (2020)/01 - C.opus", "artist": "K", "title": "C", "duration": None},
              {"file": None, "artist": "x", "title": "fehlt", "duration": 1}]
    text = library.m3u_text(tracks, music / "Playlists")
    assert text.splitlines() == ["#EXTM3U", "#EXTINF:200,A - B", "Techno/A - B [1].opus",
                                 "#EXTINF:-1,K - C", "../Albums/K/Album (2020)/01 - C.opus"]
    assert library.write_m3u("Techno", tracks) is True
    assert library.write_m3u("Techno", tracks) is False   # unveraendert: nicht neu schreiben (Navidrome muss nichts tun)
    assert not list((music / "Playlists").glob(".*.tmp"))


def test_trash_restore_purge(music):
    f = make_flac(music / "Playlists" / "Techno" / "Weg [w1].flac")
    dest = library.to_trash("Playlists/Techno/Weg [w1].flac", "Test")
    assert not f.exists() and dest.startswith("Playlists/.trash/")
    assert (music / dest).exists() and (music / "Playlists" / ".trash" / ".ndignore").exists()
    tid = db.one("SELECT id FROM trash WHERE trash_path=?", (dest,))["id"]
    assert library.restore(tid) == "Playlists/Techno/Weg [w1].flac" and f.exists()
    dest = library.to_trash("Playlists/Techno/Weg [w1].flac", "Test")
    db.ex("UPDATE trash SET purge_after='2000-01-01T00:00:00Z' WHERE trash_path=?", (dest,))
    assert library.purge_trash() >= 1
    assert not (music / dest).exists()


def test_absolute_rejects_escape(music):
    with pytest.raises(ValueError):
        library.absolute("../../etc/passwd")


def test_fix_swapped(music):
    f = make_flac(music / "Playlists" / "Chill" / "x.flac")
    t = mutagen.File(f, easy=True)
    t["artist"], t["title"] = ["What I've Done"], ["Linkin Park"]
    t.save()
    assert library.fix_swapped(f, "Linkin Park") is True
    assert library.tags(f) == ("Linkin Park", "What I've Done")
    assert library.fix_swapped(f, "Linkin Park") is False        # richtig herum: nichts tun
    assert library.fix_swapped(f, "LinkinParkVEVO") is False
    t = mutagen.File(f, easy=True)
    t["artist"], t["title"] = ["Song"], ["Kanal"]
    t.save()
    assert library.fix_swapped(f, "Kanal - Topic") is True


def test_lossless_containers_count_as_flac(music):
    """WAV/AIFF/WavPack/APE: verlustfrei (sonst verwirft der Upgrade-Abgleich sie als "nicht besser als jetzt")."""
    import wave
    f = music / "x.wav"
    with wave.open(str(f), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(44100)
        w.writeframes(b"\0" * 44100 * 4)
    fmt, br = library.info(f)
    assert fmt == "wav" and quality.level(fmt, br) == 4
    for fmt in ("aiff", "wavpack", "ape"):
        assert quality.level(fmt, 900) == 4


def test_find_audio_skips_only_real_samples(tmp_path):
    from saugstube import albums
    for name in ("01 - Sample in a Jar.flac", "02 - Free Sample.flac", "grp-artist-album-sample.flac", "Sample/01.flac"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(b"x")
    assert [p.name for p in albums.find_audio(tmp_path)] == ["01 - Sample in a Jar.flac", "02 - Free Sample.flac"]
