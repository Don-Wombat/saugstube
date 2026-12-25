"""Phase 5: Papierkorb mit Wiederherstellen, Duplikate (Fingerabdruck), Statistiken, Status fuer den Watchdog."""
import asyncio
import base64
import logging
from collections import Counter
from datetime import datetime, timedelta, timezone

import numpy as np

from . import analysis, db, library, quality, scheduler, sync
from .config import settings
from .i18n import tr

log = logging.getLogger("saugstube.extras")
DUP_MIN = 0.85   # Fingerabdruck-Aehnlichkeit fuer "gleiche Aufnahme" bei Duplikaten (strenger als bei Upgrades)


# --- Papierkorb ---------------------------------------------------------------------------------------
RESTORED_KEEP_MIN = 15


def trash_rows() -> list[dict]:
    """Dateien im Papierkorb. Gerade wiederhergestellte bleiben 15 min ausgegraut an ihrem Platz (ruhige Seite: sonst rueckte
    die naechste Zeile unter den Zeiger und ein zweiter Klick holte eine andere Datei zurueck)."""
    cut = db.iso(datetime.now(timezone.utc) - timedelta(minutes=RESTORED_KEEP_MIN))
    return [dict(r) for r in db.q("""SELECT tr.*, t.title, t.artist, p.name AS playlist FROM trash tr
                                     LEFT JOIN tracks t ON t.id=tr.track_id LEFT JOIN playlists p ON p.id=t.playlist_id
                                     WHERE tr.restored IS NULL OR tr.restored >= ? ORDER BY tr.id DESC LIMIT 300""", (cut,))]


async def restore(trash_id: int) -> str:
    """Datei zurueckholen. Gehoerte sie zu einem Titel ohne Datei, zeigt der Titel wieder darauf und wird 'lokal'
    (sonst raeumte der naechste Sync ihn erneut weg, wenn er nicht mehr in der Quelle steht)."""
    row = db.one("SELECT * FROM trash WHERE id=?", (trash_id,))
    if not row:
        raise ValueError(tr("Eintrag nicht im Papierkorb."))
    # Ein Sync haelt das Lock minutenlang: nicht still warten (der Knopf liefe in den Proxy-Timeout und das
    # Wiederherstellen kaeme spaeter unbemerkt), kurze Sperren (Ersetzen, Loeschen) aber abwarten
    for _ in range(20):
        if not sync.LOCK.locked():
            break
        await asyncio.sleep(0.5)
    else:
        raise ValueError(tr("Sync oder Ersetzen läuft gerade. Bitte danach erneut versuchen."))
    async with sync.LOCK:
        orig = await asyncio.to_thread(library.restore, trash_id)
        t = db.one("SELECT t.*, p.name AS pl FROM tracks t JOIN playlists p ON p.id=t.playlist_id WHERE t.id=?", (row["track_id"],)) if row["track_id"] else None
        if t and not t["file"]:
            db.ex("UPDATE tracks SET file=?, status='ok', lokal=1, updated=? WHERE id=?", (orig, db.now_iso(), t["id"]))
            await asyncio.to_thread(sync._write_m3u, t["playlist_id"], t["pl"])
    db.event("papierkorb", f"Wiederhergestellt: {orig}")
    asyncio.get_running_loop().create_task(sync.refresh_music_server())
    return orig


# --- Duplikate ------------------------------------------------------------------------------------------
def _pack(fp: list[int]) -> str:
    return base64.b64encode(np.array(fp, dtype=np.uint32).tobytes()).decode("ascii")


def _unpack(s: str) -> list[int]:
    return np.frombuffer(base64.b64decode(s), dtype=np.uint32).tolist()


async def fingerprints(ctx: scheduler.Ctx) -> str:
    """Fehlende Fingerabdruecke berechnen (je Titel ~0,5 s), dann Duplikate suchen und im kv ablegen."""
    rows = db.q("SELECT id, file FROM tracks WHERE status='ok' AND file IS NOT NULL AND fingerprint IS NULL")
    for i, r in enumerate(rows):
        if i % 10 == 0:
            ctx.progress(i / max(1, len(rows)) * 0.9, f"Fingerabdruck {i + 1}/{len(rows)}")
        fp = await asyncio.to_thread(analysis.fingerprint, settings.music_dir / r["file"], 120)
        if fp:
            db.ex("UPDATE tracks SET fingerprint=? WHERE id=?", (_pack(fp), r["id"]))
    ctx.progress(0.95, "Duplikate vergleichen")
    groups = await asyncio.to_thread(find_duplicates)
    db.kv_set("duplicates", {"at": db.now_iso(), "groups": groups})
    return tr("{0} Fingerabdrücke neu, {1} Gruppen doppelter Titel", len(rows), len(groups))


