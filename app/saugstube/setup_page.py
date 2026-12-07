"""Setup page (System › Setup): checks every service, folder and security setting live and says what to change.

Each check names the concrete cause (wrong key, name not resolvable = different Docker network, wrong port, URL base,
SABnzbd folder not visible here) and the .env lines that fix it. Nothing is changed and no secret is shown.
"""
import asyncio
import os
import shutil
import socket
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from . import db
from .config import settings
from .i18n import tr
from .web import render

router = APIRouter()
TIMEOUT = httpx.Timeout(10.0, connect=5.0)


class Problem(Exception):
    def __init__(self, cause: str, fix: str = "", env: list[str] | None = None, state: str = "error") -> None:
        super().__init__(cause)
        self.cause, self.fix, self.env, self.state = cause, fix, env or [], state


def _item(key: str, name: str, used_for: str, state: str, detail: str, fix: str = "", env: list[str] | None = None) -> dict:
    return {"key": key, "name": name, "for": used_for, "state": state, "detail": detail, "fix": fix, "env": env or []}


async def _resolve(host: str) -> bool:
    if settings.demo:
        return True
    try:
        await asyncio.get_running_loop().getaddrinfo(host, None)
        return True
    except (socket.gaierror, UnicodeError):
        return False


async def _http(name: str, url_var: str, base: str, path: str, *, key_where: str = "", key_var: str = "",
                method: str = "GET", ok_codes: tuple[int, ...] = (), internet: bool = False, **kw) -> httpx.Response:
    """One request with a cause for every way it can fail."""
    u = urlparse(base)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise Problem(tr("Adresse ungültig: {0}", base), tr("Vollständige Adresse mit http:// oder https:// eintragen."),
                      [f"{url_var}=http://{name.lower()}:PORT"])
    port = u.port or (443 if u.scheme == "https" else 80)
    if not await _resolve(u.hostname):
        if internet:
            raise Problem(tr("{0} ist nicht auflösbar: der Container erreicht kein Internet oder keinen DNS-Server.", u.hostname))
        raise Problem(tr("Der Name {0} ist hier unbekannt: Saugstube und {1} hängen nicht im selben Docker-Netz.", u.hostname, name),
                      tr("Das Netz von {0} als ARR_NETWORK eintragen (docker inspect {1} zeigt es) und Saugstube neu starten, "
                         "oder die IP-Adresse des Hosts verwenden.", name, u.hostname),
                      [f"{url_var}=http://HOST-IP:{port}"])
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=False) as c:
            r = await c.request(method, base.rstrip("/") + path, **kw)
    except httpx.ConnectError:
        raise Problem(tr("{0} nimmt auf Port {1} keine Verbindung an.", u.hostname, port),
                      tr("Läuft der Container? Stimmt der Port? Im Docker-Netz gilt der Port im Container, nicht der veröffentlichte.")) from None
    except httpx.TimeoutException:
        raise Problem(tr("Keine Antwort innerhalb von 10 s."), tr("Firewall, falsche Adresse oder ein anderes Netz.")) from None
    except httpx.HTTPError as e:
        raise Problem(tr("Verbindung fehlgeschlagen ({0}).", type(e).__name__)) from None
    if r.status_code in ok_codes:
        return r
    if r.status_code in (401, 403):
        raise Problem(tr("{0} lehnt den Schlüssel ab (HTTP {1}).", name, r.status_code), key_where, [f"{key_var}=…"] if key_var else [])
    if r.status_code in (301, 302, 307, 308):
        raise Problem(tr("{0} leitet nach {1} weiter.", name, r.headers.get("location", "?")),
                      tr("Meist fehlt die URL-Basis oder https. Die Zieladresse ohne Weiterleitung eintragen."))
    if r.status_code == 404:
        guess = name.lower()
        raise Problem(tr("{0} antwortet, kennt aber den Pfad {1} nicht.", u.netloc, path.split("?")[0]),
                      tr("Läuft {0} mit einer URL-Basis (z. B. /{1}), gehört sie in die Adresse.", name, guess),
                      [f"{url_var}={base.rstrip('/')}/{guess}"])
    if r.status_code >= 400:
        raise Problem(f"HTTP {r.status_code}")
    return r


