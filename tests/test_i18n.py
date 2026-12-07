"""Every German text marked with tr() (Python) or _() (templates) has an English entry, and placeholders match."""
import ast
import re
import string
from pathlib import Path

import pytest

from saugstube import i18n

APP = Path(__file__).resolve().parents[1] / "app" / "saugstube"
TPL_CALL = re.compile(r"""\b_\(\s*("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')""")


def python_keys() -> set[str]:
    keys = set()
    for f in APP.glob("*.py"):
        for n in ast.walk(ast.parse(f.read_text())):
            if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "tr" and n.args \
                    and isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str):
                keys.add(n.args[0].value)
    return keys


def template_keys() -> set[str]:
    keys = set()
    for f in (APP / "templates").glob("*.html"):
        for m in TPL_CALL.finditer(f.read_text()):
            keys.add(ast.literal_eval(m.group(1)))
    return keys


def dynamic_keys() -> set[str]:
    """Texts that reach tr()/_() through a variable (navigation, job titles, stored markers, status keys)."""
    from saugstube import main  # noqa: F401  (registers all jobs)
    from saugstube import discover, quality, scheduler, tmdb, usenet, web
    keys = set(i18n.STORED) | set(i18n.JS_TEXTS)
    for href, ic, label, subs in web.SECTIONS:
        keys.add(label)
        keys.update(s[2] for s in subs)
    keys.update(web.SHORT_LABELS.values())
    keys.update(usenet.CATEGORIES.values())
    keys.update(j.title for j in scheduler.JOBS.values())
    keys.update(label for label, _ in discover.STATUS_LABEL.values() if label)
    keys.update(tmdb._REGION_NAMES.values())
    keys.update(["vorhanden", "fehlt", "unveröffentlicht", "nicht überwacht"])   # video status keys (video.html)
    keys.update(quality.NAMES.values())
    from saugstube import prefs
    for _key, title, ps in prefs.GROUPS:   # settings page: group titles, labels and help texts go through _()/tr()
        keys.add(title)
        keys.update(x for p in ps for x in (p.label, p.help) if x)
    return keys


def all_keys() -> set[str]:
    return python_keys() | template_keys() | dynamic_keys()


def fields(text: str) -> list[str]:
    return sorted(f for _, f, _, _ in string.Formatter().parse(text) if f is not None)


def test_english_complete():
    en = i18n.CATALOGS["en"]
    missing = sorted(k for k in all_keys() if k not in en)
    assert not missing, f"{len(missing)} texts without English entry, e.g. {missing[:10]}"


def test_placeholders_match():
    en = i18n.CATALOGS["en"]
    bad = [k for k, v in en.items() if fields(k) != fields(v)]
    assert not bad, f"placeholders differ: {bad[:10]}"


def test_no_unused_entries():
    unused = sorted(set(i18n.CATALOGS["en"]) - all_keys())
    assert not unused, f"{len(unused)} unused entries, e.g. {unused[:10]}"


@pytest.mark.parametrize("lang", ["de", "en"])
def test_tr_language(lang):
    tok = i18n.set_current(lang)
    try:
        assert i18n.tr("Anmelden") == ("Anmelden" if lang == "de" else "Sign in")
        assert i18n.tr("{0} Titel", 3) == ("3 Titel" if lang == "de" else "3 tracks")
    finally:
        i18n.reset(tok)


PAGES = ["/entdecken", "/entdecken/filme", "/entdecken/serien", "/entdecken/musik", "/songs", "/add", "/upgrades", "/playlists",
         "/video", "/usenet", "/uebersicht", "/system", "/stats", "/logs", "/einrichtung", "/_einrichtung", "/einstellungen", "/_jobs", "/_downloads", "/_usenet/downloads"]


@pytest.mark.parametrize("lang", ["de", "en"])
def test_pages_render(logged_in, lang):
    logged_in.cookies.set("lang", lang)
    try:
        for path in PAGES:
            r = logged_in.get(path)
            assert r.status_code == 200, (path, r.status_code)
            if path.startswith("/") and not path.startswith("/_"):
                assert f'<html lang="{lang}"' in r.text, path
    finally:
        logged_in.cookies.delete("lang")
