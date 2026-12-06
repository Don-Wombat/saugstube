import json

from saugstube import ytdlp


def test_reason():
    assert "DRM" in ytdlp.reason("ERROR: [soundcloud] 123: This video is DRM protected")
    assert ytdlp.reason("ERROR: [youtube] x: Private video. Sign in") == "privat"
    assert "Cookies" in ytdlp.reason("ERROR: Sign in to confirm your age")
    assert ytdlp.reason("ERROR: [youtube] x: This video is not available") == "nicht verfügbar (Sperre)"
    assert ytdlp.reason("ERROR: etwas Neues") == "ERROR: etwas Neues"


async def test_list_top_drops_sets_and_builds_urls(monkeypatch):
    data = {"entries": [
        {"id": "1", "url": "https://soundcloud.com/a/track", "title": "T1", "uploader": "A", "duration": 100},
        {"id": "2", "url": "https://soundcloud.com/a/sets/tekk", "title": "Set"},
        None,
        {"id": "3", "url": "https://soundcloud.com/b/x", "title": "T3", "duration": None},
    ]}

    async def fake(*args, timeout=0):
        return 0, json.dumps(data), ""
    monkeypatch.setattr(ytdlp, "call", fake)
    entries, nested = await ytdlp.list_top("https://soundcloud.com/me/likes")
    assert [e.id for e in entries] == ["1", "3"] and nested == 1
    assert entries[0].source == "soundcloud" and entries[0].artist == "A" and entries[1].duration is None

    data = {"entries": [{"id": "-abc", "url": "-abc", "title": "X", "channel": "Künstler - Topic", "duration": 200}]}
    entries, _ = await ytdlp.list_top("https://www.youtube.com/playlist?list=PL1")
    assert entries[0].url == "https://www.youtube.com/watch?v=-abc" and entries[0].artist == "Künstler"


async def test_list_top_empty_raises(monkeypatch):
    async def fake(*args, timeout=0):
        return 1, "", "ERROR: HTTP Error 404"
    monkeypatch.setattr(ytdlp, "call", fake)
    try:
        await ytdlp.list_top("https://soundcloud.com/me/likes")
    except ytdlp.YtdlpError as e:
        assert "404" in str(e)
    else:
        raise AssertionError("YtdlpError erwartet")


def test_pick_candidates():
    res = [
        {"id": "live", "duration": 240, "title": "Soft Cell - Tainted Love (Live)", "channel": "BBC"},
        {"id": "long", "duration": 400, "title": "Soft Cell - Tainted Love", "channel": "x"},
        {"id": "other", "duration": 241, "title": "Something else entirely", "channel": "y"},
        {"id": "fan", "duration": 243, "title": "Soft Cell - Tainted Love (Lyrics)", "channel": "Fan"},
        {"id": "topic", "duration": 239, "title": "Tainted Love", "channel": "Soft Cell - Topic"},
        {"id": "orig", "duration": 240, "title": "Tainted Love", "channel": "Soft Cell"},
    ]
    assert ytdlp.pick_candidates("Soft Cell", "Tainted Love (Official Video)", 240, res, orig_id="orig") == ["topic", "fan"]
    # Original selbst ist eine Live-Fassung: dann ist live erlaubt
    assert "live" in ytdlp.pick_candidates("Soft Cell", "Tainted Love (Live)", 240, res)


def test_query_and_literal():
    assert ytdlp.query_for("Milky Chance", "Milky Chance - Stolen Dance") == "Milky Chance - Stolen Dance"
    assert ytdlp.query_for("Wheatus", "Teenage Dirtbag") == "Wheatus Teenage Dirtbag"
    assert ytdlp._literal("Chill (alt) 100%") == "%(_saug_none|Chill alt 100)s"
