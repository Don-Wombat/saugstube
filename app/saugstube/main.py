"""Saugstube: Weboberflaeche und Hintergrunddienst (FastAPI + Jinja + HTMX, SQLite)."""
import asyncio
import logging
import os
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote, urlparse

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from . import add, auth, demo, i18n, lidarr, prefs, usenet, catalog, db, discover, downloads, events, extra_pages, extras, pages, upgrade_pages, upgrades, video, logs, proxy, scheduler, services, setup_page, sync, tools, updates  # noqa: F401 - services/sync registrieren ihre Aufgaben
from .i18n import tr
from .web import APP_VERSION, ASSET_VERSION, render, tpl
from .config import settings

# Neue Dateien fuer alle lesbar (Navidrome, Lidarr); Docker vererbt sonst ggf. 007 (im dind gesehen: 770)
os.umask(0o022)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("saugstube.main")
BASE = Path(__file__).resolve().parent
_tasks: list[asyncio.Task] = []
_image_tools: list[dict] = []


@asynccontextmanager
async def lifespan(app: FastAPI):
    if settings.demo:
        demo.configure()
    db.conn()
    prefs.apply()   # values from System › Settings over .env
    db.prune()
    upgrades.recover()
    downloads.recover()
    if settings.auth_header and not settings.trusted_proxies:
        log.warning("AUTH_HEADER is ignored: set TRUSTED_PROXIES to the proxy that sends it (anybody could fake the header otherwise).")
    if not settings.auth_enabled:
        log.warning("AUTH_DISABLED is set: the web UI has no login. Only do this behind an authenticating proxy.")
    elif settings.forward_auth:
        log.info("Forward auth: requests from %s with header %s need no password.", settings.trusted_proxies, settings.auth_header)
    elif not settings.auth_configured:
        log.warning("No SAUGSTUBE_PASSWORD or SAUGSTUBE_PASSWORD_HASH set: the web UI stays locked until you set one.")
    _image_tools[:] = await asyncio.to_thread(tools.image_tools)
    if settings.background:
        scheduler.start(_tasks)
        _tasks.append(asyncio.create_task(upgrades.drop_other_acts()))   # Altbestand an Karaoke/Cover-Vorschlaegen abraeumen
        _tasks.append(asyncio.create_task(upgrades.drop_low_fingerprint()))   # wartende Vorschlaege mit anderer Aufnahme
    if settings.demo:
        await demo.start()
    db.event("start", tr("Saugstube {0} gestartet", APP_VERSION))
    yield
    for t in _tasks:
        t.cancel()
    await asyncio.gather(*_tasks, return_exceptions=True)
    _tasks.clear()


