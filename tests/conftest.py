"""Testumgebung: Importpfad, Wegwerf-Daten, kein Hintergrunddienst, TestClient gilt als Reverse Proxy."""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
_tmp = Path(tempfile.mkdtemp(prefix="saugstube-test-"))
os.environ["TZ"] = "Europe/Berlin"   # tests expect German local time
os.environ.setdefault("DATA_DIR", str(_tmp))
os.environ.setdefault("SAUGSTUBE_DB", str(_tmp / "test.db"))
os.environ.setdefault("YTDLP_VENV", str(_tmp / "venv"))
os.environ.setdefault("MUSIC_DIR", str(_tmp / "music"))
os.environ.setdefault("SAUGSTUBE_BACKGROUND", "0")
os.environ.setdefault("TRUSTED_PROXIES", "testclient")
os.environ.setdefault("SAUGSTUBE_USERNAME", "carla")
os.environ.setdefault("SAUGSTUBE_PASSWORD", "richtig-langes-testpasswort")
os.environ.setdefault("LANGUAGE", "de")   # Tests pruefen die deutschen Quelltexte; Englisch: tests/test_i18n.py

import pytest  # noqa: E402


@pytest.fixture
def client():
    from fastapi.testclient import TestClient
    from saugstube import main
    main._throttle._fails.clear()
    main._global_throttle._fails.clear()
    with TestClient(main.app, base_url="https://testserver") as c:
        yield c


@pytest.fixture
def logged_in(client):
    r = client.post("/login", data={"username": "carla", "password": "richtig-langes-testpasswort", "next": "/"}, follow_redirects=False)
    assert r.status_code == 303
    return client


@pytest.fixture(autouse=True)
def no_musicbrainz(monkeypatch):
    """Kein Netz in Tests: der Album-Rueckfall des Upgrade-Scans fragt sonst MusicBrainz."""
    from saugstube import musicbrainz

    async def none(artist, title, limit=3, also_artist=""):
        return []
    none.real = musicbrainz.albums_for   # fuer Tests von musicbrainz selbst (mit gefaelschtem HTTP-Client)
    monkeypatch.setattr(musicbrainz, "albums_for", none)
    from saugstube import upgrades
    monkeypatch.setattr(upgrades, "SEARCH_PAUSE", 0)
    # Eine Sofort-Wiederholung (retry_track) im Hintergrund kann das Testende ueberleben und hielte die Sperre dann fuer immer
    import asyncio
    monkeypatch.setattr(upgrades, "_search_lock", asyncio.Lock())
    # Indexer-Zustand (Abfragelimit/pausiert) nicht bei Prowlarr erfragen; Tests dafuer setzen ihn selbst
    from saugstube import services

    async def unknown():
        return None
    unknown.real = services.prowlarr_blocked
    monkeypatch.setattr(services, "prowlarr_blocked", unknown)
