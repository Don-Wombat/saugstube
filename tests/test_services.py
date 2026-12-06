import hashlib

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
