import asyncio

from saugstube.proxy import TrustedProxy


def _call(mw, peer, path="/", headers=()):
    seen, sent = {}, []

    async def app(scope, receive, send):
        seen.update(scope)

    async def send(msg):
        sent.append(msg)

    mw.app = app
    scope = {"type": "http", "path": path, "client": (peer, 1234), "headers": [(k.encode(), v.encode()) for k, v in headers], "scheme": "http"}
    asyncio.run(mw(scope, None, send))
    status = next((m["status"] for m in sent if m["type"] == "http.response.start"), None)
    return seen, status


def test_trusted_proxy_sets_client_and_scheme():
    mw = TrustedProxy(None, "10.0.0.0/8")
    seen, _ = _call(mw, "10.1.2.3", headers=[("x-forwarded-for", "6.6.6.6, 203.0.113.7"), ("x-forwarded-proto", "https")])
    assert seen["client"][0] == "203.0.113.7" and seen["scheme"] == "https"


def test_direct_access_blocked_except_healthz():
    mw = TrustedProxy(None, "10.0.0.0/8")
    _, status = _call(mw, "172.18.0.9", "/")
    assert status == 403
    seen, status = _call(mw, "172.18.0.9", "/healthz", headers=[("x-forwarded-for", "1.1.1.1")])
    assert status is None and seen["client"][0] == "172.18.0.9"
    assert all(k != b"x-forwarded-for" for k, _ in seen["headers"])


def test_direct_mode_without_trusted_proxies():
    """TRUSTED_PROXIES empty: every client may connect, but forwarded headers are ignored."""
    mw = TrustedProxy(None, "")
    seen, status = _call(mw, "10.1.2.3", headers=[("x-forwarded-for", "6.6.6.6"), ("x-forwarded-proto", "https")])
    assert status is None and seen["client"][0] == "10.1.2.3" and seen["scheme"] == "http"
    assert not any(k == b"x-forwarded-for" for k, _ in seen["headers"])


def test_auth_header_only_from_trusted_proxy():
    """AUTH_HEADER (forward auth) survives only on requests from the proxy; everybody else loses it."""
    mw = TrustedProxy(None, "10.0.0.0/8", auth_header="Remote-User")
    seen, _ = _call(mw, "10.1.2.3", headers=[("remote-user", "carla")])
    assert seen["saug.proxied"] and (b"remote-user", b"carla") in seen["headers"]
    seen, status = _call(mw, "172.18.0.9", "/healthz", headers=[("remote-user", "mallory")])
    assert status is None and not seen.get("saug.proxied") and all(k != b"remote-user" for k, _ in seen["headers"])
    mw = TrustedProxy(None, "", auth_header="Remote-User")   # direct mode: header never trusted
    seen, _ = _call(mw, "10.1.2.3", headers=[("remote-user", "carla")])
    assert not seen.get("saug.proxied") and all(k != b"remote-user" for k, _ in seen["headers"])


def test_forward_auth_login(client, monkeypatch):
    """With AUTH_HEADER the proxy's header signs in without a password; without it the login page stays."""
    from saugstube.config import settings
    monkeypatch.setattr(settings, "auth_header", "Remote-User")
    r = client.get("/system", headers={"Remote-User": "carla"}, follow_redirects=False)
    assert r.status_code == 200
    r = client.get("/system", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
