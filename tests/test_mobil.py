"""Handy-Layout (docs/MOBIL.md): Bausteine in base.html, Kurznamen, Benutzerfeld fuer Passwort-Manager."""


def test_mobile_navigation(logged_in):
    r = logged_in.get("/upgrades")
    assert 'href="/static/mobile.css?v=' in r.text and 'media="(max-width: 700px)"' in r.text
    nav = r.text.split('class="mnav"', 1)[1].split("</nav>", 1)[0]
    for href in ('href="/entdecken"', 'href="/songs"', 'href="/video"', 'href="/usenet"', 'href="/uebersicht"', "data-mmenu-toggle"):
        assert href in nav
    assert 'aria-current="page" class="on"' in nav.split('href="/songs"', 1)[1].split("</a>", 1)[0]   # Musik aktiv
    menu = r.text.split('id="mmenu"', 1)[1]
    assert 'href="/system"' in menu and 'href="/logs"' in menu and 'href="/upgrades" aria-current="page"' in menu
    assert 'style="--n: 4"' in r.text and '<span class="sn-short">Neu</span>' in r.text and 'class="m-title"' in r.text


def test_login_has_username_for_password_managers(client):
    r = client.get("/login")
    assert 'autocomplete="username"' in r.text and 'autocomplete="current-password"' in r.text
