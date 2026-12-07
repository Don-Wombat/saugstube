"""Settings page (System › Settings): intervals, limits and choices that can change without editing .env or restarting.

A value saved here wins over the one from .env and lives in the database (kv "prefs"). An empty field means "as in .env"
(or the built-in default). Paths, addresses, API keys and passwords stay in .env on purpose: they are needed before the
database opens, and secrets do not belong in a web form.
"""
import logging
from dataclasses import dataclass, field
from typing import Callable

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from . import db, scheduler
from .config import settings
from .i18n import tr
from .web import render

log = logging.getLogger("saugstube.prefs")
router = APIRouter()
KV = "prefs"


@dataclass
class Pref:
    attr: str
    env: str
    label: str
    help: str = ""
    kind: str = "int"                 # int | float | hours | bool | choice | text
    lo: float | None = None
    hi: float | None = None
    step: float | None = None
    unit: str = ""
    choices: Callable[[], list[tuple[str, str]]] | None = None
    pattern: str = ""
    extra: dict = field(default_factory=dict)


def _languages() -> list[tuple[str, str]]:
    return [("en", "English"), ("de", "Deutsch")]


def _servers() -> list[tuple[str, str]]:
    return [("auto", tr("automatisch (der erste eingerichtete)")), ("navidrome", "Navidrome"), ("jellyfin", "Jellyfin"),
            ("plex", "Plex"), ("none", tr("keiner"))]


GROUPS: list[tuple[str, str, list[Pref]]] = [
    ("playlists", "Playlists", [
        Pref("sync_interval", "SYNC_INTERVAL", "Abgleich alle", "Wie oft alle Playlists abgeglichen werden.", "hours", 1, 168, 1, "h"),
        Pref("sync_limit", "SYNC_LIMIT", "Downloads je Playlist und Lauf", "0 = alle neuen Titel auf einmal.", "int", 0, 1000),
        Pref("fallback_retry_days", "FALLBACK_RETRY_DAYS", "Ersatzsuche wieder nach",
             "Titel ohne Quelle oder ohne Treffer werden nach so vielen Tagen erneut gesucht.", "float", 0.5, 90, 0.5, "d"),
    ]),
    ("upgrades", "Upgrades", [
        Pref("upgrade_batch", "UPGRADE_BATCH", "Titel je Tageslauf",
             "Jede Suche fragt alle Indexer: an die Abfragegrenzen der Indexer denken.", "int", 0, 5000),
        Pref("upgrade_recheck_days", "UPGRADE_RECHECK_DAYS", "Erneut suchen nach", "Titel ohne Treffer sind nach so vielen Tagen wieder dran.", "int", 1, 365, 1, "d"),
        Pref("upgrade_album_fallbacks", "UPGRADE_ALBUM_FALLBACKS", "Album-Suchen je Tageslauf",
             "Ohne Treffer für den Titel: über MusicBrainz das Album suchen (von Hand gestartete Scans: alle).", "int", 0, 5000),
        Pref("upgrade_staging_gb", "UPGRADE_STAGING_GB", "Platz für Kandidaten", "Vorab geladene, noch nicht entschiedene Releases.", "float", 1, 10000, 1, "GB"),
        Pref("upgrade_fp_reject", "UPGRADE_FP_REJECT", "Andere Aufnahme unter",
             "Fingerabdruck-Übereinstimmung, unter der ein Kandidat ohne Rückfrage verworfen wird (0 = aus).", "float", 0, 1, 0.05),
    ]),
    ("general", "Allgemein", [
        Pref("language", "LANGUAGE", "Sprache",
             "Für Hintergrundmeldungen und für Browser ohne Sprachwunsch. Jeder Browser kann oben selbst umschalten.", "choice", choices=_languages),
        Pref("music_server_env", "MUSIC_SERVER", "Musik-Server", "Bekommt nach Änderungen einen Bibliotheks-Scan.", "choice", choices=_servers),
        Pref("trash_days", "TRASH_DAYS", "Papierkorb leeren nach", "", "int", 1, 365, 1, "d"),
        Pref("update_check", "UPDATE_CHECK", "Auf neue Versionen prüfen", "Einmal am Tag bei GitHub nachsehen, Hinweis unter System.", "bool"),
    ]),
    ("discover", "Entdecken", [
        Pref("tmdb_region", "TMDB_REGION", "Land", "Für Streaming-Regale und Anbieter (zwei Buchstaben, z. B. US, GB, DE). Leer = nach Sprache.",
             "text", pattern=r"[A-Za-z]{2}"),
        Pref("deezer_chart", "DEEZER_CHART", "Deezer-Charts", "ID einer öffentlichen Deezer-Playlist für das Regal Charts. Leer = nach Land.",
             "text", pattern=r"[0-9]{1,15}"),
        Pref("stream_tag", "STREAM_TAG", "Tag für Streaming-Downloads", "Radarr/Sonarr-Tag, den „Streamen“ setzt (z. B. für AltMount).",
             "text", pattern=r"[A-Za-z0-9_-]{1,40}"),
    ]),
    ("lidarr", "Lidarr", [
        Pref("lidarr_quality_profile", "LIDARR_QUALITY_PROFILE", "Qualitätsprofil", "Für Künstler, die Saugstube neu in Lidarr anlegt.", "choice"),
        Pref("lidarr_metadata_profile", "LIDARR_METADATA_PROFILE", "Metadatenprofil", "", "choice"),
        Pref("lidarr_root", "LIDARR_ROOT_FOLDER", "Root-Ordner", "", "choice"),
        Pref("lidarr_skip_upgrades", "LIDARR_SKIP_UPGRADES", "Lidarr-Bestand beim Upgrade-Scan auslassen",
             "Songs, von denen Lidarr eine Datei hat, sucht der Upgrade-Scan nicht im Usenet.", "bool"),
    ]),
]
BY_ATTR = {p.attr: p for _, _, ps in GROUPS for p in ps}
ENV: dict[str, object] = {p.attr: getattr(settings, p.attr) for p in BY_ATTR.values()}   # values from .env, before apply()


