"""Playlist-Sync: Liste flach holen, neue Titel laden, Ersatzsuche, Aufraeumen, Tags, .m3u, Navidrome-Scan.

Ablauf je Playlist:
  1. Oberste Ebene holen (Unter-Playlists verworfen). Klappt das nicht, bricht die Playlist ab, ohne etwas aufzuraeumen.
     Spotify/Deezer: Titelliste ueber listsrc; eigene Listen (url leer) haben keine Quelle, nur von Hand importierte Titel.
  2. Eintraege in tracks abgleichen (Reihenfolge, Titel, Laenge). Nicht mehr gelistete Titel -> 'removed'
     (ausser 'lokal'; Notbremse, wenn die Liste ploetzlich viel kuerzer ist). 'deleted' (von Hand entfernt) und 'moved'
     (in andere Playlist verschoben) bleiben so, auch wenn der Titel kurz aus der Quelle faellt: sonst wuerde er beim
     Wiederauftauchen ueber removed -> pending neu geladen.
  3. Neue Titel einzeln laden; nicht ladbare -> 'missing' mit Grund. Titel aus Spotify, Deezer und Listen haben kein eigenes
     Audio: sie werden auf YouTube Music/YouTube gesucht (via 'suche'), ohne Treffer erst nach FALLBACK_RETRY_DAYS wieder.
  4. Ersatzsuche fuer 'missing' (YouTube, Laenge/Titel/Fassung geprueft), ohne Treffer erst nach FALLBACK_RETRY_DAYS wieder.
  5. Dateien entfernter Titel in den Papierkorb.
  6. Tags vereinheitlichen (Album = Playlist), .m3u schreiben (Reihenfolge der Quelle), alte .nsp entfernen.
Am Ende: Navidrome-Scan, falls sich etwas geaendert hat; alte Smart Playlists (.nsp) per API loeschen.
"""
import asyncio
import logging
import secrets
from pathlib import Path
from datetime import datetime, timedelta, timezone

from . import db, library, listsrc, scheduler, services, tools, ytdlp
from .config import settings
from .i18n import tr

log = logging.getLogger("saugstube.sync")
# Sync und Aenderungen aus der Oberflaeche (Link laden, Umbenennen, Entfernen) fassen dieselben Dateien an: nie gleichzeitig
LOCK = asyncio.Lock()
SEARCH_SQL = "(" + ",".join(f"'{s}'" for s in listsrc.SEARCH) + ")"
SHRINK_GUARD = 0.5   # Liste auf weniger als die Haelfte geschrumpft (bei > 20 Eintraegen): nichts als entfernt markieren


def _later(days: float) -> str:
    return db.iso(datetime.now(timezone.utc) + timedelta(days=days))


def _mark_ok(track_id: int, path: str, via: str = "original", alt_id: str | None = None, channel: str = "") -> None:
    """Nach dem Download: vertauschte Tags richten, Format/Bitrate und Kuenstler/Titel aus der Datei uebernehmen."""
    p = Path(path)
    try:
        library.fix_swapped(p, channel)
    except Exception as e:  # noqa: BLE001
        log.warning("Tags nicht geprueft: %s: %s", path, e)
    fmt, br = library.info(p)
    artist, title = library.tags(p)
    length, size = library.facts(p)
    db.ex("""UPDATE tracks SET status='ok', file=?, format=?, bitrate=?, via=?, alt_id=?, reason=NULL, next_try=NULL, updated=?,
             artist=COALESCE(NULLIF(?,''),artist), title=COALESCE(NULLIF(?,''),title), duration=COALESCE(?,duration), size=? WHERE id=?""",
          (library.rel(path), fmt, br, via, alt_id, db.now_iso(), artist, title, length, size, track_id))