def _key_where(name: str) -> str:
    return {
        "Prowlarr": tr("Der API-Key steht in Prowlarr unter Settings › General › Security."),
        "Radarr": tr("Der API-Key steht in Radarr unter Settings › General › Security."),
        "Sonarr": tr("Der API-Key steht in Sonarr unter Settings › General › Security."),
        "Lidarr": tr("Der API-Key steht in Lidarr unter Settings › General › Security."),
        "SABnzbd": tr("Der API-Key steht in SABnzbd unter Config › General › Security."),
        "Jellyfin": tr("Einen API-Schlüssel legst du in Jellyfin unter Dashboard › API-Schlüssel an."),
        "TMDB": tr("Das „API Read Access Token“ steht auf themoviedb.org unter Einstellungen › API (kostenlos)."),
        "Plex": tr("Den Token zeigt Plex unter „XML anzeigen“ eines Eintrags (X-Plex-Token in der Adresse)."),
    }.get(name, "")


def _missing(key: str, name: str, used_for: str, env: list[str], optional: bool = True) -> dict:
    return _item(key, name, used_for, "off" if optional else "error", tr("nicht eingerichtet"), _key_where(name), env)


async def _run(key: str, name: str, used_for: str, probe) -> dict:
    try:
        state, detail = await probe()
        return _item(key, name, used_for, state, detail)
    except Problem as p:
        return _item(key, name, used_for, p.state, p.cause, p.fix, p.env)
    except (ValueError, KeyError, TypeError) as e:
        return _item(key, name, used_for, "error", tr("Unerwartete Antwort ({0}).", type(e).__name__))


# --- Services -------------------------------------------------------------------------------
def _arr_probe(name: str, url: str, url_var: str, key: str, key_var: str, roots_needed: bool = True):
    async def probe():
        h = {"X-Api-Key": key}
        api = "/api/v1" if name in ("Prowlarr", "Lidarr") else "/api/v3"
        r = await _http(name, url_var, url, f"{api}/system/status", headers=h, key_where=_key_where(name), key_var=key_var)
        version = r.json().get("version", "?")
        if roots_needed:
            roots = (await _http(name, url_var, url, f"{api}/rootfolder", headers=h)).json()
            if not roots:
                raise Problem(tr("{0} {1} erreichbar, aber ohne Root-Ordner.", name, version),
                              tr("In {0} unter Settings › Media Management einen Root-Ordner anlegen.", name), state="warn")
        if name == "Prowlarr":
            idx = [x for x in (await _http(name, url_var, url, "/api/v1/indexer", headers=h)).json()
                   if x.get("enable") and x.get("protocol") == "usenet"]
            if not idx:
                raise Problem(tr("Prowlarr {0} erreichbar, aber ohne aktiven Usenet-Indexer.", version),
                              tr("In Prowlarr unter Indexers mindestens einen Usenet-Indexer hinzufügen."), state="warn")
            return "ok", tr("{0} {1} · {2} Usenet-Indexer", name, version, len(idx))
        return "ok", f"{name} {version}"
    return probe


def _sab_folder(misc: dict, cats: list[dict]) -> str:
    """Folder SABnzbd moves finished downloads of our category into (as SABnzbd sees it)."""
    complete = str(misc.get("complete_dir") or "")
    cat = next((c for c in cats if c.get("name") == settings.sabnzbd_category), {}) or {}
    d = str(cat.get("dir") or "")
    win = "\\" in complete or ":" in complete[:3]
    P = PureWindowsPath if win else PurePosixPath
    if not d:
        return complete
    return str(P(d)) if P(d).is_absolute() else str(P(complete) / d)


def suggest_map(remote: str) -> str | None:
    """Guess SABNZBD_PATH_MAP: the longest tail of SABnzbd's folder (or of its parent, if the category folder does not exist
    yet) that exists below MEDIA_DIR here. "/downloads/complete/music" + /media/complete/music -> "/downloads:/media"."""
    win = "\\" in remote
    parts = [p for p in remote.replace("\\", "/").split("/") if p]
    media = settings.media_dir
    for tail_end in (len(parts), len(parts) - 1):
        for i in range(1, tail_end):
            if media.joinpath(*parts[i:tail_end]).is_dir():
                prefix = "\\".join(parts[:i]) if win else "/" + "/".join(parts[:i])
                return f"{prefix}:{media}"
    return None


