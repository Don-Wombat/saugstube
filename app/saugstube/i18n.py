"""Languages: German (source text) and English.

Every user-facing text is written in German and wrapped in tr() (Python) or _() (Jinja). English comes from
translations/en.json, a flat map {German: English}. Placeholders are positional ({0}, {1:02d}) so the order may change
in the translation. A missing entry falls back to German; tests/test_i18n.py fails if any marked text has no entry.

The language of a request comes from the "lang" cookie (switcher in the header), else from Accept-Language, else from
LANGUAGE in the .env. Background jobs (sync, upgrades, downloads) write their messages in LANGUAGE.
"""
import contextvars
import json
import logging
from pathlib import Path

from .config import settings

LANGS = {"en": "English", "de": "Deutsch"}
COOKIE = "lang"
_CATALOG_DIR = Path(__file__).resolve().parent / "translations"
_current: contextvars.ContextVar[str | None] = contextvars.ContextVar("saugstube_lang", default=None)
log = logging.getLogger("saugstube.i18n")


def _load() -> dict[str, dict[str, str]]:
    out = {}
    for code in LANGS:
        p = _CATALOG_DIR / f"{code}.json"
        if p.is_file():
            out[code] = json.loads(p.read_text(encoding="utf-8"))
    return out


CATALOGS = _load()


def default_lang() -> str:
    lang = (settings.language or "en").lower()[:2]
    return lang if lang in LANGS else "en"


def current() -> str:
    return _current.get() or default_lang()


def set_current(lang: str | None):
    return _current.set(lang if lang in LANGS else None)


def reset(token) -> None:
    _current.reset(token)


def pick(cookie: str | None, accept_language: str | None) -> str:
    """Language for a request: cookie, then the first supported language in Accept-Language, then LANGUAGE."""
    if cookie in LANGS:
        return cookie
    for part in (accept_language or "").split(","):
        code = part.split(";")[0].strip().lower()[:2]
        if code in LANGS:
            return code
    return default_lang()


def tr(text: str, *args, lang: str | None = None) -> str:
    """Translate a German source text. Positional args fill {0}, {1}, ... after translating."""
    lang = lang or current()
    if lang != "de":
        text = CATALOGS.get(lang, {}).get(text, text)
    if args:
        try:
            return text.format(*args)
        except (IndexError, KeyError, ValueError):   # broken translation: never crash a page for it
            log.warning("Translation with wrong placeholders: %r", text)
            return text
    return text


def js_catalog() -> dict[str, str]:
    """Texts the browser scripts need (saugstube.js asks window.SAUG_T)."""
    lang = current()
    if lang == "de":
        return {}
    cat = CATALOGS.get(lang, {})
    return {k: cat[k] for k in JS_TEXTS if k in cat}


def _js_texts() -> list[str]:
    """German texts the browser scripts translate: T("...") in saugstube.js, SAUG_T["..."] in app.js."""
    import re
    out = set()
    for name in ("saugstube.js", "app.js"):
        p = Path(__file__).resolve().parent / "static" / name
        if p.is_file():
            src = p.read_text(encoding="utf-8")
            out.update(re.findall(r'\bT\("((?:[^"\\]|\\.)*)"', src))
            out.update(re.findall(r'SAUG_T \|\| \{\}\)\["((?:[^"\\]|\\.)*)"\]', src))
    out.update(["in {0}", "vor {0}"])   # agoText: T(future ? "in {0}" : "vor {0}", ...)
    return sorted(out)


JS_TEXTS: list[str] = _js_texts()


# German phrases that the app stores as markers in the database (upgrade notes, reasons) and compares later, so they are
# never translated when written. stored() swaps them for the current language when a page shows them.
STORED = ["von Hand gewählt", "andere Aufnahme", "Fingerabdruck", "MusicBrainz nicht erreichbar",
          "Release lädt schon für einen anderen Titel", "Download nicht gestartet", "Indexer gesperrt",
          "Suche fehlgeschlagen", "aus vorhandenem Album", "Kandidat", "von Hand", "Video statt Musik",
          "Format zu schlecht", "Karaoke/Cover/Tribute", "anderer Künstler", "andere Fassung", "schon versucht",
          "kein Treffer", "keine Treffer", "über Album", "· Ersatz:", "in Lidarr vorhanden"]


def stored(text: str) -> str:
    lang = current()
    if lang == "de" or not text:
        return text
    cat = CATALOGS.get(lang, {})
    for phrase in sorted(STORED, key=len, reverse=True):
        if phrase in text and phrase in cat:
            text = text.replace(phrase, cat[phrase])
    return text