async def _fallback(t, dest, album: str) -> bool:
    """Ersatz fuer einen nicht ladbaren Titel suchen und laden. True = gefunden."""
    artist, title, dur = t["artist"] or "", t["title"] or "", t["duration"]
    if t["source"] == "soundcloud" or not dur:
        a, ti, d = await ytdlp.metadata(t["url"])
        artist, title, dur = a or artist, ti or title, d or dur
    orig_reason = (t["reason"] or "nicht ladbar").split(" · Ersatz:")[0]
    if not title or title.lower() in ("[private video]", "[deleted video]") or not dur:
        info = tr("keine Angaben (privat/gelöscht)")
    else:
        q = ytdlp.query_for(artist, ytdlp.JUNK.sub("", title).strip())
        cands = ytdlp.pick_candidates(artist, title, float(dur), await ytdlp.search(q), t["source_id"])
        for c in cands:
            d = await ytdlp.download(f"https://www.youtube.com/watch?v={c}", dest, album)
            if d.ok:
                await asyncio.to_thread(_mark_ok, t["id"], d.filepath, "ersatz", c)
                db.event("ersatz", tr("{0}: Ersatz für „{1}“ ({2}) → YouTube {3}", album, title, orig_reason, c))
                return True
        info = tr("Ersatz nicht ladbar ({0})", ', '.join(cands)) if cands else tr("kein passender Treffer für „{0}“ ({1} s)", q, int(dur))
    db.ex("UPDATE tracks SET reason=?, next_try=?, title=COALESCE(NULLIF(title,''),?), artist=COALESCE(NULLIF(artist,''),?), updated=? WHERE id=?",
          (f"{orig_reason} · Ersatz: {info}", _later(settings.fallback_retry_days), title, artist, db.now_iso(), t["id"]))
    return False


async def _search_load(t, dest, album: str) -> bool:
    """Track from Spotify, Deezer or a pasted list: find it on YouTube and load the best match. True = loaded.
    The names from the source win over the tags of the YouTube upload (they are usually cleaner)."""
    artist, title, dur = t["artist"] or "", t["title"] or "", t["duration"]
    if not title:
        info = tr("keine Angaben (privat/gelöscht)")
    else:
        try:
            cands, q = await listsrc.find(artist, title, float(dur) if dur else None)
        except Exception as e:  # noqa: BLE001 - search failed (network): try again later
            log.warning("Suche fehlgeschlagen: %s – %s: %s", artist, title, e)
            cands, q = [], ytdlp.query_for(artist, title)
        for c in cands:
            d = await ytdlp.download(f"https://www.youtube.com/watch?v={c}", dest, album)
            if d.ok:
                path = Path(d.filepath)
                if artist:
                    try:
                        await asyncio.to_thread(library.set_tags, path, artist, title)
                    except Exception as e:  # noqa: BLE001
                        log.warning("Tags nicht gesetzt: %s: %s", path, e)
                await asyncio.to_thread(_mark_ok, t["id"], d.filepath, "suche", c)
                return True
        info = tr("Treffer nicht ladbar ({0})", ', '.join(cands)) if cands else (
            tr("kein passender Treffer für „{0}“ ({1} s)", q, int(dur)) if dur else tr("kein passender Treffer für „{0}“", q))
    db.ex("UPDATE tracks SET status='missing', reason=?, next_try=?, updated=? WHERE id=?",
          (tr("auf YouTube nicht gefunden: {0}", info), _later(settings.fallback_retry_days), db.now_iso(), t["id"]))
    return False