async def _sab_probe():
    url, key, name = settings.sabnzbd_url, settings.sabnzbd_api_key, "SABnzbd"

    async def call(mode: str, **params) -> dict:
        r = await _http(name, "SABNZBD_URL", url, "/api", params={"mode": mode, "output": "json", "apikey": key, **params})
        body = r.json()
        if isinstance(body, dict) and body.get("error"):
            if "key" in str(body["error"]).lower():
                raise Problem(tr("SABnzbd lehnt den API-Key ab."), _key_where(name), ["SABNZBD_API_KEY=…"])
            raise Problem(f"SABnzbd: {body['error']}")
        return body
    version = (await call("version")).get("version", "?")
    cats = (await call("get_cats")).get("categories") or []
    cat = settings.sabnzbd_category
    if cat not in cats:
        raise Problem(tr("Kategorie {0} fehlt in SABnzbd.", cat),
                      tr("In SABnzbd unter Config › Categories die Kategorie {0} anlegen; ihr Ordner muss im Medienordner liegen.", cat),
                      [f"SABNZBD_CATEGORY={cat}"])
    conf = (await call("get_config")).get("config") or {}
    remote = _sab_folder(conf.get("misc") or {}, conf.get("categories") or [])
    if not remote:
        return "warn", tr("SABnzbd {0} · Kategorie {1} · Zielordner unbekannt", version, cat)
    local = Path(settings.sab_path(remote))
    media = settings.media_dir
    inside = local == media or str(local).startswith(str(media).rstrip("/") + "/")
    if inside and (local.is_dir() or local.parent.is_dir()):
        same = tr("gleicher Pfad") if str(local) == remote else tr("hier {0}", local)
        return "ok", tr("SABnzbd {0} · Kategorie {1} · fertige Downloads in {2} ({3})", version, cat, remote, same)
    guess = suggest_map(remote)
    if guess:
        return_env = [f"SABNZBD_PATH_MAP={guess}"]
        fix = tr("SABnzbd sieht den Medienordner unter einem anderen Pfad. Diese Zuordnung passt zu den Ordnern hier:")
    else:
        return_env = [f"SABNZBD_PATH_MAP={remote}:{media}/…"]
        fix = tr("Den Ordner, in den SABnzbd lädt, auch in Saugstube einhängen (MEDIA_PATH) und die Pfade zuordnen, "
                 "wie bei „Remote Path Mappings“ in Radarr.")
    raise Problem(tr("SABnzbd legt fertige Downloads in {0} ab, hier ({1}) gibt es diesen Ordner nicht.", remote, local), fix, return_env)


async def _navidrome_probe():
    import hashlib
    import secrets
    url, user, pw = settings.navidrome_url, settings.navidrome_user, settings.navidrome_password
    salt = secrets.token_hex(6)
    params = {"u": user, "t": hashlib.md5((pw + salt).encode()).hexdigest(), "s": salt, "v": "1.16.1", "c": "saugstube", "f": "json"}
    body = (await _http("Navidrome", "NAVIDROME_URL", url, "/rest/ping", params=params)).json().get("subsonic-response", {})
    if body.get("status") != "ok":
        err = body.get("error") or {}
        if err.get("code") == 40:
            raise Problem(tr("Navidrome kennt diesen Benutzer oder dieses Passwort nicht."),
                          tr("NAVIDROME_USER und NAVIDROME_PASSWORD eines Navidrome-Admins eintragen."), ["NAVIDROME_USER=…", "NAVIDROME_PASSWORD=…"])
        raise Problem(f"Navidrome: {err.get('message') or tr('Fehler')}")
    version = body.get("serverVersion") or "?"
    u = (await _http("Navidrome", "NAVIDROME_URL", url, "/rest/getUser", params={**params, "username": user})).json()
    if not ((u.get("subsonic-response") or {}).get("user") or {}).get("adminRole"):
        raise Problem(tr("Navidrome {0}: {1} ist kein Admin (Scan und Playlist-Pflege brauchen Admin-Rechte).", version, user),
                      tr("Den Benutzer in Navidrome zum Admin machen oder einen Admin eintragen."), state="warn")
    return "ok", tr("Navidrome {0} · Admin {1}", version, user)


