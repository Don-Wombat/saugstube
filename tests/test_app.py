def test_healthz_open(client):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json()["ok"] is True


def test_redirects_to_login(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login?next=/"
    r = client.get("/_jobs", headers={"HX-Request": "true"})
    assert r.status_code == 401 and r.headers["HX-Redirect"] == "/login"
    assert client.post("/jobs/ytdlp-update/run").status_code == 401


def test_login_wrong_then_right(client):
    r = client.post("/login", data={"username": "carla", "password": "falsch", "next": "/"})
    assert r.status_code == 401 and "Benutzername oder Passwort falsch" in r.text and 'value="carla"' in r.text
    r = client.post("/login", data={"username": "jemand", "password": "richtig-langes-testpasswort", "next": "/"})
    assert r.status_code == 401                                   # richtiges Passwort, falscher Benutzer
    r = client.post("/login", data={"username": "Carla ", "password": "richtig-langes-testpasswort", "next": "//evil.example"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "secure" in cookie and "samesite=lax" in cookie


def test_login_throttled(client):
    for _ in range(5):
        client.post("/login", data={"username": "carla", "password": "falsch"})
    r = client.post("/login", data={"username": "carla", "password": "richtig-langes-testpasswort"})
    assert r.status_code == 429


def test_locked_without_password(client, monkeypatch):
    """Oeffentliche Fassung: ohne Passwort bleibt alles gesperrt, die Anmeldeseite erklaert die .env."""
    from saugstube.config import settings
    monkeypatch.setattr(settings, "password_hash", "")
    assert client.get("/", follow_redirects=False).status_code == 303
    r = client.get("/login")
    assert "SAUGSTUBE_PASSWORD" in r.text and 'name="password"' not in r.text
    assert client.post("/login", data={"username": "carla", "password": "x"}).status_code == 503
    monkeypatch.setattr(settings, "auth_disabled", True)
    assert client.get("/uebersicht").status_code == 200


def test_language_switch(client):
    r = client.post("/lang", data={"lang": "en", "next": "/login"}, follow_redirects=False)
    assert r.status_code == 303 and "lang=en" in r.headers["set-cookie"]
    client.cookies.set("lang", "en")
    r = client.get("/login")
    assert '<html lang="en"' in r.text and "Sign in" in r.text
    client.cookies.set("lang", "de")
    assert "Anmelden" in client.get("/login").text
    client.cookies.delete("lang")
    assert '<html lang="en"' in client.get("/login", headers={"Accept-Language": "en-US,en;q=0.9"}).text


def test_start_is_discover(logged_in):
    """Wunsch 2026-12-05: Entdecken ist Startseite, die Uebersicht liegt unter System."""
    r = logged_in.get("/", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/entdecken"
    sub = logged_in.get("/uebersicht").text.split('class="subnav"', 1)[1].split("</nav>", 1)[0]
    assert 'href="/uebersicht" aria-current="page"' in sub and 'href="/system"' in sub
    # Review 2026-12-06: Uebersichts-Tabs von vor dem Umzug laden per HTMX "/" nach und brauchen weiter #overview
    r = logged_in.get("/", headers={"HX-Request": "true"}, follow_redirects=False)
    assert r.status_code == 200 and 'id="overview"' in r.text


def test_overview(logged_in):
    r = logged_in.get("/uebersicht")
    assert r.status_code == 200
    assert "Übersicht" in r.text and "yt-dlp aktualisieren" in r.text
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["x-frame-options"] == "DENY"


def test_overview_mehrere_warnungen(logged_in, monkeypatch):
    from saugstube import db
    from saugstube.config import settings
    monkeypatch.setattr(settings, "radarr_api_key", "r")
    monkeypatch.setattr(settings, "sonarr_api_key", "s")
    w = {"ok": True, "detail": "x 7.0", "warn": "Download-Client „AltMount“ ohne Tag „stream“: lädt alles über AltMount"}
    db.kv_set("connections", {"Radarr": w, "Sonarr": w})
    r = logged_in.get("/uebersicht")
    assert r.status_code == 200 and r.text.count("ohne Tag „stream“") >= 2   # beide Chips
    db.kv_set("connections", {})


def test_logout(logged_in):
    r = logged_in.post("/logout", follow_redirects=False)
    assert r.status_code == 303
    logged_in.cookies.clear()
    assert logged_in.get("/", follow_redirects=False).status_code == 303


def test_csrf_cross_site_rejected(logged_in):
    r = logged_in.post("/jobs/ytdlp-update/run", headers={"Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403
    r = logged_in.post("/jobs/ytdlp-update/run", headers={"Origin": "https://evil.example"})
    assert r.status_code == 403


def test_job_endpoints_without_scheduler(logged_in):
    # Im Test laeuft kein Scheduler: Anstossen geht ins Leere, die Karte kommt trotzdem
    r = logged_in.post("/jobs/ytdlp-update/run", headers={"HX-Request": "true"})
    assert r.status_code == 200 and 'id="jobs"' in r.text
    assert logged_in.post("/jobs/gibtsnicht/run").status_code == 404


def test_static_and_favicon(client):
    assert client.get("/static/style.css").status_code == 200
    r = client.get("/static/icons.svg")
    assert r.status_code == 200 and 'id="i-music"' in r.text
    assert client.get("/favicon.ico", follow_redirects=False).status_code == 301


def test_filters():
    from saugstube import web
    assert web.f_local("2026-07-01T10:00:00Z") == "01.07. 12:00"   # Sommerzeit
    assert web.f_local("2026-01-01T10:00:00Z") == "01.01. 11:00"
    assert web.f_local(None) == "–"
    assert web.f_ago("murks") == "–"
    assert web.f_dur(207.6) == "3:27" and web.f_dur(3725) == "1:02:05" and web.f_dur(None) == "–"
    assert web.f_gb(2.5e9) == "2,5 GB" and web.f_gb(5e7) == "50 MB"


def test_webapp_manifest(client):
    """Installierte Web-App ohne URL-Leiste: Manifest mit display standalone, ohne Anmeldung abrufbar, Icons vorhanden."""
    r = client.get("/manifest.webmanifest")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/manifest+json")
    m = r.json()
    assert m["display"] == "standalone" and m["scope"] == "/" and m["start_url"] == "/"
    for i in m["icons"]:
        assert client.get(i["src"]).status_code == 200
    assert '<link rel="manifest" href="/manifest.webmanifest">' in client.get("/login").text
