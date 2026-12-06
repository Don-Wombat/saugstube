"""cookies.txt (Netscape-Format) fuer yt-dlp: hochladen, pruefen, Ablauf anzeigen, entfernen.

yt-dlp braucht Cookies fuer altersbeschraenkte Videos und bei Bot-Pruefungen. Die Datei liegt in /data/cookies.txt (nur 568 lesbar).
"""
import os
import time

from . import db
from .config import settings
from .i18n import tr

MAX_BYTES = 1_000_000
WATCH = ("youtube.com", "google.com", "soundcloud.com")


class CookieError(ValueError):
    pass


def parse(text: str) -> list[dict]:
    rows = []
    for ln in text.splitlines():
        if ln.startswith("#HttpOnly_"):
            ln = ln[len("#HttpOnly_"):]
        elif not ln.strip() or ln.startswith("#"):
            continue
        p = ln.split("\t")
        if len(p) != 7:
            raise CookieError(tr("Keine gültige cookies.txt: jede Zeile braucht 7 durch Tabs getrennte Felder (Netscape-Format)."))
        try:
            exp = int(p[4])
        except ValueError:
            raise CookieError(tr("Keine gültige cookies.txt: Ablaufzeit ist keine Zahl.")) from None
        rows.append({"domain": p[0].lstrip("."), "name": p[5], "expires": exp})
    if not rows:
        raise CookieError(tr("Die Datei enthält keine Cookies."))
    return rows


def save(raw: bytes) -> dict:
    if len(raw) > MAX_BYTES:
        raise CookieError(tr("Datei zu groß (höchstens 1 MB)."))
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise CookieError(tr("Datei ist kein Text (UTF-8).")) from None
    parse(text)
    path = settings.cookies_file
    tmp = path.with_name(".cookies.txt.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)
    db.event("cookies", "cookies.txt hochgeladen")
    return status()


def remove() -> None:
    settings.cookies_file.unlink(missing_ok=True)
    db.event("cookies", tr("cookies.txt entfernt"))


def status() -> dict | None:
    """None ohne Datei; sonst Anzahl, Domains und fruehester Ablauf der relevanten Cookies (Sitzungs-Cookies zaehlen nicht)."""
    path = settings.cookies_file
    if not path.is_file():
        return None
    try:
        rows = parse(path.read_text(encoding="utf-8"))
    except (CookieError, OSError, UnicodeDecodeError) as e:
        return {"error": str(e), "count": 0, "domains": [], "expires": None, "days": None, "uploaded": None}
    relevant = [r for r in rows if any(r["domain"].endswith(w) for w in WATCH)]
    exps = [r["expires"] for r in relevant if r["expires"] > 0]
    first = min(exps) if exps else None
    return {"error": None, "count": len(rows), "domains": sorted({r["domain"] for r in relevant}),
            "expires": first, "days": None if first is None else int((first - time.time()) // 86400),
            "uploaded": db.iso_from_ts(path.stat().st_mtime)}
