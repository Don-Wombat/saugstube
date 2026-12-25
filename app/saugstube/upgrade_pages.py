"""Seite Upgrades: Vorschlaege pruefen (Pruefungen, Hoerproben) und freigeben."""
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse

from . import analysis, db, quality, scheduler, upgrades
from .web import render
from .i18n import tr

router = APIRouter()
KEEP_DECIDED_MIN = 15


def _rows(status: tuple[str, ...], newest_first: bool = True, since: str | None = None) -> list[dict]:
    """since: nur Zeilen, die seit diesem Zeitpunkt entschieden wurden. Die Grenze gehoert in die Abfrage: nachtraeglich
    gefiltert schnitt LIMIT 200 bei mehr als 200 erledigten Zeilen genau die frischen ab (aelteste zuerst)."""
    marks = ",".join("?" * len(status))
    recent = " AND u.decided >= ?" if since else ""
    rows = [dict(r) for r in db.q(f"""SELECT u.*, t.title, t.artist, t.format, t.bitrate, t.duration, t.file AS old_file, p.name AS playlist,
                                       d.progress, d.message AS dl_message, d.status AS dl_status
                                       FROM upgrades u JOIN tracks t ON t.id=u.track_id JOIN playlists p ON p.id=t.playlist_id
                                       LEFT JOIN downloads d ON d.id=u.download_id
                                       WHERE u.status IN ({marks}){recent} ORDER BY u.id {'DESC' if newest_first else 'ASC'} LIMIT 200""",
                                   (*status, since) if since else status)]
    for r in rows:
        r["old_level"], r["old_label"] = quality.level(r["format"], r["bitrate"]), quality.label(r["format"], r["bitrate"])
        r["new_level"] = quality.level(r["new_format"], r["new_bitrate"]) or r["level"] or 0
        r["new_label"] = quality.label(r["new_format"], r["new_bitrate"]) if r["new_format"] else (r["fmt"] or "?")
        r["clean"] = upgrades.checks_ok(r) if r["status"] == "ready" else False
        r["len_diff"] = (r["new_length"] - r["duration"]) if (r["new_length"] and r["duration"]) else None
    return rows


def _ctx(**kw) -> dict:
    ready = _rows(("ready", "replacing"), newest_first=False)   # neue Vorschlaege unten anhaengen, nichts rutscht nach unten
    # Gerade entschiedene Vorschlaege bleiben 15 min an ihrem Platz stehen (ausgegraut, ohne Knoepfe), sonst rueckten die
    # Kacheln darunter in die Luecke, also unter den Mauszeiger
    cut = db.iso(datetime.now(timezone.utc) - timedelta(minutes=KEEP_DECIDED_MIN))
    cleared = db.kv_get("upgrades_cleared_at") or ""   # "Erledigte wegräumen": bis hierher Entschiedenes nicht mehr anzeigen
    decided = _rows(("replaced", "rejected", "never", "undone"), newest_first=False, since=max(cut, cleared))
    for r in decided:
        r["done"] = True
        r["undo"] = upgrades.can_undo(r)
    ready = sorted(ready + decided, key=lambda r: r["id"])
    open_ids = {r["id"] for r in ready}
    # Gerade verworfene Kandidaten (nicht im Release, nicht besser, Download kaputt) bleiben 15 min mit Grund unter
    # "Kandidaten laden" stehen, statt kommentarlos zu verschwinden (Nutzer: "obwohl vorher noch ein Treffer gezeigt wurde")
    loading = _rows(("downloading",), newest_first=False)
    gone = _rows(("nomatch", "failed"), newest_first=False, since=cut)
    for r in gone:
        r["done"] = True
    loading = sorted(loading + gone, key=lambda r: r["id"])
    open_ids |= {r["id"] for r in gone}
    recent = [r for r in _rows(("replaced", "rejected", "never", "nomatch", "failed", "undone")) if r["id"] not in open_ids][:30]
    # Ersetzte bleiben, solange sie rueckgaengig zu machen sind (Papierkorb), auch hinter den 30 neuesten Eintraegen
    # (automatisch verworfene Kandidaten verdraengten sie sonst nach wenigen Stunden)
    keep = db.iso(datetime.now(timezone.utc) - timedelta(days=upgrades.settings.trash_days))
    have = open_ids | {r["id"] for r in recent}
    recent += [r for r in _rows(("replaced", "undone"), since=keep) if r["id"] not in have]
    recent.sort(key=lambda r: -r["id"])
    for r in recent:
        r["undo"] = upgrades.can_undo(r)   # 14 Tage lang: alte Datei aus dem Papierkorb zurueckholen
    return {"ready": ready, "loading": loading, "recent": recent,
            "n_done": sum(1 for r in ready if r.get("done")),
            "n_clean": len(upgrades.clean_ids()),   # dieselbe Menge wie „Alle … ersetzen“ (die Liste zeigt hoechstens 200)
            "fp_ok": analysis.FP_OK, "scan": next((j for j in scheduler.state() if j["name"] == "upgrade-scan"), None),
            "candidates": db.one(f"SELECT COUNT(*) AS n FROM ({upgrades.candidates_sql()})")["n"],
            "never_checked": db.one(f"SELECT COUNT(*) AS n FROM ({upgrades.candidates_sql()}) WHERE upgrade_checked IS NULL")["n"],
            "batch": upgrades.settings.upgrade_batch, "misses": upgrades.misses(), **kw}