def _store_entries(pl, entries: list, now: str, run: str, stats: dict) -> None:
    """Liste der Quelle in tracks abgleichen (Schritt 2)."""
    name, pid = pl["name"], pl["id"]
    for pos, e in enumerate(entries):
        # Kuenstler/Titel nur, solange keine Datei da ist (danach gelten die Tags der Datei); Kanal immer aus der Quelle
        db.ex("""INSERT INTO tracks(playlist_id,source,source_id,url,title,artist,channel,duration,position,status,added,updated,seen)
                 VALUES(?,?,?,?,?,?,?,?,?,'pending',?,?,?) ON CONFLICT(playlist_id,source_id) DO UPDATE SET
                 url=excluded.url, channel=COALESCE(NULLIF(excluded.channel,''),channel),
                 title=CASE WHEN file IS NULL THEN COALESCE(NULLIF(excluded.title,''),title) ELSE title END,
                 artist=CASE WHEN file IS NULL THEN COALESCE(NULLIF(excluded.artist,''),artist) ELSE artist END,
                 duration=COALESCE(excluded.duration,duration), position=excluded.position, seen=excluded.seen,
                 status=CASE WHEN status='removed' THEN (CASE WHEN file IS NULL THEN 'pending' ELSE 'ok' END) ELSE status END""",
              (pid, e.source, e.id, e.url, e.title, e.artist, e.artist, e.duration, pos, now, now, run))
    # Notbremse: ploetzlich viel kuerzere Liste (Teilantwort, Konto-Problem) -> nichts aufraeumen
    before = pl["entries"] or 0
    partial = getattr(entries, "partial", "")
    held = False
    if partial:   # yt-dlp endete mit Fehler: die Liste kann unvollstaendig sein
        db.event("sync", tr("{0}: Liste womöglich unvollständig ({1}), Aufräumen ausgesetzt", name, partial), "warn")
    elif listsrc.kind(pl["url"]) == "spotify" and len(entries) >= listsrc.SPOTIFY_MAX:
        db.kv_del(f"shrink:{pid}")   # Spotify shows only the first 100: a track beyond them is not gone, just out of view
    elif before > 20 and len(entries) < before * SHRINK_GUARD:
        # Bleibt ausgesetzt, bis die kuerzere Liste unter Playlists uebernommen wird (shrink_accept): ein Konto-Problem dauert
        # oft mehrere Laeufe, nach N Laeufen von selbst aufzuraeumen hiesse hunderte Dateien in den Papierkorb
        held = True
        old = db.kv_get(f"shrink:{pid}") or {}
        if old.get("n") != len(entries):   # Ereignis nur bei neuem Stand, nicht bei jedem Lauf
            db.event("sync", tr("{0}: nur {1} statt {2} Einträge, Aufräumen ausgesetzt (unter Playlists übernehmen, falls gewollt)",
                                name, len(entries), before), "warn")
        db.kv_set(f"shrink:{pid}", {"n": len(entries), "before": before, "at": now})
    else:
        stats["removed"] = db.changed("""UPDATE tracks SET status='removed', updated=? WHERE playlist_id=? AND lokal=0
                                         AND source IN ('soundcloud','youtube','spotify','deezer') AND (seen IS NULL OR seen<>?)
                                         AND status NOT IN ('removed','deleted','moved')""",
                                      (now, pid, run))
        db.kv_del(f"shrink:{pid}")
    # Teilantwort oder Notbremse: Zahl nicht als neuen Massstab merken, sonst raeumte der naechste Lauf gegen die verkuerzte Liste auf
    db.ex("UPDATE playlists SET entries=COALESCE(?, entries), last_error=NULL WHERE id=?", (None if partial or held else len(entries), pid))


async def sync_playlist(pl, ctx: scheduler.Ctx, part: tuple[float, float] = (0.0, 1.0)) -> dict:
    async with LOCK:
        return await _sync_playlist(pl, ctx, part)


