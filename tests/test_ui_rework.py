"""UI-Rework (docs/UI-REWORK.md): Ereignisse statt Polling, Zeitangaben im Browser, Navigation in drei Bereichen."""
import asyncio

import pytest


def _sub(*topics):
    from saugstube import events
    s = events.Sub(set(topics))
    events.SUBS.add(s)
    return s


@pytest.fixture
def bus():
    from saugstube import events
    events.SUBS.clear()
    for t in events.TOPICS.values():
        t.last, t.at = None, 0.0
    yield events
    events.SUBS.clear()


def test_watcher_reports_only_changes(logged_in, bus):
    from saugstube import db
    s = _sub("jobs")
    assert asyncio.run(bus.check(now=1000)) == []                 # erster Takt: nur Grundstand
    assert asyncio.run(bus.check(now=1002)) == []                 # sqlite-Zeilen ergeben denselben Fingerabdruck
    db.ex("UPDATE jobs SET message='neu', progress=0.5 WHERE name='sync'")
    assert asyncio.run(bus.check(now=1004)) == ["jobs"]
    assert s.queue.get_nowait() == "jobs"
    assert asyncio.run(bus.check(now=1006)) == []


def test_watcher_only_checks_watched_topics(logged_in, bus):
    from saugstube import db
    _sub("downloads")
    asyncio.run(bus.check(now=2000))
    db.ex("UPDATE jobs SET message='anders' WHERE name='sync'")
    assert asyncio.run(bus.check(now=2002)) == []                 # niemand zeigt "jobs": nicht abgefragt


def test_slow_topics_are_throttled(logged_in, bus, monkeypatch):
    calls = []
    monkeypatch.setitem(bus.TOPICS, "probe", bus.Topic("probe", lambda: calls.append(1) or len(calls), every=5.0))
    _sub("probe")
    for t in (100, 101, 102, 103, 104, 105.5):
        asyncio.run(bus.check(now=t))
    assert len(calls) == 2


def test_failing_topic_does_not_stop_others(logged_in, bus, monkeypatch):
    def boom():
        raise RuntimeError("Radarr weg")
    monkeypatch.setitem(bus.TOPICS, "boom", bus.Topic("boom", boom))
    _sub("boom", "jobs")
    asyncio.run(bus.check(now=10))
    assert asyncio.run(bus.check(now=12)) == []


def test_publish_reaches_only_subscribers(bus):
    a, b = _sub("jobs"), _sub("upgrades")
    bus.publish("jobs")
    assert a.queue.get_nowait() == "jobs" and b.queue.empty()


def test_events_stream(logged_in, bus, monkeypatch):
    """SSE-Antwort: ohne Pufferung hinter NPM, nennt das Thema; schliesst nach LIFETIME (EventSource verbindet neu)."""
    monkeypatch.setattr(bus, "LIFETIME", 0.3)
    monkeypatch.setattr(bus, "HEARTBEAT", 0.1)
    r = logged_in.get("/events?t=jobs,unbekannt")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream") and r.headers["x-accel-buffering"] == "no"
    assert r.text.startswith("retry: 3000") and ": ping" in r.text
    assert not bus.SUBS                                            # Verbindung abgemeldet


def test_events_need_login(client):
    r = client.get("/events?t=jobs", headers={"HX-Request": "true"})
    assert r.status_code == 401


def test_no_polling_triggers_left(logged_in):
    for url in ("/", "/upgrades", "/add", "/logs", "/system", "/video"):
        r = logged_in.get(url)
        assert r.status_code == 200, url
        assert "every " not in r.text.split("<main>", 1)[1], url    # kein hx-trigger "every Ns" mehr


def test_relative_times_are_time_elements():
    from saugstube.web import f_ago
    html = str(f_ago("2026-11-08T10:00:00Z"))
    assert html.startswith('<time class="ago" datetime="2026-11-08T10:00:00Z" data-ts="2026-11-08T10:00:00Z">')
    assert "data-since" in str(f_ago("2026-11-08T10:00:00Z", since=True))
    assert f_ago(None) == "–"