@router.get("/upgrades", response_class=HTMLResponse)
async def upgrades_page(request: Request):
    if request.headers.get("hx-request"):
        return render(request, "_upgrades_body.html", **_ctx())
    return render(request, "upgrades.html", **_ctx())


async def _answer(request: Request, flash, just=None, **extra):
    return render(request, "_upgrades_body.html", **_ctx(flash=flash, just=just), **extra)


@router.post("/upgrades/{uid:int}/replace", response_class=HTMLResponse)
async def up_replace(request: Request, uid: int):
    n = upgrades.start_replace([uid])
    return await _answer(request, (tr("Wird ersetzt: Album wird importiert …"), "ok") if n else (tr("Kein offener Vorschlag."), "warn"), uid)


@router.post("/upgrades/{uid:int}/reject", response_class=HTMLResponse)
async def up_reject(request: Request, uid: int):
    form = await request.form()
    never = form.get("never") == "1"
    try:
        await upgrades.reject(uid, never)
        return await _answer(request, (tr("Abgelehnt, für diesen Titel wird nie mehr gesucht.") if never else tr("Abgelehnt, Staging aufgeräumt."), "ok"))
    except ValueError as e:
        return await _answer(request, (str(e), "warn"))


@router.post("/upgrades/{uid:int}/undo", response_class=HTMLResponse)
async def up_undo(request: Request, uid: int):
    try:
        title = await upgrades.undo(uid)
        note = (tr("„{0}“: alte Datei ist zurück, das Upgrade ist rückgängig.", title), "ok")
    except ValueError as e:
        note = (str(e), "warn")
    # Bestaetigung an der Zeile selbst (unter „Erledigt“), nicht oben in der Scan-Karte
    return render(request, "_upgrades_body.html", **_ctx(just=uid, row_flash=note))


@router.post("/upgrades/replace-clean", response_class=HTMLResponse)
async def up_replace_clean(request: Request):
    ids = upgrades.clean_ids()
    n = upgrades.start_replace(ids)
    # clean_started: der Knopf bleibt unsichtbar an seinem Platz, darueber der Zustand (sonst rueckten die Nachbarknoepfe nach)
    return await _answer(request, (tr("{0} Vorschläge ohne Abweichung werden ersetzt …", n), "ok") if n else (tr("Keine Vorschläge ohne Abweichung."), "info"),
                         clean_started=n or len(ids))


def _ids(form) -> list[int]:
    return [int(x) for x in form.getlist("ids") if str(x).isdigit()]


@router.post("/upgrades/selected/replace", response_class=HTMLResponse)
async def up_replace_selected(request: Request):
    ids = _ids(await request.form())
    if not ids:
        return await _answer(request, (tr("Keine Vorschläge ausgewählt."), "warn"))
    n = upgrades.start_replace(ids)
    return await _answer(request, (tr("1 Vorschlag wird ersetzt …") if n == 1 else tr("{0} Vorschläge werden ersetzt …", n), "ok") if n else (tr('Keiner der ausgewählten Vorschläge ist noch offen.'), "warn"))


@router.post("/upgrades/selected/reject", response_class=HTMLResponse)
async def up_reject_selected(request: Request):
    form = await request.form()
    ids = _ids(form)
    if not ids:
        return await _answer(request, (tr("Keine Vorschläge ausgewählt."), "warn"))
    n, errors = await upgrades.reject_many(ids, form.get("never") == "1")
    return await _answer(request, (tr("{0} abgelehnt", n) + (", nie mehr suchen" if form.get("never") == "1" else "") + "." +
                                   (tr(" {0} nicht mehr offen.", len(errors)) if errors else ""), "ok"))