async def _sync_playlist(pl, ctx: scheduler.Ctx, part: tuple[float, float]) -> dict:
    name, pid = pl["name"], pl["id"]
    stats = {"name": name, "new": 0, "failed": 0, "ersatz": 0, "removed": 0, "changed": False, "error": None}
    p0, span = part
    ctx.progress(p0, f"{name}: Liste abrufen")
    try:
        if not pl["url"]:
            entries = None   # own list: only imported tracks, nothing to fetch or clean up
        elif listsrc.kind(pl["url"]):
            entries, _note = await listsrc.fetch(pl["url"])
        else:
            entries, _nested = await ytdlp.list_top(pl["url"])
    except (ytdlp.YtdlpError, listsrc.ListError) as e:
        db.ex("UPDATE playlists SET last_error=?, last_sync=? WHERE id=?", (str(e), db.now_iso(), pid))
        db.event("sync", f"{name}: {e}", "warn")
        stats["error"] = str(e)
        return stats
    now = db.now_iso()
    run = f"{now}#{secrets.token_hex(4)}"   # Kennung dieses Abrufs: zwei Laeufe in derselben Sekunde blieben sonst ununterscheidbar
    if entries is not None:
        _store_entries(pl, entries, now, run, stats)
    # Datei verschwunden (von Hand geloescht)? Dann neu laden. Nur Titel mit Quelle (ohne url, z. B. aus dem Usenet, holte
    # sie niemand zurueck), und nicht, wenn alle fehlen (Musik-Mount fehlt: sonst wuerde alles neu geladen)
    have = db.q(f"SELECT id, file FROM tracks WHERE playlist_id=? AND status='ok' AND file IS NOT NULL AND (url IS NOT NULL OR source IN {SEARCH_SQL})", (pid,))
    gone = [t["id"] for t in have if not (settings.music_dir / t["file"]).exists()]
    if len(gone) > 3 and len(gone) == len(have):
        db.event("sync", tr("{0}: keine einzige Datei gefunden (Mount?), nichts neu geladen", name), "warn")
    else:
        for tid in gone:
            db.ex("UPDATE tracks SET status='pending', file=NULL WHERE id=?", (tid,))

    dest = settings.playlists_dir / name
    dest.mkdir(parents=True, exist_ok=True)
    todo = db.q(f"SELECT * FROM tracks WHERE playlist_id=? AND status='pending' AND (url IS NOT NULL OR source IN {SEARCH_SQL}) ORDER BY position", (pid,))
    if settings.sync_limit:
        todo = todo[:settings.sync_limit]
    for i, t in enumerate(todo):
        ctx.progress(p0 + span * 0.8 * i / max(1, len(todo)), f"{name}: lade {i + 1}/{len(todo)} · {t['title'] or t['source_id']}")
        if t["source"] in listsrc.SEARCH:
            if await _search_load(t, dest, name):
                stats["new"] += 1
            else:
                stats["failed"] += 1
            continue
        d = await ytdlp.download(t["url"], dest, name)
        if d.ok:
            await asyncio.to_thread(_mark_ok, t["id"], d.filepath, "original", None, t["channel"] if t["source"] == "youtube" else "")
            stats["new"] += 1
        else:
            db.ex("UPDATE tracks SET status='missing', reason=?, next_try=NULL, updated=? WHERE id=?", (d.error, db.now_iso(), t["id"]))
            stats["failed"] += 1
    # Ersatzsuche: Titel der Quelle aus diesem Abruf; Such-Titel (Spotify, Deezer, Listen, auch eigene) sobald faellig
    fb = db.q(f"""SELECT * FROM tracks WHERE playlist_id=? AND status='missing' AND hidden=0
                  AND ((lokal=0 AND seen=? AND url IS NOT NULL AND source NOT IN {SEARCH_SQL}) OR source IN {SEARCH_SQL})
                  AND (next_try IS NULL OR next_try<=?) ORDER BY position""", (pid, run, now))
    if settings.sync_limit:
        fb = fb[:settings.sync_limit]
    for i, t in enumerate(fb):
        ctx.progress(p0 + span * (0.8 + 0.15 * i / max(1, len(fb))), f"{name}: Ersatzsuche {i + 1}/{len(fb)}")
        if await (_search_load(t, dest, name) if t["source"] in listsrc.SEARCH else _fallback(t, dest, name)):
            stats["ersatz"] += 1

    trashed = 0
    for t in db.q("SELECT id, file FROM tracks WHERE playlist_id=? AND status='removed' AND file IS NOT NULL AND lokal=0", (pid,)):
        # Album-Dateien bleiben liegen (nur der Eintrag loest sich), siehe library.is_playlist_file
        if library.is_playlist_file(t["file"]) and await asyncio.to_thread(library.to_trash, t["file"], tr("nicht mehr in Playlist {0}", name), t["id"]):
            trashed += 1
        db.ex("UPDATE tracks SET file=NULL WHERE id=?", (t["id"],))
    if trashed:
        db.event("aufräumen", tr("{0}: {1} Titel nicht mehr in der Playlist, in den Papierkorb verschoben", name, trashed))
    ctx.progress(p0 + span * 0.97, tr("{0}: Tags und Playlist-Datei", name))
    retagged = await asyncio.to_thread(_retag_playlist, pid, name)
    m3u = await asyncio.to_thread(_write_m3u, pid, name)
    nsp = settings.playlists_dir / f"{name}.nsp"
    nsp_gone = nsp.exists()
    if nsp_gone:
        nsp.unlink()
        forget_in_navidrome(f"{name}.nsp")
        db.event("sync", tr("{0}: alte Smart Playlist ({1}.nsp) durch {2}.m3u ersetzt", name, name, name))
    stats["changed"] = bool(stats["new"] or stats["ersatz"] or trashed or retagged or m3u or nsp_gone)
    db.ex("UPDATE playlists SET last_sync=? WHERE id=?", (db.now_iso(), pid))
    return stats