def stored() -> dict:
    v = db.kv_get(KV) or {}
    return {k: x for k, x in v.items() if k in BY_ATTR}


_applied: set[str] = set()


def apply() -> None:
    """Saved values over the ones from .env (at start and after saving). Values no longer saved go back to .env; nothing
    else is touched."""
    vals = stored()
    for attr in _applied - set(vals):
        setattr(settings, attr, ENV[attr])
    for attr, v in vals.items():
        setattr(settings, attr, v)
    _applied.clear()
    _applied.update(vals)
    scheduler.set_interval("sync", settings.sync_interval)


class Invalid(ValueError):
    pass


def convert(p: Pref, raw: str, choices: list[tuple[str, str]] | None = None):
    """Form value -> stored value. "" = back to .env. Raises Invalid with a sentence for the page."""
    raw = (raw or "").strip()
    if p.kind == "bool":
        return raw in ("1", "on", "true")
    if raw == "" or raw == "__env__":
        return None
    if p.kind == "choice":
        allowed = {str(k) for k, _ in (choices or [])}
        if raw not in allowed:
            raise Invalid(tr("Bitte einen der angebotenen Werte wählen."))
        if raw == "auto":
            return ""
        return int(raw) if isinstance(ENV.get(p.attr), int) and not isinstance(ENV.get(p.attr), bool) else raw
    if p.kind == "text":
        import re
        if p.pattern and not re.fullmatch(p.pattern, raw):
            raise Invalid(tr("Ungültiger Wert."))
        return raw.upper() if p.attr == "tmdb_region" else raw
    try:
        n = float(raw.replace(",", "."))
    except ValueError:
        raise Invalid(tr("Bitte eine Zahl eingeben.")) from None
    if (p.lo is not None and n < p.lo) or (p.hi is not None and n > p.hi):
        raise Invalid(tr("Erlaubt: {0} bis {1}.", _fmt(p.lo), _fmt(p.hi)))
    if p.kind == "hours":
        return int(round(n * 3600))
    return int(n) if p.kind == "int" else n


def _fmt(n) -> str:
    if n is None:
        return ""
    return str(int(n)) if float(n).is_integer() else str(n)


def _env_text(p: Pref, v, choices) -> str:
    """What .env (or the default) says, for the hint next to a field."""
    if p.kind == "bool":
        return tr("an") if v else tr("aus")
    if p.kind == "choice":
        if v in ("", 0, None):
            return tr("automatisch") if p.attr == "music_server_env" else tr("das erste")
        return dict(choices or []).get(str(v), str(v))
    return shown(p, v) or tr("leer")