@router.post("/upgrades/clear-done", response_class=HTMLResponse)
async def up_clear_done(request: Request):
    """Entschiedene Kacheln (ersetzt, abgelehnt, nie mehr) aus der Liste nehmen; sie stehen weiter unter „Erledigt“."""
    db.kv_set("upgrades_cleared_at", db.now_iso())
    return await _answer(request, (tr("Erledigte Vorschläge weggeräumt (stehen unter „Erledigt“)."), "ok"))


@router.post("/upgrades/scan", response_class=HTMLResponse)
async def up_scan(request: Request):
    ok = upgrades.start_full_scan()
    import asyncio
    await asyncio.sleep(0.2)   # Lauf beginnen lassen: die Karte zeigt dann gleich "läuft" mit Fortschritt
    return await _answer(request, None if ok else (tr("Der Upgrade-Scan läuft schon."), "info"))


@router.post("/upgrades/rescan", response_class=HTMLResponse)
async def up_rescan(request: Request):
    if scheduler.is_running("upgrade-scan"):
        return await _answer(request, (tr("Der Upgrade-Scan läuft schon."), "info"))
    n = upgrades.rescan_all()
    import asyncio
    await asyncio.sleep(0.2)
    return await _answer(request, (tr("{0} Titel werden neu gesucht.", n), "ok"))


@router.post("/upgrades/manual", response_class=HTMLResponse)
async def up_manual(request: Request):
    """Seite Hinzufuegen mit ?up=<Titel>: gewaehltes Release laden und wie einen Scan-Kandidaten pruefen."""
    from . import downloads, services
    form = await request.form()
    try:
        tid = int(form.get("track_id") or 0)
        t = db.one("SELECT * FROM tracks WHERE id=? AND status='ok'", (tid,))
        if not t:
            raise downloads.DownloadError(tr("Titel nicht gefunden."))
        if db.one("SELECT 1 FROM upgrades WHERE track_id=? AND status IN ('downloading','ready','replacing','checking')", (tid,)):
            raise downloads.DownloadError(tr("Für diesen Titel läuft schon ein Vorschlag."))
        r = downloads.lookup(str(form.get("token") or ""))
        did = await downloads.start(str(form.get("token")), "upgrade", t["playlist_id"], tid, t["artist"] or "", t["title"] or "", t["duration"])
        upgrades.manual_candidate(tid, did, r["title"], r.get("categories"))
        resp = render(request, "_add_done.html", ok=True, text=tr("Wird geladen und geprüft, danach unter „Upgrades“."))
        resp.headers["HX-Trigger"] = "downloads-changed"
        return resp
    except (downloads.DownloadError, services.ServiceError, ValueError) as e:
        return render(request, "_add_done.html", ok=False, text=str(e))
    except Exception as e:  # noqa: BLE001 - z. B. SABnzbd nicht erreichbar
        return render(request, "_add_done.html", ok=False, text=f"SABnzbd: {e}")


@router.post("/upgrades/scan/cancel", response_class=HTMLResponse)
async def up_scan_cancel(request: Request):
    ok = scheduler.cancel("upgrade-scan")
    import asyncio
    await asyncio.sleep(0.1)
    return await _answer(request, (tr("Upgrade-Scan abgebrochen. Bereits gestartete Downloads laufen weiter."), "ok") if ok else (tr("Der Scan lief nicht."), "info"))


@router.post("/songs/upgrade", response_class=HTMLResponse)
async def songs_upgrade(request: Request):
    form = await request.form()
    ids = [int(x) for x in form.getlist("ids") if str(x).isdigit()]
    if not ids:
        return render(request, "_add_done.html", ok=False, text=tr("Keine Titel ausgewählt."))
    n = upgrades.request_scan(ids)
    return render(request, "_add_done.html", ok=True, text=tr("{0} Titel werden im Upgrade-Scan gesucht (gestartet).", n))


@router.get("/previews/{name}")
async def preview(name: str):
    try:
        p = analysis.preview_path(name)
    except ValueError:
        return PlainTextResponse(tr("nicht gefunden"), status_code=404)
    if not p.is_file():
        return PlainTextResponse(tr("nicht gefunden"), status_code=404)
    return FileResponse(p, media_type="audio/mp4")