def shrink_hold(pid: int) -> dict | None:
    """Von der Notbremse zurueckgehaltener kuerzerer Stand: {"n", "before", "at"} oder None."""
    return db.kv_get(f"shrink:{pid}")


def shrink_accept(pid: int) -> dict:
    """Kuerzere Liste als neuen Massstab uebernehmen: der naechste Lauf raeumt gegen sie auf (Dateien 14 Tage im Papierkorb)."""
    h = shrink_hold(pid)
    if not h:
        raise ValueError(tr("Keine zurückgehaltene Liste (inzwischen wieder vollständig?)."))
    db.ex("UPDATE playlists SET entries=? WHERE id=?", (h["n"], pid))
    db.kv_del(f"shrink:{pid}")
    return h


def _retag_playlist(pid: int, name: str) -> int:
    """Album-Tags vereinheitlichen und vertauschte Kuenstler/Titel richten."""
    n = 0
    for t in db.q("""SELECT id, file, source, via, channel, edited, size, duration FROM tracks
                     WHERE playlist_id=? AND status='ok' AND file IS NOT NULL AND file LIKE ?""",
                  (pid, f"{settings.playlists_name}/%")):   # nur Playlist-Ordner; ganze Alben behalten ihre eigenen Tags
        path = settings.music_dir / t["file"]
        try:
            changed = library.retag(path, name)
            if t["source"] == "youtube" and t["via"] == "original" and not t["edited"] and library.fix_swapped(path, t["channel"] or ""):
                changed = True
            a, ti = library.tags(path)
            length, size = library.facts(path) if (changed or t["size"] is None or t["duration"] is None) else (t["duration"], t["size"])
            db.ex("""UPDATE tracks SET artist=COALESCE(NULLIF(?,''),artist), title=COALESCE(NULLIF(?,''),title),
                     duration=COALESCE(?,duration), size=COALESCE(?,size) WHERE id=?""", (a, ti, length, size, t["id"]))
            n += changed
        except Exception as e:  # noqa: BLE001 - eine kaputte Datei darf den Sync nicht anhalten
            log.warning("Tags nicht geaendert: %s: %s", t["file"], e)
    return n


def _write_m3u(pid: int, name: str) -> bool:
    rows = db.q("""SELECT file, title, artist, duration FROM tracks WHERE playlist_id=? AND status='ok' AND file IS NOT NULL
                   ORDER BY position IS NULL, position, added DESC""", (pid,))
    return library.write_m3u(name, [dict(r) for r in rows])


def forget_in_navidrome(filename: str) -> None:
    """Navidrome laesst Playlists stehen, deren Datei verschwindet (.nsp-Smart-Playlists, alte .m3u nach Umbenennen/Entfernen):
    beim naechsten Aufraeumen per API loeschen."""
    todo = set(db.kv_get("nd_cleanup") or [])
    db.kv_set("nd_cleanup", sorted(todo | {filename}))