def shown(p: Pref, value) -> str:
    """Stored/current value as the form shows it."""
    if value is None or value == "":
        return ""
    if p.kind == "hours":
        return _fmt(round(value / 3600, 2))
    if p.kind in ("float",):
        return _fmt(value)
    return str(value)


async def _lidarr_choices() -> dict[str, list[tuple[str, str]]]:
    from . import lidarr
    if not lidarr.configured():
        return {}
    try:
        o = await lidarr.options()
    except lidarr.LidarrError as e:
        return {"_error": [("", str(e))]}
    return {"lidarr_quality_profile": [(str(i), n) for i, n in o["quality"]],
            "lidarr_metadata_profile": [(str(i), n) for i, n in o["metadata"]],
            "lidarr_root": [(r, r) for r in o["roots"]]}


async def view(only: str | None = None) -> list[dict]:
    vals = stored()
    lid = await _lidarr_choices() if only in (None, "lidarr") else {}
    out = []
    for key, title, ps in GROUPS:
        if only and key != only:
            continue
        if key == "lidarr" and not lid:
            continue
        fields = []
        for p in ps:
            choices = None
            if p.kind == "choice":
                choices = p.choices() if p.choices else lid.get(p.attr, [])
            env_v = ENV[p.attr]
            value = vals.get(p.attr)
            if p.kind == "choice" and p.attr in vals:
                value = "auto" if value == "" else value
            fields.append({"p": p, "value": shown(p, value) if p.attr in vals else "", "saved": p.attr in vals,
                           "env": _env_text(p, env_v, choices), "on": bool(getattr(settings, p.attr)), "choices": choices})
        out.append({"key": key, "title": title, "fields": fields, "error": (lid.get("_error") or [("", "")])[0][1] if key == "lidarr" else ""})
    return out


async def save(group: str, form) -> tuple[list[str], dict[str, str]]:
    """Save one group. Returns (changed labels, errors per attr); nothing is saved when a field is invalid."""
    ps = next((ps for k, _, ps in GROUPS if k == group), None)
    if ps is None:
        raise Invalid(tr("Unbekannter Bereich."))
    lid = await _lidarr_choices() if group == "lidarr" else {}
    vals, errors, changed = stored(), {}, []
    new = dict(vals)
    for p in ps:
        choices = (p.choices() if p.choices else lid.get(p.attr)) if p.kind == "choice" else None
        try:
            v = convert(p, str(form.get(p.attr) or ""), choices)
        except Invalid as e:
            errors[p.attr] = str(e)
            continue
        if p.kind == "bool" and v == ENV[p.attr]:
            v = None   # same as .env: no override, a later .env change keeps working
        if v is None:
            if p.attr in new:
                new.pop(p.attr)
                changed.append(tr(p.label))
        elif new.get(p.attr) != v:
            new[p.attr] = v
            changed.append(tr(p.label))
    if errors:
        return [], errors
    db.kv_set(KV, new)
    apply()
    if changed:
        db.event("einstellungen", tr("Einstellungen geändert: {0}", ", ".join(changed)))
    return changed, {}


# --- Pages -------------------------------------------------------------------------------------------------------
@router.get("/einstellungen", response_class=HTMLResponse)
async def page(request: Request):
    return render(request, "einstellungen.html", groups=await view())


@router.post("/einstellungen/{group}", response_class=HTMLResponse)
async def save_group(request: Request, group: str):
    form = await request.form()
    try:
        changed, errors = await save(group, form)
    except Invalid as e:
        return HTMLResponse(str(e), status_code=400)
    groups = await view(group)
    if not groups:
        return HTMLResponse(tr("Unbekannter Bereich."), status_code=400)
    g = groups[0]
    if errors:   # keep what was typed, mark the wrong fields
        for f in g["fields"]:
            f["error"] = errors.get(f["p"].attr, "")
            if f["p"].kind != "bool":
                f["value"] = str(form.get(f["p"].attr) or "")
            else:
                f["on"] = str(form.get(f["p"].attr) or "") in ("1", "on", "true")
        flash = (tr("Nicht gespeichert: bitte die markierten Felder prüfen."), "warn")
    else:
        flash = (tr("Gespeichert: {0}", ", ".join(changed)) if changed else tr("Nichts geändert."), "ok")
    return render(request, "_einstellungen_group.html", g=g, flash=flash)
