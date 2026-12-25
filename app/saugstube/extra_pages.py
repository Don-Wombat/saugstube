"""Seite Statistik (mit Duplikaten und Papierkorb) und die Token-Schnittstelle /api fuer den homelab-watchdog."""
import logging
import secrets

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

from . import db, extras, library, scheduler
from .config import settings
from .web import render
from .i18n import tr

log = logging.getLogger("saugstube.extra_pages")

router = APIRouter()


def _ctx(**kw) -> dict:
    dup_at, dups = extras.duplicate_rows()
    st = extras.stats()
    return {"st": st, "dups": dups, "dup_at": dup_at, "trash": extras.trash_rows(), "trash_days": settings.trash_days,
            "dup_job": next((j for j in scheduler.state() if j["name"] == "duplikate"), None),
            "max_src": max([n for _, n in st["sources"]] or [1]), "max_reason": max([n for _, n in st["reasons"]] or [1]),
            "max_bytes": max([p["bytes"] for p in st["playlists"]] or [1]) or 1, **kw}


@router.get("/stats", response_class=HTMLResponse)
async def stats_page(request: Request):
    return render(request, "stats.html", **_ctx())


@router.post("/duplicates/{track_id}/delete", response_class=HTMLResponse)
async def duplicate_delete(request: Request, track_id: int):
    """Ruhige Seite: die Antwort zeigt die Gruppen wie vor dem Loeschen, der entfernte Eintrag bleibt ausgegraut an seinem
    Platz und traegt die Rueckmeldung. Nichts rutscht nach; beim naechsten Oeffnen ist die erledigte Gruppe weg."""
    from . import manage
    before = _ctx()["dups"]
    try:
        await manage.delete_track(track_id)
        done = {track_id: (tr("entfernt · 14 Tage im Papierkorb"), "ok")}
    except manage.UserError as e:
        done = {track_id: (str(e), "warn")}
    ctx = _ctx()
    return render(request, "_dups.html", dups=before, dup_at=ctx["dup_at"], dup_job=ctx["dup_job"], done=done)


@router.post("/trash/{tid}/restore", response_class=HTMLResponse)
async def trash_restore(request: Request, tid: int):
    # Rueckmeldung in der Zeile selbst (eine Meldung oben in der Karte schob die Tabelle unter dem Zeiger nach unten)
    # (Langtext fuer den Tooltip, Art, Kurztext ueber dem Knopf): der Kurztext muss in die Breite des Knopfs passen
    # Erkannt am Anfang der (uebersetzten) Meldung bis zum ersten Platzhalter
    short = [(tr("Datei fehlt im Papierkorb (von Hand gelöscht?)"), tr("fehlt im Papierkorb")),
             (tr("Am alten Platz liegt schon eine Datei: {0}", ""), tr("Ziel schon belegt")),
             (tr("Sync oder Ersetzen läuft gerade. Bitte danach erneut versuchen."), tr("Sync läuft gerade")),
             (tr("Eintrag nicht im Papierkorb"), tr("nicht mehr da"))]
    try:
        await extras.restore(tid)
        note = (tr("wiederhergestellt"), "ok", tr("wiederhergestellt"))
    except ValueError as e:
        note = (str(e), "warn", next((v for k, v in short if k and str(e).startswith(k)), tr("nicht möglich")))
    except OSError as e:   # kein Pfad in der Zeile; Einzelheiten im Log
        log.warning("Papierkorb %s: Wiederherstellen fehlgeschlagen: %s", tid, e)
        note = (tr("Datei nicht lesbar oder Ziel nicht beschreibbar (siehe Log)"), "warn", tr("nicht möglich"))
    return render(request, "_trash.html", trash=extras.trash_rows(), trash_days=settings.trash_days, just=tid, row_flash=note)


@router.post("/trash/purge", response_class=HTMLResponse)
async def trash_purge(request: Request):
    before = [r for r in extras.trash_rows() if not r["restored"]]
    db.ex("UPDATE trash SET purge_after=? WHERE restored IS NULL", (db.now_iso(),))
    import asyncio
    n = await asyncio.to_thread(library.purge_trash)
    left = {r["id"] for r in extras.trash_rows()}
    # Geloeschte Zeilen bleiben fuer diese Antwort ausgegraut stehen, der Knopf an seinem Platz (ruhige Seite)
    rows = [dict(r, purged=r["id"] not in left) for r in before]
    return render(request, "_trash.html", trash=rows, trash_days=settings.trash_days, purge_note=(tr("{0} Datei(en) endgültig gelöscht.", n), "ok"))


# --- /api (Bearer-Token, fuer den Watchdog) --------------------------------------------------------------
def api_allowed(request: Request) -> bool:
    tok = settings.api_token
    got = request.headers.get("authorization", "")
    # als Bytes vergleichen: compare_digest wirft bei str mit Nicht-ASCII-Zeichen TypeError (500 statt 401)
    return bool(tok) and secrets.compare_digest(got.encode("utf-8", "surrogateescape"), f"Bearer {tok}".encode("utf-8", "surrogateescape"))


def _deny():
    return JSONResponse({"error": tr("Token fehlt oder falsch")} if settings.api_token else {"error": tr("Schnittstelle aus (SAUGSTUBE_API_TOKEN)")},
                        status_code=401 if settings.api_token else 404)


@router.get("/api/status")
async def api_status(request: Request):
    if not api_allowed(request):
        return _deny()
    return extras.status()


@router.get("/api/downloads")
async def api_downloads(request: Request):
    """Download-Verlauf: ?status=failed,done &days=7 &limit=100 (nur lesend, Bearer-Token)."""
    if not api_allowed(request):
        return _deny()
    qp = request.query_params
    return extras.api_downloads(qp.get("status") or "", qp.get("limit"), qp.get("days"))


@router.get("/api/upgrades")
async def api_upgrades(request: Request):
    """Upgrade-Liste: ?status=ready,nomatch,failed &limit=200 &misses=1 (Titel ohne Treffer mit Grund). Nur lesend."""
    if not api_allowed(request):
        return _deny()
    qp = request.query_params
    return extras.api_upgrades(qp.get("status") or "", qp.get("limit"), qp.get("misses"))