app = FastAPI(title="saugstube", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


# --- Schutz: CSRF, Sicherheits-Header -----------------------------------------------
@app.middleware("http")
async def same_origin_only(request: Request, call_next):
    """Zustandsaendernde Anfragen nur von dieser Seite selbst (Sec-Fetch-Site/Origin), wie beim Watchdog."""
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        site = request.headers.get("sec-fetch-site")
        origin = request.headers.get("origin")
        host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
        if (site and site not in ("same-origin", "none")) or (origin and urlparse(origin).netloc != host):
            return PlainTextResponse(tr("Fremde Herkunft abgelehnt (CSRF-Schutz)"), status_code=403)
    return await call_next(request)


@app.middleware("http")
async def demo_guard(request: Request, call_next):
    """Demo mode: look at everything, change nothing (HTTP 409; saugstube.js shows a hint)."""
    if settings.demo and request.method not in ("GET", "HEAD", "OPTIONS") and request.url.path not in demo.ALLOWED_POST:
        return PlainTextResponse(tr("Demo: Änderungen sind abgeschaltet."), status_code=409, headers={"X-Saug-Demo": "1"})
    if settings.demo and (request.url.path.startswith("/entdecken/hoerprobe/") or request.url.path == "/add/hoerprobe"):
        return PlainTextResponse(tr("Demo: Änderungen sind abgeschaltet."), status_code=404, headers={"X-Saug-Demo": "1"})
    return await call_next(request)


# --- Login (username + password) -------------------------------------------------------
SESSION_COOKIE = "saugstube_session"
_OPEN_PATHS = {"/login", "/lang", "/healthz", "/favicon.ico", "/manifest.webmanifest"}
_throttle = auth.LoginThrottle()
_global_throttle = auth.LoginThrottle(free=30)  # Notbremse gegen verteilte Versuche (und Scrypt-Last)


def _login_wait(ip: str) -> int:
    """Die globale Notbremse trifft nur Adressen, die selbst schon falsch geraten haben (sonst sperrt einer alle aus)."""
    wait = _throttle.retry_after(ip)
    if _throttle.failures(ip):
        wait = max(wait, _global_throttle.retry_after("*"))
    return wait


def _session_secret() -> str:
    sec = settings.session_secret or db.kv_get("session_secret")
    if not sec:
        sec = secrets.token_urlsafe(32)
        db.kv_set("session_secret", sec)
    return sec


def _session_bind() -> str:
    return auth.session_key(settings.username, settings.password_hash)


def forward_user(request: Request) -> str:
    """User name from the forward-auth header (AUTH_HEADER), only for requests through the trusted proxy."""
    if not settings.forward_auth or not request.scope.get("saug.proxied"):
        return ""
    return request.headers.get(settings.auth_header, "").strip()[:128]


def _logged_in(request: Request) -> bool:
    if forward_user(request):
        return True
    if not settings.auth_configured:
        return False
    tok = request.cookies.get(SESSION_COOKIE)
    return bool(tok) and auth.check_token(tok, _session_secret(), _session_bind())


def _client_ip(request: Request) -> str:
    """proxy.TrustedProxy setzt die Adresse aus X-Forwarded-For, aber nur fuer Anfragen vom NPM."""
    return request.client.host if request.client else "?"


@app.middleware("http")
async def security_headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    if not request.url.path.startswith("/static/"):
        resp.headers.setdefault("Cache-Control", "no-store")
    return resp


@app.middleware("http")
async def timing(request: Request, call_next):
    """Dauer jeder Anfrage als Server-Timing-Header; langsame (> 1 s) ins Log, um Ursachen zu finden statt zu raten."""
    t0 = time.perf_counter()
    resp = await call_next(request)
    ms = (time.perf_counter() - t0) * 1000
    resp.headers["Server-Timing"] = f"app;dur={ms:.0f}"
    if ms > 1000:
        log.warning("Langsame Anfrage: %s %s %.0f ms", request.method, request.url.path, ms)
    return resp


@app.middleware("http")
async def language(request: Request, call_next):
    """Language of this request (cookie, Accept-Language, LANGUAGE); texts in tr()/_() follow it."""
    token = i18n.set_current(i18n.pick(request.cookies.get(i18n.COOKIE), request.headers.get("accept-language")))
    try:
        return await call_next(request)
    finally:
        i18n.reset(token)


@app.middleware("http")
async def auth_gate(request: Request, call_next):
    path = request.url.path
    # /api/* prueft sein eigenes Bearer-Token (extra_pages.api_allowed), nie die Sitzung
    if not settings.auth_enabled or path in _OPEN_PATHS or path.startswith("/static/") or path.startswith("/api/") or _logged_in(request):
        return await call_next(request)
    if request.headers.get("hx-request"):
        return PlainTextResponse(tr("Anmeldung erforderlich"), status_code=401, headers={"HX-Redirect": "/login"})
    if request.method != "GET":
        return PlainTextResponse(tr("Anmeldung erforderlich"), status_code=401)
    nxt = quote(path + (f"?{request.url.query}" if request.url.query else ""), safe="/?=&")
    return RedirectResponse(f"/login?next={nxt}", status_code=303)


def _login_page(request: Request, nxt: str, error: str = "", status: int = 200, username: str = ""):
    return tpl.TemplateResponse(request, "login.html", {"bare": True, "next": nxt, "error": error, "path": "/login", "username": username,
                                                        "setup": not settings.auth_configured}, status_code=status)


@app.get("/login", response_class=HTMLResponse)
async def login_form(request: Request):
    nxt = auth.safe_next(request.query_params.get("next"))
    if not settings.auth_enabled or _logged_in(request):
        return RedirectResponse(nxt, status_code=303)
    return _login_page(request, nxt)


_login_lock = asyncio.Lock()


@app.post("/login")
async def login_submit(request: Request):
    form = await request.form()
    nxt = auth.safe_next(str(form.get("next", "/")))
    ip = _client_ip(request)
    username = str(form.get("username", ""))[:64]
    if not settings.auth_configured:
        return _login_page(request, nxt, "", 503, username)
    # Pruefen, Passwort rechnen und Fehlschlag zaehlen in einem Zug: sonst sahen parallel abgeschickte Versuche alle noch
    # keine Sperre (gezaehlt wurde erst nach dem langsamen scrypt), und die Grenze galt nicht
    async with _login_lock:
        wait = _login_wait(ip)
        if wait:
            return _login_page(request, nxt, tr("Zu viele Versuche. Bitte in {0} s erneut versuchen.", wait), 429, username)
        ok = await asyncio.to_thread(auth.verify_login, username, str(form.get("password", "")), settings.username, settings.password_hash)
        if not ok:
            _throttle.record_failure(ip)
            _global_throttle.record_failure("*")
    if not ok:
        db.event("login_failed", tr("Fehlgeschlagene Anmeldung von {0}", ip, lang=i18n.default_lang()), "warn")
        await asyncio.sleep(0.5)
        return _login_page(request, nxt, tr("Benutzername oder Passwort falsch."), 401, username)
    _throttle.record_success(ip)
    resp = RedirectResponse(nxt, status_code=303)
    resp.set_cookie(SESSION_COOKIE, auth.make_token(_session_secret(), _session_bind()), max_age=auth.SESSION_MAX_AGE,
                    httponly=True, samesite="lax", secure=request.url.scheme == "https", path="/")
    return resp


@app.post("/lang")
async def set_language(request: Request):
    """Language switcher (header, mobile menu, login page): remembered for a year in a cookie."""
    form = await request.form()
    lang = str(form.get("lang", ""))
    resp = RedirectResponse(auth.safe_next(str(form.get("next", "/"))), status_code=303)
    if lang in i18n.LANGS:
        resp.set_cookie(i18n.COOKIE, lang, max_age=365 * 24 * 3600, httponly=False, samesite="lax",
                        secure=request.url.scheme == "https", path="/")
    return resp


@app.post("/logout")
async def logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
app.include_router(pages.router)
app.include_router(add.router)
app.include_router(upgrade_pages.router)
app.include_router(extra_pages.router)
app.include_router(video.router)
app.include_router(discover.router)
app.include_router(logs.router)
app.include_router(usenet.router)
app.include_router(events.router)
app.include_router(setup_page.router)
app.include_router(prefs.router)
logs.install()


# --- Seiten -------------------------------------------------------------------------
JOB_ORDER = ["sync", "upgrade-scan", "duplikate", "verbindungen", "ytdlp-update", "papierkorb"]


def visible_jobs() -> list[dict]:
    """Aufgaben fuer die Karte."""
    jobs = sorted(scheduler.state(), key=lambda j: JOB_ORDER.index(j["name"]) if j["name"] in JOB_ORDER else 99)
    return [j for j in jobs if not j["hidden"]]


def _connections() -> list[dict]:
    checked = db.kv_get("connections") or {}
    out = []
    for c in settings.connections():
        r = checked.get(c["name"])
        if not c["ok"]:
            out.append({**c, "kind": "unknown", "text": tr("fehlt"), "tip": tr("fehlt in .env: {0}", c["need"])})
        elif r is None:
            out.append({**c, "kind": "wait", "text": tr("wird geprüft"), "tip": ""})
        else:
            # bei einem Problem gleich den Grund zeigen (z. B. "Kategorie saugstube fehlt"), nicht nur "Fehler"
            if r["ok"] and r.get("warn"):   # erreichbar, aber falsch eingerichtet (AltMount-Zuordnung)
                out.append({**c, "kind": "warn", "text": r["warn"], "tip": f"{r['detail']} · {r['warn']}"})
                continue
            out.append({**c, "kind": "ok" if r["ok"] else "down", "text": tr("erreichbar") if r["ok"] else r["detail"], "tip": r["detail"]})
    return out


async def _overview_ctx() -> dict:
    movies, series = await asyncio.gather(video.summary("movie"), video.summary("series"))
    jobs = visible_jobs()
    problems = [j for j in jobs if j.get("status") == "error"]
    missing_tools = [t["name"] for t in _image_tools if not t["ok"]]
    conns = _connections()
    return {"jobs": jobs, "problems": problems, "image_tools": _image_tools, "missing_tools": missing_tools,
            "ytdlp": db.kv_get("ytdlp_version"), "connections": conns, "conn_bad": [c["name"] for c in conns if c["kind"] == "down"],
            "conn_warn": [c for c in conns if c["kind"] == "warn"],
            "playlists": catalog.playlists(), "dist": catalog.distribution(), "nums": catalog.numbers(),
            "storage": catalog.storage_bytes(), "events": db.recent_events(12),
            "movies": movies, "series": series}


@app.get("/")
async def start(request: Request):
    """Startseite ist Entdecken; die Uebersicht liegt unter System.
    HTMX-Anfragen auf "/" kommen von Uebersichts-Tabs aus der Zeit davor (hx-get="/" hx-select="#overview"): die bekommen
    weiter die Uebersicht, sonst fiele #overview beim naechsten Nachladen leer aus."""
    if request.headers.get("HX-Request"):
        return await overview(request)
    return RedirectResponse("/entdecken", status_code=302)


@app.get("/uebersicht", response_class=HTMLResponse)
async def overview(request: Request):
    return render(request, "index.html", **await _overview_ctx())


def _job_state(name: str) -> dict | None:
    return next((j for j in scheduler.state() if j["name"] == name), None)


@app.get("/_jobs", response_class=HTMLResponse)
async def jobs_partial(request: Request):
    """HTMX: Aufgaben-Karte (Ereignis "jobs"). Die Uebersicht frischt sich ueber das Ereignis "overview" selbst auf."""
    return render(request, "_jobs.html", jobs=visible_jobs())


@app.post("/jobs/{name}/run")
async def job_run(request: Request, name: str):
    if name not in scheduler.JOBS:
        return PlainTextResponse("Unbekannte Aufgabe", status_code=404)
    started = scheduler.trigger(name)
    await asyncio.sleep(0.05)   # Lauf beginnen lassen, damit die Karte schon "laeuft" zeigt
    if request.query_params.get("mini"):   # Knopf ausserhalb der Aufgaben-Karte: kurze Rueckmeldung an seiner Stelle
        return render(request, "_add_done.html", ok=started, text=tr("gestartet") if started else tr("läuft schon"))
    return await _job_answer(request, name, tr("gestartet") if started else (tr("läuft schon") if scheduler.is_running(name) else tr("nicht gestartet")))


@app.post("/jobs/{name}/cancel")
async def job_cancel(request: Request, name: str):
    if name not in scheduler.JOBS:
        return PlainTextResponse("Unbekannte Aufgabe", status_code=404)
    stopped = scheduler.cancel(name)
    await asyncio.sleep(0.05)
    return await _job_answer(request, name, tr("abgebrochen") if stopped else tr("lief nicht"))


async def _job_answer(request: Request, just: str = "", note: str = ""):
    """Antwort mit Rueckmeldung an der Zeile der Aufgabe (Hervorhebung + kurzer Text)."""
    if request.headers.get("hx-request"):
        return render(request, "_jobs.html", jobs=visible_jobs(), just=just, note=note)
    return RedirectResponse("/system", status_code=303)


@app.get("/system", response_class=HTMLResponse)
async def system_page(request: Request):
    """Bereich System: Aufgaben, Verbindungen, Werkzeuge, Ereignisse (UI-Rework 3.4)."""
    conns = _connections()
    checked = (db.kv_get("connections") or {}).get("_checked")
    return render(request, "system.html", jobs=visible_jobs(), connections=conns, checked=checked, image_tools=_image_tools,
                  update=updates.available(),
                  ytdlp=db.kv_get("ytdlp_version"), events=db.recent_events(50))


@app.get("/healthz")
async def healthz():
    db.one("SELECT 1")
    return {"ok": True, "version": APP_VERSION}


@app.get("/manifest.webmanifest", include_in_schema=False)
async def manifest():
    """Web-App (Chrome/Android "Installieren"): eigenes Fenster ohne URL-Leiste (display standalone, wie beim Watchdog).
    Ohne Anmeldung erreichbar (der Browser holt es ohne Cookies); es enthaelt nur Name, Farben und Icons."""
    return JSONResponse({"name": "Saugstube", "short_name": "Saugstube", "id": "/", "start_url": "/", "scope": "/", "display": "standalone",
                         "background_color": "#080b11", "theme_color": "#080b11", "orientation": "any",
                         "icons": [{"src": f"/static/icon-{n}.png", "sizes": f"{n}x{n}", "type": "image/png", "purpose": "any"} for n in (192, 512)]},
                        media_type="application/manifest+json")


@app.get("/favicon.ico")
async def favicon():
    return RedirectResponse(f"/static/favicon.svg?v={ASSET_VERSION}", status_code=301)


app.add_middleware(proxy.TrustedProxy, trusted=settings.trusted_proxies, auth_header=settings.auth_header)