async def _jellyfin_probe():
    h = {"Authorization": f'MediaBrowser Token="{settings.jellyfin_api_key}"'}
    info = (await _http("Jellyfin", "JELLYFIN_URL", settings.jellyfin_url, "/System/Info", headers=h,
                        key_where=_key_where("Jellyfin"), key_var="JELLYFIN_API_KEY")).json()
    return "ok", f"Jellyfin {info.get('Version', '?')}"


async def _plex_probe():
    from . import plex
    h = {"X-Plex-Token": settings.plex_token, "Accept": "application/json"}
    ident = (await _http("Plex", "PLEX_URL", settings.plex_url, "/identity", headers=h)).json()
    version = (ident.get("MediaContainer") or {}).get("version", "?")
    await _http("Plex", "PLEX_URL", settings.plex_url, "/library/sections", headers=h, key_where=_key_where("Plex"), key_var="PLEX_TOKEN")
    try:
        keys = await plex.music_sections()
    except plex.PlexError as e:
        raise Problem(str(e)) from None
    if not keys:
        raise Problem(tr("Plex {0} erreichbar, aber ohne Musik-Bibliothek.", version),
                      tr("In Plex eine Musik-Bibliothek mit dem Musikordner anlegen."), state="warn")
    return "ok", tr("Plex {0} · {1} Musik-Bibliotheken", version, len(keys))


async def _tmdb_probe():
    from . import tmdb
    headers, auth = tmdb._auth()
    await _http("TMDB", "TMDB_TOKEN", tmdb.BASE, "/configuration", headers=headers, params=auth, internet=True,
                key_where=_key_where("TMDB"), key_var="TMDB_TOKEN")
    return "ok", tr("TMDB erreichbar · Region {0}", tmdb.region())


async def services() -> list[dict]:
    s = settings
    jobs = []
    jobs.append(_run("prowlarr", "Prowlarr", tr("Usenet-Suche, Upgrades"),
                     _arr_probe("Prowlarr", s.prowlarr_url, "PROWLARR_URL", s.prowlarr_api_key, "PROWLARR_API_KEY", False))
                if s.prowlarr_api_key else None)
    jobs.append(_run("sabnzbd", "SABnzbd", tr("Usenet-Downloads"), _sab_probe) if s.sabnzbd_api_key else None)
    server = s.music_server
    if server == "navidrome":
        jobs.append(_run("navidrome", "Navidrome", tr("Musik-Server: Scan, Playlists, Sterne"), _navidrome_probe))
    elif server == "plex":
        jobs.append(_run("plex", "Plex", tr("Musik-Server: Scan"), _plex_probe) if s.plex_token else None)
    jobs.append(_run("radarr", "Radarr", tr("Filme"), _arr_probe("Radarr", s.radarr_url, "RADARR_URL", s.radarr_api_key, "RADARR_API_KEY"))
                if s.radarr_api_key else None)
    jobs.append(_run("sonarr", "Sonarr", tr("Serien"), _arr_probe("Sonarr", s.sonarr_url, "SONARR_URL", s.sonarr_api_key, "SONARR_API_KEY"))
                if s.sonarr_api_key else None)
    jobs.append(_run("lidarr", "Lidarr", tr("Alben an Lidarr, Lidarr-Bestand beim Upgrade-Scan auslassen"),
                     _arr_probe("Lidarr", s.lidarr_url, "LIDARR_URL", s.lidarr_api_key, "LIDARR_API_KEY")) if s.lidarr_api_key else None)
    jellyfin_for = tr("Musik-Server: Scan; „Weil du … gesehen hast“") if server == "jellyfin" else tr("„Weil du … gesehen hast“, Bibliotheks-Scan")
    jobs.append(_run("jellyfin", "Jellyfin", jellyfin_for, _jellyfin_probe) if s.jellyfin_api_key else None)
    jobs.append(_run("tmdb", "TMDB", tr("Entdecken: Filme und Serien"), _tmdb_probe) if s.tmdb_token else None)
    done = await asyncio.gather(*[j for j in jobs if j])
    found = {d["key"]: d for d in done}
    order = [
        ("prowlarr", "Prowlarr", tr("Usenet-Suche, Upgrades"), ["PROWLARR_URL=" + s.prowlarr_url, "PROWLARR_API_KEY=…"]),
        ("sabnzbd", "SABnzbd", tr("Usenet-Downloads"), ["SABNZBD_URL=" + s.sabnzbd_url, "SABNZBD_API_KEY=…", f"SABNZBD_CATEGORY={s.sabnzbd_category}"]),
        ("navidrome", "Navidrome", tr("Musik-Server: Scan, Playlists, Sterne"), ["NAVIDROME_URL=" + s.navidrome_url, "NAVIDROME_USER=…", "NAVIDROME_PASSWORD=…"]),
        ("plex", "Plex", tr("Musik-Server: Scan"), ["MUSIC_SERVER=plex", "PLEX_URL=" + s.plex_url, "PLEX_TOKEN=…"]),
        ("radarr", "Radarr", tr("Filme"), ["RADARR_URL=" + s.radarr_url, "RADARR_API_KEY=…"]),
        ("sonarr", "Sonarr", tr("Serien"), ["SONARR_URL=" + s.sonarr_url, "SONARR_API_KEY=…"]),
        ("lidarr", "Lidarr", tr("Alben an Lidarr, Lidarr-Bestand beim Upgrade-Scan auslassen"), ["LIDARR_URL=" + s.lidarr_url, "LIDARR_API_KEY=…"]),
        ("jellyfin", "Jellyfin", jellyfin_for, ["JELLYFIN_URL=" + s.jellyfin_url, "JELLYFIN_API_KEY=…"]),
        ("tmdb", "TMDB", tr("Entdecken: Filme und Serien"), ["TMDB_TOKEN=…"]),
    ]
    out = []
    for key, name, used_for, env in order:
        if key in found:
            out.append(found[key])
        elif key == "navidrome" and server in ("jellyfin", "plex"):
            continue
        elif key == "plex" and server != "plex":
            continue
        elif key == "navidrome" and not server:
            out.append(_item(key, name, tr("Musik-Server (Navidrome, Jellyfin oder Plex)"), "off",
                             tr("kein Musik-Server: Playlists liegen als .m3u im Ordner, ohne Scan."),
                             tr("Navidrome eintragen oder MUSIC_SERVER=jellyfin bzw. plex setzen."), env))
        else:
            out.append(_missing(key, name, used_for, env))
    return out