def find_duplicates() -> list[list[int]]:
    """Gruppen von Titeln mit (nahezu) gleichem Fingerabdruck; Vorfilter Laenge +-5 s."""
    rows = [dict(r) for r in db.q("SELECT id, duration, fingerprint FROM tracks WHERE status='ok' AND fingerprint IS NOT NULL")]
    rows.sort(key=lambda r: r["duration"] or 0)
    fps = {r["id"]: _unpack(r["fingerprint"]) for r in rows}
    parent = {r["id"]: r["id"] for r in rows}

    def root(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    for i, a in enumerate(rows):
        for b in rows[i + 1:]:
            if (b["duration"] or 0) - (a["duration"] or 0) > 5:
                break
            score = analysis.compare(fps[a["id"]], fps[b["id"]], max_shift=40)
            if score is not None and score >= DUP_MIN:
                parent[root(b["id"])] = root(a["id"])
    groups: dict[int, list[int]] = {}
    for r in rows:
        groups.setdefault(root(r["id"]), []).append(r["id"])
    return [g for g in groups.values() if len(g) > 1]


def duplicate_rows() -> tuple[str | None, list[list[dict]]]:
    data = db.kv_get("duplicates") or {}
    out = []
    for g in data.get("groups") or []:
        marks = ",".join("?" * len(g))
        rows = [dict(r) for r in db.q(f"""SELECT t.*, p.name AS playlist FROM tracks t JOIN playlists p ON p.id=t.playlist_id
                                         WHERE t.id IN ({marks}) AND t.status='ok'""", g)]
        for r in rows:
            r["level"], r["qlabel"] = quality.level(r["format"], r["bitrate"]), quality.label(r["format"], r["bitrate"])
        if len(rows) > 1:
            out.append(rows)
    return data.get("at"), out


# --- Statistiken ------------------------------------------------------------------------------------------
def stats() -> dict:
    src = Counter()
    for r in db.q("SELECT source, via, lokal, COUNT(*) AS n FROM tracks WHERE status='ok' GROUP BY source, via, lokal"):
        key = {"ersatz": "Ersatzsuche", "link": "Eigener Link", "usenet": "Usenet"}.get(r["via"]) or \
              {"soundcloud": "SoundCloud", "youtube": "YouTube", "usenet": "Usenet", "link": "Link", "spotify": "Spotify",
               "deezer": "Deezer", "liste": "Liste"}.get(r["source"], r["source"])
        src[key] += r["n"]
    by_pl = [dict(r) for r in db.q("""SELECT p.name, COUNT(t.id) AS n, COALESCE(SUM(t.size),0) AS bytes FROM playlists p
                                      LEFT JOIN tracks t ON t.playlist_id=p.id AND t.status='ok' GROUP BY p.id ORDER BY bytes DESC""")]
    reasons = Counter()
    for r in db.q("SELECT reason FROM tracks WHERE status='missing' AND hidden=0"):
        reasons[(r["reason"] or "unbekannt").split(" · ")[0]] += 1
    months = [dict(r) for r in db.q("""SELECT substr(decided,1,7) AS month, SUM(status='replaced') AS replaced,
                                       SUM(status IN ('rejected','never')) AS rejected FROM upgrades WHERE decided IS NOT NULL
                                       GROUP BY month ORDER BY month DESC LIMIT 12""")]
    albums = db.one("SELECT COUNT(*) AS n, COALESCE(SUM(files),0) AS files FROM albums")
    failed = db.one("SELECT COUNT(*) AS n FROM downloads WHERE status='failed'")["n"]
    return {"sources": src.most_common(), "playlists": by_pl, "reasons": reasons.most_common(8), "months": months,
            "albums": dict(albums), "downloads_failed": failed}


# --- Status fuer den Watchdog ----------------------------------------------------------------------------
def status() -> dict:
    jobs = {j["name"]: j for j in scheduler.state()}
    sync_job = jobs.get("sync") or {}
    configured = {c["name"] for c in settings.connections() if c["ok"]}
    conns = {k: v for k, v in (db.kv_get("connections") or {}).items() if k in configured}   # nicht eingerichtete sind kein Fehler
    nums = db.one("""SELECT SUM(status='ok') AS ok, SUM(status='missing' AND hidden=0) AS missing FROM tracks""")
    errors = [{"job": j["name"], "title": j["title"], "message": j.get("message"), "at": j.get("finished")}
              for j in jobs.values() if j.get("status") == "error" and not j.get("hidden")]
    errors += [{"job": "playlist", "title": p["name"], "message": p["last_error"], "at": p["last_sync"]}
               for p in db.q("SELECT name, last_error, last_sync FROM playlists WHERE enabled=1 AND last_error IS NOT NULL")]
    return {
        "ok": not errors and all(v.get("ok") for v in conns.values()),
        "tracks": nums["ok"] or 0, "missing": nums["missing"] or 0,
        "last_sync": sync_job.get("finished"), "sync_status": sync_job.get("status"), "sync_message": sync_job.get("message"),
        "upgrades_ready": [dict(r) for r in db.q("""SELECT u.id, u.release, u.fmt, u.fp_score, u.suspect, t.artist, t.title
                                                    FROM upgrades u JOIN tracks t ON t.id=u.track_id WHERE u.status='ready' ORDER BY u.id""")],
        "downloads_active": db.one("SELECT COUNT(*) AS n FROM downloads WHERE status IN ('queued','downloading','importing')")["n"],
        "downloads_failed_24h": db.one("SELECT COUNT(*) AS n FROM downloads WHERE status='failed' AND finished >= ?",
                                       (db.iso(datetime.now(timezone.utc) - timedelta(days=1)),))["n"],
        "connections": conns,
        "errors": errors,
        "url": settings.public_url,
    }


# --- Lesende Schnittstelle fuer den Watchdog (Debug): Download-Verlauf und Upgrade-Liste ---------------------------------
def _limit(v, default: int, top: int) -> int:
    try:
        return max(1, min(int(v), top))
    except (TypeError, ValueError):
        return default


def api_downloads(status: str = "", limit=None, days=None) -> dict:
    """Download-Verlauf (neueste zuerst). Ohne SABnzbd-Links/Schluessel; nzo_id zum Abgleich mit SABnzbd."""
    lim, d = _limit(limit, 100, 1000), _limit(days, 7, 365)
    since = db.iso(datetime.now(timezone.utc) - timedelta(days=d))
    where, args = ["d.created >= ?"], [since]
    if status:
        sts = [s for s in status.split(",") if s]
        where.append(f"d.status IN ({','.join('?' * len(sts))})")
        args += sts
    rows = [dict(r) for r in db.q(f"""SELECT d.id, d.nzo_id, d.kind, d.title, d.size, d.fmt, d.indexer, d.status, d.progress, d.message, d.storage,
                                       d.want_artist, d.want_title, d.track_id, p.name AS playlist, d.created, d.updated, d.finished
                                       FROM downloads d LEFT JOIN playlists p ON p.id=d.playlist_id
                                       WHERE {' AND '.join(where)} ORDER BY d.id DESC LIMIT ?""", (*args, lim))]
    counts = {r["status"]: r["n"] for r in db.q("SELECT status, COUNT(*) AS n FROM downloads WHERE created >= ? GROUP BY status", (since,))}
    return {"days": d, "counts": counts, "downloads": rows}


def api_upgrades(status: str = "", limit=None, misses=None) -> dict:
    """Upgrade-Liste mit Pruefwerten (Fingerabdruck, Spektrum, Laenge), Grund bei verworfenen, dazu die Titel ohne Treffer."""
    lim = _limit(limit, 200, 2000)
    where, args = [], []
    if status:
        sts = [s for s in status.split(",") if s]
        where.append(f"u.status IN ({','.join('?' * len(sts))})")
        args += sts
    rows = [dict(r) for r in db.q(f"""SELECT u.id, u.status, u.release, u.fmt, u.level, u.message, u.fp_score, u.cutoff_khz, u.drop_db,
                                       u.suspect, u.new_format, u.new_bitrate, u.new_length, u.created, u.decided, u.download_id,
                                       d.status AS download_status, d.message AS download_message,
                                       t.id AS track_id, t.artist, t.title, t.channel, t.format, t.bitrate, t.duration, p.name AS playlist
                                       FROM upgrades u JOIN tracks t ON t.id=u.track_id JOIN playlists p ON p.id=t.playlist_id
                                       LEFT JOIN downloads d ON d.id=u.download_id
                                       {'WHERE ' + ' AND '.join(where) if where else ''} ORDER BY u.id DESC LIMIT ?""", (*args, lim))]
    for r in rows:
        r["level_now"] = quality.level(r["format"], r["bitrate"])
        r["len_diff"] = round(r["new_length"] - r["duration"], 1) if r["new_length"] and r["duration"] else None
    from . import upgrades
    out = {"counts": {r["status"]: r["n"] for r in db.q("SELECT status, COUNT(*) AS n FROM upgrades GROUP BY status")},
           "candidates": db.one(f"SELECT COUNT(*) AS n FROM ({upgrades.candidates_sql()})")["n"],
           "scan": next((j for j in scheduler.state() if j["name"] == "upgrade-scan"), None), "upgrades": rows}
    if str(misses or "") in ("1", "true", "yes"):
        out["misses"] = [{k: m[k] for k in ("id", "artist", "title", "channel", "format", "bitrate", "upgrade_checked", "upgrade_note", "query")}
                         for m in upgrades.misses(_limit(limit, 200, 2000))]
    return out


scheduler.register(scheduler.Job("duplikate", "Fingerabdrücke und Duplikate", fingerprints, every=24 * 3600, first_delay=1800))
