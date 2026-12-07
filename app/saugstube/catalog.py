"""Lesende Abfragen fuer Uebersicht und Songs: Qualitaets-Verteilung, Kennzahlen, gefilterte Titelliste."""
from . import db, listsrc, quality
from .config import settings
from .i18n import tr

PER_PAGE = 50
VIEWS = {   # Ansicht -> Bedingung
    "vorhanden": "t.status='ok'",
    "fehlt": "t.status='missing' AND t.hidden=0",
    "ersetzt": "t.status='ok' AND t.via IN ('ersatz','link')",
    "ausgeblendet": "t.status='missing' AND t.hidden=1",
}
SOURCES = {   # Filter "Quelle" -> Bedingung
    "soundcloud": "t.source='soundcloud' AND t.via='original'",
    "youtube": "t.source='youtube' AND t.via='original'",
    "ersatz": "t.via='ersatz'",
    "link": "t.via='link'",
    "spotify": "t.source='spotify'",
    "deezer": "t.source='deezer'",
    "liste": "t.source='liste'",
    "lokal": "t.lokal=1",
}


def distribution() -> list[dict]:
    """Je Stufe des Qualitaets-Strangs: Anzahl vorhandener Titel (fuer Balken und Legende)."""
    counts = {r["lvl"]: r["n"] for r in db.q(f"SELECT {quality.SQL_LEVEL} AS lvl, COUNT(*) AS n FROM tracks WHERE status='ok' GROUP BY lvl")}
    out = [{"level": lvl, "label": label, "key": key, "n": counts.get(lvl, 0)} for lvl, label, key in quality.LEVELS]
    if counts.get(0):
        out.append({"level": 0, "label": tr("unbekannt"), "key": "none", "n": counts[0]})
    return out


def numbers() -> dict:
    r = db.one("""SELECT SUM(status='ok') AS ok, SUM(status='ok' AND via='ersatz') AS ersatz, SUM(status='ok' AND via='link') AS link,
                  SUM(status='missing' AND hidden=0) AS missing, SUM(status='missing' AND hidden=1) AS hidden,
                  SUM(status='pending') AS pending FROM tracks""")
    return {k: (r[k] or 0) for k in r.keys()}


def storage_bytes() -> int:
    """Groesse aller vorhandenen Dateien aus der DB (frueher je Aufruf ein stat je Datei: langsam auf dem HDD-Pool)."""
    return db.one("SELECT COALESCE(SUM(size),0) AS n FROM tracks WHERE status='ok'")["n"]


def playlists() -> list[dict]:
    rows = [dict(r) for r in db.q(f"""SELECT p.*,
        SUM(t.status='ok') AS n_ok, SUM(t.status='missing' AND t.hidden=0) AS n_missing, SUM(t.status='pending') AS n_pending,
        SUM(t.status='ok' AND t.via IN ('ersatz','link')) AS n_ersatz,
        (SELECT {quality.SQL_LEVEL.replace('format', 't2.format').replace('bitrate', 't2.bitrate')} FROM tracks t2
          WHERE t2.playlist_id=p.id AND t2.status='ok' GROUP BY 1 ORDER BY COUNT(*) DESC LIMIT 1) AS q_level,
        (SELECT source FROM tracks t3 WHERE t3.playlist_id=p.id GROUP BY source ORDER BY COUNT(*) DESC LIMIT 1) AS main_source
        FROM playlists p LEFT JOIN tracks t ON t.playlist_id=p.id GROUP BY p.id ORDER BY p.name""")]
    for r in rows:
        r["kind"] = kind_label(r["url"])
        r["capped"] = listsrc.kind(r["url"]) == "spotify" and (r["entries"] or 0) >= listsrc.SPOTIFY_MAX
    return rows


def kind_label(url: str) -> str:
    if not url:
        return tr("Eigene Liste")
    src = listsrc.kind(url)
    return listsrc.LABELS[src] if src else "SoundCloud" if "soundcloud.com" in url else "YouTube"


def songs(view: str = "vorhanden", q: str = "", playlist: int | None = None, source: str = "", level: int | None = None,
          page: int = 1) -> tuple[list[dict], int]:
    where, args = [VIEWS.get(view, VIEWS["vorhanden"])], []
    if q:
        like = f"%{q.strip()}%"
        where.append("(t.title LIKE ? OR t.artist LIKE ? OR t.channel LIKE ? OR t.source_id=?)")
        args += [like, like, like, q.strip()]
    if playlist:
        where.append("t.playlist_id=?")
        args.append(playlist)
    if source in SOURCES:
        where.append(SOURCES[source])
    if level is not None:
        where.append(f"({quality.SQL_LEVEL.replace('format', 't.format').replace('bitrate', 't.bitrate')})=?")
        args.append(level)
    cond = " AND ".join(where)
    total = db.one(f"SELECT COUNT(*) AS n FROM tracks t WHERE {cond}", args)["n"]
    page = max(1, min(page, (total + PER_PAGE - 1) // PER_PAGE or 1))
    order = "t.position IS NULL, t.playlist_id, t.position" if view == "fehlt" else "t.added DESC, t.id DESC"
    rows = [dict(r) for r in db.q(f"""SELECT t.*, p.name AS playlist FROM tracks t JOIN playlists p ON p.id=t.playlist_id
                                     WHERE {cond} ORDER BY {order} LIMIT ? OFFSET ?""", [*args, PER_PAGE, (page - 1) * PER_PAGE])]
    for r in rows:
        r["level"] = quality.level(r["format"], r["bitrate"])
        r["qlabel"] = quality.label(r["format"], r["bitrate"])
    return rows, total


def view_counts() -> dict:
    return {v: db.one(f"SELECT COUNT(*) AS n FROM tracks t WHERE {c}")["n"] for v, c in VIEWS.items()}