# --- Folders, tools, security ---------------------------------------------------------------
def _writable(p: Path) -> bool:
    return p.is_dir() and os.access(p, os.W_OK | os.X_OK)


def folders() -> list[dict]:
    s = settings
    uid = f"{os.getuid()}:{os.getgid()}" if hasattr(os, "getuid") else "?"
    own = tr("Auf dem Host dem Benutzer {0} geben (PUID/PGID in der .env), z. B. sudo chown -R {0} <Ordner>.", uid)
    out = []
    out.append(_item("data", tr("Datenordner"), str(s.data_dir), "ok" if _writable(s.data_dir) else "error",
                     tr("beschreibbar") if _writable(s.data_dir) else tr("nicht beschreibbar"), "" if _writable(s.data_dir) else own))
    media_ok = s.media_dir.is_dir()
    out.append(_item("media", tr("Medienordner"), str(s.media_dir), "ok" if media_ok else "error",
                     tr("vorhanden") if media_ok else tr("fehlt"), "" if media_ok else tr("MEDIA_PATH in der .env auf den Medienordner des Hosts setzen."),
                     [] if media_ok else ["MEDIA_PATH=/path/to/media"]))
    music = s.music_dir
    if not music.is_dir():
        st, detail, fix = ("error", tr("fehlt"), tr("Ordner anlegen oder MUSIC_DIR auf den Musikordner unter {0} setzen.", s.media_dir))
    elif not _writable(music):
        st, detail, fix = ("error", tr("nicht beschreibbar"), own)
    elif not str(music).startswith(str(s.media_dir).rstrip("/") + "/"):
        st, detail, fix = ("warn", tr("liegt nicht unter {0}", s.media_dir),
                           tr("Usenet-Downloads werden dann kopiert statt verschoben. Besser MUSIC_DIR unterhalb von MEDIA_DIR."))
    else:
        try:
            free = shutil.disk_usage(music).free / 1e9
            detail = tr("beschreibbar · {0} GB frei", f"{free:.0f}")
        except OSError:
            detail = tr("beschreibbar")
        st, fix = "ok", ""
    out.append(_item("music", tr("Musikordner"), str(music), st, detail, fix, [] if st == "ok" else ["MUSIC_DIR=/media/music"]))
    out.append(_item("albums", tr("Alben und Papierkorb"), f"{s.albums_dir} · {s.trash_dir}", "ok",
                     tr("Unterordner, legt Saugstube selbst an")))
    return out