async def cleanup_navidrome_playlists() -> None:
    # Altbestand: Phase 1 merkte sich nur Namen (= .nsp)
    seen_nd, seen_nsp = list(db.kv_get("nd_cleanup") or []), list(db.kv_get("nsp_cleanup") or [])
    names = [n if n.endswith((".nsp", ".m3u")) else f"{n}.nsp" for n in seen_nd + seen_nsp]
    if not names or not services.navidrome.configured:
        return
    try:
        pls = await services.navidrome.native_playlists()
    except Exception as e:  # noqa: BLE001
        log.warning("Navidrome-Playlists nicht lesbar: %s", e)
        return
    for fname in sorted(set(names)):
        if (settings.playlists_dir / fname).exists():
            continue   # Datei gibt es (wieder): Playlist ist gewollt
        hits = [p for p in pls if str(p.get("path") or "").endswith(f"/{fname}")]
        try:
            for p in hits:
                await services.navidrome.delete_playlist(p["id"])
            if hits:
                db.event("navidrome", tr("Playlist-Eintrag „{0}“ in Navidrome gelöscht", fname))
        except Exception as e:  # noqa: BLE001
            db.event("navidrome", tr("„{0}“ bitte in Navidrome von Hand löschen: {1}", fname, e), "warn")
    # nach einem Fehler nur einmal melden, nicht bei jedem Lauf. Nur die hier behandelten Namen austragen: was
    # forget_in_navidrome waehrend der Abfragen eingetragen hat, ist beim naechsten Mal dran
    for key, done in (("nd_cleanup", seen_nd), ("nsp_cleanup", seen_nsp)):
        db.kv_set(key, [n for n in (db.kv_get(key) or []) if n not in done])


async def refresh_music_server() -> None:
    """Nach Aenderungen: Scan im Musik-Server anstossen (MUSIC_SERVER), bei Navidrome verwaiste Playlists loeschen.
    Fehler nur als Ereignis."""
    server = settings.music_server
    if server in ("jellyfin", "plex"):
        from . import jellyfin, plex
        try:
            await (jellyfin.scan_music() if server == "jellyfin" else plex.scan_music())
        except Exception as e:  # noqa: BLE001
            db.event(server, tr("Scan nicht gestartet: {0}", e), "warn")
        return
    if not services.navidrome.configured:
        return
    try:
        await services.navidrome.start_scan()
    except Exception as e:  # noqa: BLE001
        db.event("navidrome", tr("Scan nicht gestartet: {0}", e), "warn")
    await cleanup_navidrome_playlists()


async def run_sync(ctx: scheduler.Ctx, only: int | None = None) -> str:
    await tools.ensure_ytdlp()
    pls = db.q("SELECT * FROM playlists WHERE enabled=1" + (" AND id=?" if only else "") + " ORDER BY name", (only,) if only else ())
    if not pls:
        return tr("keine Playlists")
    results = []
    for i, pl in enumerate(pls):
        results.append(await sync_playlist(pl, ctx, (i / len(pls), 1 / len(pls))))
    if any(r["changed"] for r in results):
        await refresh_music_server()
    else:
        await cleanup_navidrome_playlists()
    parts = []
    for r in results:
        if r["error"]:
            parts.append(tr("{0}: Fehler", r['name']))
            continue
        bits = [tr("{0} neu", r['new'])] + ([tr("{0} nicht ladbar", r['failed'])] if r["failed"] else []) \
            + ([f"{r['ersatz']} Ersatz"] if r["ersatz"] else []) + ([tr("{0} entfernt", r['removed'])] if r["removed"] else [])
        parts.append(f"{r['name']}: " + ", ".join(bits))
    if any(r["error"] for r in results) and all(r["error"] for r in results):
        raise RuntimeError("; ".join(f"{r['name']}: {r['error']}" for r in results))
    return " · ".join(parts)


async def _purge(ctx: scheduler.Ctx) -> str:
    n = await asyncio.to_thread(library.purge_trash)
    return tr("{0} Datei(en) endgültig gelöscht", n) if n else tr("nichts fällig")


scheduler.register(scheduler.Job("sync", "Playlists abgleichen", run_sync, every=settings.sync_interval, first_delay=300))
scheduler.register(scheduler.Job("papierkorb", "Papierkorb leeren", _purge, every=24 * 3600, first_delay=600))
