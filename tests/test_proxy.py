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
