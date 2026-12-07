"""Vorlagen (Jinja), Filter und gemeinsame Hilfen fuer alle Seiten."""
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import Request
from markupsafe import Markup, escape
from fastapi.templating import Jinja2Templates

from . import i18n, quality
from .config import settings
from .i18n import tr

BASE = Path(__file__).resolve().parent
tpl = Jinja2Templates(directory=BASE / "templates")


def _parse(ts):
    if isinstance(ts, datetime):
        return ts
    try:
        return datetime.strptime(str(ts), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


_EN_DATES = {"%d.%m. %H:%M": "%b %d, %H:%M", "%d.%m.": "%b %d", "%d.%m.%Y": "%b %d, %Y", "%d.%m. %H:%M:%S": "%b %d, %H:%M:%S",
             "%d.%m.%Y %H:%M": "%b %d, %Y %H:%M"}


def f_local(ts, fmt: str | None = None) -> str:
    """UTC aus der DB in Ortszeit (Container-Uhr steht auf UTC). Ohne fmt: Tag und Uhrzeit im Format der Sprache."""
    dt = _parse(ts)
    if fmt is None:
        fmt = "%d.%m. %H:%M"
    if i18n.current() != "de":   # templates name the German format, English gets the matching one
        fmt = _EN_DATES.get(fmt, fmt)
    return dt.astimezone(ZoneInfo(settings.tz)).strftime(fmt) if dt else "–"


def ago_text(ts, since: bool = False) -> str:
    dt = _parse(ts)
    if not dt:
        return "–"
    s = int((datetime.now(timezone.utc) - dt).total_seconds())
    future, s = s < 0, abs(s)
    txt = (f"{s} s" if s < 60 else f"{s // 60} min" if s < 3600 else f"{s // 3600} h" if s < 86400 else f"{s // 86400} d")
    return txt if since else (tr("in {0}", txt) if future else tr("vor {0}", txt))


def f_ago(ts, since: bool = False) -> Markup | str:
    """Relative Zeit als <time data-ts>: der Browser zaehlt sie selbst weiter (saugstube.js), ohne die Seite neu zu laden.
    since=True: nur die Dauer ("3 min", fuer "seit ...")."""
    dt = _parse(ts)
    if not dt:
        return "–"
    iso = dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    mode = ' data-since' if since else ''
    return Markup(f'<time class="ago" datetime="{iso}" data-ts="{iso}"{mode}>{escape(ago_text(ts, since))}</time>')


def f_dur(sec) -> str:
    try:
        s = int(float(sec))
    except (TypeError, ValueError):
        return "–"
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def f_gb(n) -> str:
    n = float(n or 0)
    if n < 1e8:
        return f"{n / 1e6:.0f} MB"
    txt = f"{n / 1e9:.1f} GB"
    return txt.replace(".", ",") if i18n.current() == "de" else txt


def f_dec1(x) -> str:
    txt = f"{float(x or 0):.1f}"
    return txt.replace(".", ",") if i18n.current() == "de" else txt


tpl.env.filters.update(dec1=f_dec1, local=f_local, ago=f_ago, since=lambda ts: f_ago(ts, True), dur=f_dur, gb=f_gb)
ASSET_VERSION = format(int(max(f.stat().st_mtime for f in (BASE / "static").rglob("*"))), "x")
APP_VERSION = (BASE / "VERSION").read_text().strip()
# Hauptnavigation in drei Bereichen (UI-Rework 3.4); die Startseite (Marke) bleibt die Gesamtuebersicht.
# (Pfad, Symbol, Name, Unterreiter [(Pfad, Symbol, Name)])
SECTIONS = [   # Entdecken ist Startseite und steht vorn, die Uebersicht liegt unter System
    ("/entdecken", "discover", "Entdecken", [("/entdecken/filme", "film", "Filme"), ("/entdecken/serien", "system", "Serien"),
                                             ("/entdecken/musik", "music", "Musik")]),
    ("/songs", "music", "Musik", [("/songs", "songs", "Songs"), ("/add", "plus", "Hinzufügen"), ("/upgrades", "upgrade", "Upgrades"),
                                  ("/playlists", "music", "Playlists")]),
    ("/video", "film", "Filme & Serien", []),
    ("/usenet", "arrow-down", "Usenet", []),
    ("/uebersicht", "system", "System", [("/uebersicht", "dashboard", "Übersicht"), ("/system", "system", "Aufgaben"),
                                         ("/stats", "flask", "Statistik"), ("/logs", "log", "Logs"),
                                         ("/einrichtung", "tools", "Einrichtung"), ("/einstellungen", "automation", "Einstellungen")]),
]


# Handy (mobile.css): untere Navigation mit diesen Zielen, alles andere im Menue "Mehr"; Kurznamen fuer die Unterseiten-Umschalter
MOBILE_MAIN = ["/entdecken", "/songs", "/video", "/usenet", "/uebersicht"]
SHORT_LABELS = {"Hinzufügen": "Neu", "Statistik": "Statistik", "Filme & Serien": "Filme"}


def short_label(label: str) -> str:
    return tr(SHORT_LABELS.get(label, label))


def section(path: str):
    """Bereich zur aktuellen Seite (oder None, z. B. auf der Anmeldeseite)."""
    for sec in SECTIONS:
        if any(path == h or path.startswith(h + "/") for h, _, _ in sec[3]) or path == sec[0] or path.startswith(sec[0] + "/"):
            return sec
    return None


def nav_count(href: str) -> int:
    """Zahl am Reiter (nur wo etwas zu tun ist): offene Upgrade-Vorschlaege (am Unterreiter und am Bereich Musik)."""
    if href in ("/upgrades", "/songs"):
        from . import db
        return db.one("SELECT COUNT(*) AS n FROM upgrades WHERE status='ready'")["n"]
    return 0


def _t(text, *args):
    """Jinja _(): translate, escape the text, keep Markup arguments (macro output) as HTML."""
    t = Markup(escape(tr(text)))
    if not args:
        return t
    try:
        return t.format(*args)
    except (IndexError, KeyError, ValueError):
        return t


def _st(text):
    """Stored German notes (upgrade notes, reasons) shown in the current language."""
    return i18n.stored(text) if text else text


tpl.env.filters["st"] = _st


tpl.env.globals.update(app_version=APP_VERSION, v=ASSET_VERSION, auth_on=lambda: settings.auth_enabled, settings=settings,
                       Q=quality, nav_count=nav_count, SECTIONS=SECTIONS, section=section, dict=dict,
                       MOBILE_MAIN=MOBILE_MAIN, short_label=short_label,
                       _=_t, lang=i18n.current, region=lambda: __import__("saugstube.tmdb", fromlist=["region"]).region(), LANGS=i18n.LANGS, js_t=i18n.js_catalog)


def _shown(path):
    from .usenet import shown
    return shown(path)


tpl.env.globals.update(shown=_shown)


def render(request: Request, name: str, **ctx):
    resp = tpl.TemplateResponse(request, name, {"path": request.url.path, **ctx})
    if request.headers.get("hx-request"):
        # Teilstuecke beginnen mit Leerzeilen aus {% from %}/{# #}: fuer das Morphing (idiomorph) waere das ein zweiter
        # Knoten neben dem Element, htmx verdoppelte oder verlor dann das Ziel (z. B. #jobs). Nur das Element zurueckgeben.
        resp.body = resp.body.strip()
        resp.headers["content-length"] = str(len(resp.body))
    return resp