def test_navigation_sections(logged_in):
    r = logged_in.get("/upgrades")
    tabs = r.text.split('aria-label="Hauptnavigation"', 1)[1].split("</nav>", 1)[0]
    assert tabs.count("<a ") == 5 and ">Musik<" in tabs and ">Entdecken<" in tabs and ">Usenet<" in tabs and ">System<" in tabs   # Usenet seit 2026-11-18, Entdecken seit 0.16.0
    sub = r.text.split('class="subnav"', 1)[1].split("</nav>", 1)[0]
    assert 'href="/upgrades" aria-current="page"' in sub and 'href="/playlists"' in sub
    r = logged_in.get("/logs")
    sub = r.text.split('class="subnav"', 1)[1].split("</nav>", 1)[0]
    assert 'href="/logs" aria-current="page"' in sub and 'href="/system"' in sub
    tabs = logged_in.get("/uebersicht").text.split('aria-label="Hauptnavigation"', 1)[1].split("</nav>", 1)[0]
    assert tabs.index(">Entdecken<") < tabs.index(">Musik<")          # Entdecken vorn (Startseite seit 2026-12-05)


def test_system_page(logged_in):
    r = logged_in.get("/system")
    assert r.status_code == 200
    assert "Verbindungen" in r.text and 'id="jobs"' in r.text and "Navidrome" in r.text


def test_hold_lists_and_optimistic_buttons(logged_in):
    r = logged_in.get("/_downloads", headers={"HX-Request": "true"})
    assert 'id="dl-list" data-hold=' in r.text and 'data-hint-for="dl-list"' in r.text


def test_logs_refresh_button_and_live_toggle(logged_in):
    r = logged_in.get("/logs")
    assert 'data-live-for="log-list"' in r.text and "Aktualisieren" in r.text
    assert 'hx-get="/_logs?src=saugstube&amp;art=programm&amp;level=" hx-target="#log-list"' in r.text
    p = logged_in.get("/_logs?src=saugstube", headers={"HX-Request": "true"})
    assert p.text.startswith('<div id="log-list"') and "Stand " in p.text


def test_duplicate_delete_keeps_layout(logged_in, monkeypatch):
    """Ruhige Seite: nach dem Entfernen bleiben Gruppe und Zeile an ihrem Platz, die Rueckmeldung steht in der Zeile."""
    from saugstube import extra_pages, manage
    groups = [[{"id": 7, "level": 2, "artist": "A", "title": "T", "playlist": "P1", "qlabel": "aac", "source_id": "x"},
               {"id": 9, "level": 4, "artist": "A", "title": "T", "playlist": "P2", "qlabel": "flac", "source_id": "y"}],
              [{"id": 11, "level": 1, "artist": "B", "title": "U", "playlist": "P1", "qlabel": "opus", "source_id": "z"},
               {"id": 12, "level": 1, "artist": "B", "title": "U", "playlist": "P3", "qlabel": "opus", "source_id": "w"}]]
    state = {"dups": groups}
    monkeypatch.setattr(extra_pages, "_ctx", lambda **kw: {"dups": state["dups"], "dup_at": "2026-11-08T10:00:00Z", "dup_job": None})

    async def fake_delete(tid):
        state["dups"] = groups[1:]
        return "ok"
    monkeypatch.setattr(manage, "delete_track", fake_delete)
    r = logged_in.post("/duplicates/7/delete", headers={"HX-Request": "true"})
    t = r.text
    assert 'id="dups" data-morph' in t and 'data-hold=' in t
    assert 'id="dupg-7" data-anchor class="gone"' in t                  # Gruppe bleibt stehen, ausgegraut
    assert "entfernt · 14 Tage im Papierkorb" in t and 'id="dupt-7"' in t
    assert t.index('id="dupg-7"') < t.index('id="dupg-11"')             # Reihenfolge unverändert
    assert 'hx-post="/duplicates/12/delete"' in t and 'hx-post="/duplicates/9/delete"' not in t
    assert 'class="flash' not in t                                       # kein Hinweis oben, der alles verschiebt
