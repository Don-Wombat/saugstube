"""Suche in ASCII-Schreibweise: Release-Namen im Usenet sind fast immer ASCII."""
from saugstube import upmatch


def test_ascii_name():
    assert upmatch.ascii_name("Die Ärzte Schrei nach Liebe") == "Die Aerzte Schrei nach Liebe"
    assert upmatch.ascii_name("JAŸ-Z Run This Town") == "JAY-Z Run This Town"
    assert upmatch.ascii_name("P!nk So What") == "Pink So What"
    assert upmatch.ascii_name("Ke$ha TiK ToK") == "Kesha TiK ToK"
    assert upmatch.ascii_name("Y2K bbno$ Lalala") == "Y2K bbno Lalala"           # "$" am Wortende faellt weg
    assert upmatch.ascii_name("MØ Final Song") == "MO Final Song"
    assert upmatch.ascii_name("Sigur Rós Hoppípolla") == "Sigur Ros Hoppipolla"
    assert upmatch.ascii_name("Straße") == "Strasse"
    assert upmatch.ascii_name("RABENVATER⠀ 🎤") == "RABENVATER"                  # unsichtbare Zeichen, Emoji
    assert upmatch.ascii_name("DJ Gysi， Uzy") == "DJ Gysi Uzy"                   # Vollbreiten-Komma


def test_queries_add_ascii_variant_only_when_different():
    ids = upmatch.identify("Die Ärzte", "Schrei nach Liebe", "")
    q = upmatch.queries(ids, 2)
    assert q[:2] == ["Die Ärzte Schrei nach Liebe", "Die Aerzte Schrei nach Liebe"]   # Variante direkt nach dem Original
    assert "Schrei nach Liebe" in q                                                       # limit zaehlt nur Originale
    assert upmatch.queries(upmatch.identify("P!nk", "So What", ""), 1) == ["P nk So What", "Pink So What"]
    # ohne Sonderzeichen: keine zusaetzliche Abfrage (Indexer-Limits)
    assert upmatch.queries(upmatch.identify("Milky Chance", "Stolen Dance", ""), 3) == ["Milky Chance Stolen Dance", "Stolen Dance"]
    assert upmatch.title_queries(upmatch.identify("Sigur Rós", "Hoppípolla með blóðnasir", "")) == \
        ["Hoppípolla með blóðnasir", "Hoppipolla med blodnasir"]


async def test_scan_searches_ascii_variant(monkeypatch):
    """Upgrade-Scan: liefert die Originalschreibweise nichts, kommt gleich die ASCII-Suche."""
    from saugstube import services, upgrades
    asked = []

    async def search(q, categories=None, limit=100):
        asked.append(q)
        return []
    monkeypatch.setattr(services, "prowlarr_search", search)
    t = {"id": 987654, "artist": "Die Ärzte", "title": "Schrei nach Liebe", "channel": "", "playlist_id": 1, "duration": 240}
    await upgrades.search_track(t, fallback_ok=False)
    assert asked[:2] == ["Die Ärzte Schrei nach Liebe", "Die Aerzte Schrei nach Liebe"]


def test_ascii_releases_pass_the_check():
    """Review 2026-12-05: die Treffer der ASCII-Suche fielen als "anderer Kuenstler" durch."""
    cases = [("Die Ärzte", "Schrei nach Liebe", "Die.Aerzte-Schrei.Nach.Liebe-WEB-2019-FLAC"),
             ("P!nk", "So What", "Pink-So_What-WEB-2008-FLAC"),
             ("Ke$ha", "TiK ToK", "Kesha-Tik_Tok-WEB-2009-320"),
             ("Die Ärzte", "Männer sind Schweine", "Die_Aerzte-Maenner_Sind_Schweine-WEB-1998-FLAC")]
    for artist, title, rel in cases:
        v = upmatch.evaluate({"title": rel, "categories": [3040]}, upmatch.identify(artist, title)[0])
        assert v.score is not None, (rel, v.reason)
    # Originalschreibweise geht weiter
    v = upmatch.evaluate({"title": "Die Ärzte - Schrei nach Liebe (FLAC)", "categories": [3040]},
                         upmatch.identify("Die Ärzte", "Schrei nach Liebe")[0])
    assert v.score is not None
    # anderer Kuenstler bleibt anderer Kuenstler
    v = upmatch.evaluate({"title": "Toten_Hosen-Schrei_Nach_Liebe-WEB-2019-FLAC", "categories": [3040]},
                         upmatch.identify("Die Ärzte", "Schrei nach Liebe")[0])
    assert v.score is None
