"""Trust in the reverse proxy: only the configured proxy may set X-Forwarded-*.

Without this check every container in the same Docker network could talk to port 8080 directly, past the proxy's access
list, and claim any address via X-Forwarded-For (bypassing the lockout after failed logins) or "https" via X-Forwarded-Proto.

Rules (plain ASGI middleware, outermost, for HTTP and WebSocket):
  - TRUSTED_PROXIES empty (default): direct mode. Nobody is trusted, X-Forwarded-* headers are dropped, every client may connect.
  - Request from a trusted proxy (TRUSTED_PROXIES: container names, IPs or networks, comma separated; names are resolved again
    every 60 s): client address = last X-Forwarded-For entry (the proxy appends it), scheme from X-Forwarded-Proto.
  - Otherwise, with TRUSTED_PROXIES set: X-Forwarded-* headers are dropped; only DIRECT_OK (Docker healthcheck, token API) and
    localhost pass. Everything else: 403.
  - TRUSTED_PROXIES=* trusts everyone (only as an escape hatch).
  - AUTH_HEADER (forward auth, e.g. Remote-User) is kept only on requests from a trusted proxy and dropped from all others;
    scope["saug.proxied"] tells the login check that the request came through the proxy.
"""
import asyncio
import ipaddress
import logging
import time

from starlette.responses import PlainTextResponse
from starlette.websockets import WebSocketClose

from .i18n import tr

log = logging.getLogger("saugstube.proxy")
DIRECT_OK = ("/healthz", "/api")   # /api: own bearer token (SAUGSTUBE_API_TOKEN)
_FORWARDED = {b"x-forwarded-for", b"x-forwarded-proto", b"x-forwarded-host", b"x-forwarded-port", b"x-real-ip", b"forwarded"}
RESOLVE_EVERY = 60
_WARN_EVERY = 300


def _direct_ok(path: str) -> bool:
    return any(path == p or path.startswith(p + "/") for p in DIRECT_OK)


def _loopback(peer: str) -> bool:
    try:
        return ipaddress.ip_address(peer).is_loopback
    except ValueError:
        return False


class TrustedProxy:
    def __init__(self, app, trusted: str = "", auth_header: str = "") -> None:
        self.app = app
        self.drop = _FORWARDED | ({auth_header.strip().lower().encode("latin-1")} if auth_header.strip() else set())
        entries = [e.strip() for e in (trusted or "").split(",") if e.strip()]
        self.direct = not entries   # no proxy configured: accept direct clients, trust no forwarded headers
        self.any = "*" in entries
        self.nets, self.names = [], []
        for e in entries:
            if e == "*":
                continue
            try:
                self.nets.append(ipaddress.ip_network(e, strict=False))
            except ValueError:
                self.names.append(e)
        self._resolved: set[str] = set()
        self._resolved_at = 0.0
        self._warned: dict[str, float] = {}

    async def _resolve(self) -> None:
        self._resolved_at = time.monotonic()   # vorab: gleichzeitige Anfragen loesen nicht alle erneut auf
        loop = asyncio.get_running_loop()
        found: set[str] = set()
        for name in self.names:
            try:
                found |= {ai[4][0] for ai in await loop.getaddrinfo(name, None)}
            except OSError as e:
                log.warning("Trusted proxy %s cannot be resolved: %s", name, e)
        if found or not self._resolved:   # bei einem Aussetzer der Namensaufloesung die letzte bekannte Adresse behalten
            self._resolved = found

    async def trusted(self, peer: str) -> bool:
        if self.any or peer in self.names:   # exakter Name: Starlette-TestClient meldet sich als "testclient"
            return True
        try:
            ip = ipaddress.ip_address(peer)
        except ValueError:
            return False
        if any(ip in n for n in self.nets):
            return True
        if self.names and time.monotonic() - self._resolved_at > RESOLVE_EVERY:
            await self._resolve()
        return peer in self._resolved

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        peer = (scope.get("client") or ("",))[0] or ""
        headers = scope.get("headers") or []
        if not _loopback(peer) and await self.trusted(peer):   # localhost (Healthcheck) loest keine Namen auf, darf aber direkt
            scope = dict(scope)
            scope["saug.proxied"] = True
            xff = next((v.decode("latin-1") for k, v in headers if k == b"x-forwarded-for"), "")
            last = xff.split(",")[-1].strip()
            if last:
                scope["client"] = (last, 0)
            proto = next((v.decode("latin-1") for k, v in headers if k == b"x-forwarded-proto"), "").split(",")[0].strip().lower()
            if proto in ("http", "https"):
                scope["scheme"] = proto if scope["type"] == "http" else {"http": "ws", "https": "wss"}[proto]
            return await self.app(scope, receive, send)
        scope = dict(scope, headers=[(k, v) for k, v in headers if k not in self.drop])
        if self.direct or _loopback(peer) or _direct_ok(scope.get("path", "")):
            return await self.app(scope, receive, send)
        now = time.monotonic()
        if now - self._warned.get(peer, -_WARN_EVERY) >= _WARN_EVERY:
            self._warned = {k: v for k, v in self._warned.items() if now - v < _WARN_EVERY}
            self._warned[peer] = now
            log.warning("Direct access from %s to %s rejected (not through the reverse proxy)", peer, scope.get("path"))
        if scope["type"] == "websocket":
            return await WebSocketClose(code=1008)(scope, receive, send)
        return await PlainTextResponse(tr("Direktzugriff gesperrt: bitte über den Reverse Proxy öffnen."),
                                       status_code=403)(scope, receive, send)
