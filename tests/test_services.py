import hashlib
import pytest

from saugstube import db, services


def test_navidrome_token_params():
    nd = services.Navidrome("http://nd:4533", "saug", "geheim")
    p = nd._params(id="1")
    assert p["t"] == hashlib.md5(("geheim" + p["s"]).encode()).hexdigest() and "p" not in p and p["id"] == "1"


async def test_check_all_records_and_reports_changes(monkeypatch):
    async def ok():
        return "Version 1"

    async def bad():
        raise services.ServiceError("API-Key falsch (401)")
    monkeypatch.setattr(services, "CHECKS", {"Navidrome": ok, "Prowlarr": bad})
    monkeypatch.setattr(services.settings, "prowlarr_api_key", "x")
    db.kv_set("connections", {})
    r = await services.check_all()
    assert r["Navidrome"]["ok"] and not r["Prowlarr"]["ok"]
    assert db.kv_get("connections")["Prowlarr"]["detail"] == "API-Key falsch (401)"
    n = len(db.recent_events(100))
    await services.check_all()                     # unveraendert: kein neues Ereignis
    assert len(db.recent_events(100)) == n


def _arr_fake(monkeypatch, clients, indexers=()):
    from saugstube import arr

    async def call(self, method, path, **kw):
        return {"system/status": {"version": "7.0"}, "tag": [{"id": 3, "label": "stream"}, {"id": 4, "label": "4k"}],
                "downloadclient": list(clients), "indexer": list(indexers)}[path]
    monkeypatch.setattr(arr.Arr, "call", call)
    monkeypatch.setattr(services.settings, "radarr_api_key", "r")


def _client(name, tags, host="sabnzbd", cid=1, enable=True):
    return {"id": cid, "name": name, "enable": enable, "tags": tags, "fields": [{"name": "host", "value": host}, {"name": "apiKey", "value": "x"}]}


async def test_altmount_ohne_tag_warnt(monkeypatch):
    """AltMount-Client ohne Tag "stream" laedt alles; die Pruefung meldet es als Warnung."""
    _arr_fake(monkeypatch, [_client("SABnzbd", []), _client("AltMount", [], host="altmount", cid=2)],
              [{"name": "SceneNZB", "downloadClientId": 2}, {"name": "Andere", "downloadClientId": 0}])
    r = await services._check_arr("movie")
    assert r["detail"] == "Radarr 7.0"
    assert "„AltMount“ ohne Tag „stream“" in r["warn"] and "Indexer „SceneNZB“" in r["warn"] and "Andere" not in r["warn"]


async def test_altmount_falscher_tag_und_aus(monkeypatch):
    _arr_fake(monkeypatch, [_client("Stream", [4], host="altmount", cid=2)])
    assert "hat Tag 4k statt „stream“" in (await services._check_arr("movie"))["warn"]
    _arr_fake(monkeypatch, [_client("Stream", [], host="altmount", cid=2, enable=False)])
    assert await services._check_arr("movie") == "Radarr 7.0"   # abgeschaltet: laedt nichts


async def test_altmount_weiterer_tag_warnt(monkeypatch):
    """Review Nr. 14: [stream, 4k] laedt auch Titel, die nur 4k tragen."""
    _arr_fake(monkeypatch, [_client("AltMount", [3, 4], host="altmount", cid=2)])
    assert "neben „stream“ auch Tag 4k" in (await services._check_arr("movie"))["warn"]


async def test_altmount_geloeschter_tag_und_abgeschalteter_client(monkeypatch):
    _arr_fake(monkeypatch, [_client("AltMount", [9], host="altmount", cid=2)])   # Tag 9 gibt es nicht mehr
    assert "hat Tag #9 statt „stream“" in (await services._check_arr("movie"))["warn"]
    _arr_fake(monkeypatch, [_client("AltMount", [], host="altmount", cid=2, enable=False)], [{"name": "SceneNZB", "downloadClientId": 2}])
    assert await services._check_arr("movie") == "Radarr 7.0"   # abgeschaltet: auch der feste Indexer laedt nichts


async def test_altmount_mit_tag_ok(monkeypatch):
    _arr_fake(monkeypatch, [_client("SABnzbd", []), _client("AltMount", [3], host="altmount", cid=2)])
    assert await services._check_arr("movie") == "Radarr 7.0"