def tools_items(image_tools: list[dict]) -> list[dict]:
    def short(v: str | None) -> str:   # "ffmpeg version 8.1 Copyright (c) …" -> "ffmpeg version 8.1"
        return (v or "").split(" Copyright")[0].split(" (")[0]
    out = [_item("tool-" + t["name"], t["name"], tr("im Image"), "ok" if t["ok"] else "error",
                 short(t["version"]) if t["ok"] else tr("fehlt"), "" if t["ok"] else tr("Image neu bauen oder aktuelles Image laden."))
           for t in image_tools]
    v = db.kv_get("ytdlp_version")
    out.append(_item("tool-ytdlp", "yt-dlp", str(settings.venv_dir), "ok" if v else "wait", v or tr("wird beim Start installiert")))
    return out


def security() -> list[dict]:
    s = settings
    out = []
    if not s.auth_enabled:
        out.append(_item("login", tr("Anmeldung"), "AUTH_DISABLED", "warn", tr("ausgeschaltet"),
                         tr("Nur hinter einem Proxy mit eigener Anmeldung. Sonst AUTH_DISABLED=false und ein Passwort setzen.")))
    elif s.forward_auth:
        out.append(_item("login", tr("Anmeldung"), "AUTH_HEADER", "ok",
                         tr("über den Proxy ({0}), Passwort als Rückfall: {1}", s.auth_header, tr("ja") if s.auth_configured else tr("nein"))))
    elif s.auth_configured:
        out.append(_item("login", tr("Anmeldung"), s.username, "ok", tr("Benutzername und Passwort")))
    else:
        out.append(_item("login", tr("Anmeldung"), "SAUGSTUBE_PASSWORD", "error", tr("kein Passwort gesetzt, die Oberfläche bleibt gesperrt"),
                         tr("Ein langes Passwort eintragen und neu starten."), ["SAUGSTUBE_PASSWORD=…"]))
    if s.auth_header and not s.trusted_proxies:
        out.append(_item("fwd", "AUTH_HEADER", s.auth_header, "warn", tr("wird ignoriert"),
                         tr("Forward-Auth gilt nur zusammen mit TRUSTED_PROXIES (sonst könnte jeder die Kopfzeile schicken)."),
                         ["TRUSTED_PROXIES=…"]))
    if s.trusted_proxies:
        out.append(_item("proxy", tr("Reverse Proxy"), s.trusted_proxies, "ok", tr("nur der Proxy darf verbinden")))
    else:
        out.append(_item("proxy", tr("Reverse Proxy"), tr("Direktzugriff"), "info",
                         tr("jeder im Netz erreicht Port 8080 direkt"),
                         tr("Hinter einem Reverse Proxy dessen Namen eintragen, dann zählt die echte Client-Adresse für die Anmeldesperre.")))
    out.append(_item("api", tr("Status-API"), "/api/status", "ok" if s.api_token else "off",
                     tr("an (Bearer-Token)") if s.api_token else tr("aus")))
    return out


async def report(image_tools: list[dict]) -> dict:
    svc = await services()
    groups = [("services", tr("Dienste"), svc), ("folders", tr("Ordner"), folders()),
              ("security", tr("Anmeldung und Zugriff"), security()), ("tools", tr("Werkzeuge"), tools_items(image_tools))]
    items = [i for _, _, g in groups for i in g]
    return {"groups": groups, "errors": sum(i["state"] == "error" for i in items), "warnings": sum(i["state"] == "warn" for i in items),
            "checked": db.now_iso()}


def _image_tools() -> list[dict]:
    from . import main
    return main._image_tools


@router.get("/einrichtung", response_class=HTMLResponse)
async def setup_page(request: Request):
    return render(request, "einrichtung.html")


@router.get("/_einrichtung", response_class=HTMLResponse)
async def setup_report(request: Request):
    return render(request, "_einrichtung.html", r=await report(_image_tools()), again=bool(request.query_params.get("again")))