async def test_warnung_in_pruefung_ereignis_und_anzeige(monkeypatch):
    from saugstube import main
    state = {"warn": "Download-Client „AltMount“ ohne Tag „stream“: lädt alles über AltMount"}

    async def radarr():
        return {"detail": "Radarr 7.0", "warn": state["warn"]} if state["warn"] else "Radarr 7.0"
    monkeypatch.setattr(services, "CHECKS", {"Radarr": radarr})
    monkeypatch.setattr(services.settings, "radarr_api_key", "r")
    db.kv_set("connections", {"Radarr": {"ok": True, "detail": "Radarr 7.0"}})
    top = lambda: db.recent_events(1)[0]["id"] if db.recent_events(1) else 0
    n = top()
    r = await services.check_all()
    assert r["Radarr"]["ok"] and r["Radarr"]["warn"]
    ev = db.recent_events(1)
    assert top() == n + 1 and "ohne Tag" in ev[0]["text"] and ev[0]["level"] == "warn"
    conn = next(c for c in main._connections() if c["name"] == "Radarr")
    assert conn["kind"] == "warn" and "ohne Tag" in conn["text"]
    await services.check_all()                     # unveraendert: kein neues Ereignis
    assert top() == n + 1
    state["warn"] = ""
    await services.check_all()                     # behoben: Ereignis "wieder in Ordnung"
    assert "wieder in Ordnung" in db.recent_events(1)[0]["text"]
    assert next(c for c in main._connections() if c["name"] == "Radarr")["kind"] == "ok"


async def test_warnung_beim_ersten_lauf_als_ereignis(monkeypatch):
    """Schon beim ersten Lauf (oder nach einem Ausfall) falsch eingerichtet: nicht nur "erreichbar", auch die Warnung melden."""
    _arr_fake(monkeypatch, [_client("AltMount", [], host="altmount", cid=2)])
    monkeypatch.setattr(services, "CHECKS", {"Radarr": lambda: services._check_arr("movie")})
    for before in ({}, {"Radarr": {"ok": False, "detail": "nicht erreichbar"}}):
        db.kv_set("connections", before)
        await services.check_all()
        ev = db.recent_events(2)
        assert "ohne Tag" in ev[0]["text"] and ev[0]["level"] == "warn" and ev[1]["text"] == "Radarr: erreichbar"


async def test_zuordnung_nicht_pruefbar_behaelt_warnung(monkeypatch):
    """Scheitert nur der Tag-Abruf, gibt es keine falsche Entwarnung und danach keine doppelte Warnung."""
    from saugstube import arr
    _arr_fake(monkeypatch, [_client("AltMount", [], host="altmount", cid=2)])
    monkeypatch.setattr(services, "CHECKS", {"Radarr": lambda: services._check_arr("movie")})
    db.kv_set("connections", {})
    warn = (await services.check_all())["Radarr"]["warn"]
    top = db.recent_events(1)[0]["id"]

    async def broken(self, label):
        raise arr.ArrError("Radarr nicht erreichbar (ReadTimeout)")
    with monkeypatch.context() as m:
        m.setattr(arr.Arr, "stream_problems", broken)
        assert (await services.check_all())["Radarr"]["warn"] == warn
    await services.check_all()
    assert db.recent_events(1)[0]["id"] == top
    db.kv_set("connections", {})                   # ohne Vorwissen: erreichbar, keine Warnung
    monkeypatch.setattr(arr.Arr, "stream_problems", broken)
    assert not (await services.check_all())["Radarr"].get("warn")


def test_http_error_without_url_secrets():
    import httpx
    from saugstube import services
    r = httpx.Response(500, request=httpx.Request("GET", "http://sab/api?apikey=GEHEIM"))
    with pytest.raises(services.ServiceError) as e:
        services._check_status(r, "SABnzbd")
    assert "GEHEIM" not in str(e.value) and "500" in str(e.value)


async def test_altmount_eigener_und_leerer_stream_tag(monkeypatch):
    """STREAM_TAG gilt auch fuer die Pruefung; leer schaltet das Streamen ab und damit die Warnung."""
    _arr_fake(monkeypatch, [_client("AltMount", [3], host="altmount", cid=2)])
    monkeypatch.setattr(services.settings, "stream_tag", "4k")
    assert "hat Tag stream statt „4k“" in (await services._check_arr("movie"))["warn"]
    monkeypatch.setattr(services.settings, "stream_tag", "")
    assert await services._check_arr("movie") == "Radarr 7.0"
