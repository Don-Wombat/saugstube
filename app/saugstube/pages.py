"""Seiten Songs und Playlists samt Aktionen.

Rueckmeldung: Jede Aktion antwortet mit sichtbarem Ergebnis an Ort und Stelle. HTMX-Aktionen ersetzen die
betroffene Zeile bzw. den Seitenbereich und tragen einen Hinweis (flash) und eine Hervorhebung (just); waehrend der Anfrage
sperrt saugstube.js den Knopf und zeigt einen Spinner.
"""
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from . import catalog, cookies, db, extras, manage, quality, scheduler, sync
from .config import settings
from .web import render
from .i18n import tr

router = APIRouter()


def _int(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


# --- Songs ------------------------------------------------------------------------------------------
@router.get("/songs", response_class=HTMLResponse)
async def songs(request: Request):
    qp = request.query_params
    view = qp.get("view") if qp.get("view") in catalog.VIEWS else "vorhanden"
    f = {"q": (qp.get("q") or "")[:100], "pl": _int(qp.get("pl")), "src": qp.get("src") or "", "ql": _int(qp.get("ql")),
         "page": _int(qp.get("page")) or 1}
    rows, total = catalog.songs(view, f["q"], f["pl"], f["src"], f["ql"], f["page"])
    ctx = {"view": view, "f": f, "rows": rows, "total": total, "per": catalog.PER_PAGE, "counts": catalog.view_counts(),
           "playlists": db.q("SELECT id, name FROM playlists ORDER BY name"), "sources": catalog.SOURCES}
    if request.headers.get("hx-request") and request.headers.get("hx-target") == "song-list":
        return render(request, "_song_list.html", **ctx)
    return render(request, "songs.html", **ctx)


def _song(track_id: int) -> dict | None:
    row = db.one("SELECT t.*, p.name AS playlist FROM tracks t JOIN playlists p ON p.id=t.playlist_id WHERE t.id=?", (track_id,))
    if not row:
        return None
    t = dict(row)
    t["level"], t["qlabel"] = quality.level(t["format"], t["bitrate"]), quality.label(t["format"], t["bitrate"])
    return t


@router.get("/tracks/{track_id}/row", response_class=HTMLResponse)
async def song_row(request: Request, track_id: int):
    return render(request, "_song_row.html", t=_song(track_id))


@router.get("/tracks/{track_id}/edit", response_class=HTMLResponse)
async def song_edit_form(request: Request, track_id: int):
    return render(request, "_song_edit.html", t=_song(track_id), playlists=db.q("SELECT id, name FROM playlists ORDER BY name"))


@router.post("/tracks/{track_id}/edit", response_class=HTMLResponse)
async def song_edit(request: Request, track_id: int):
    form = await request.form()
    try:
        res = await manage.edit_track(track_id, str(form.get("title") or ""), str(form.get("artist") or ""), _int(form.get("playlist")) or 0)
    except manage.UserError as e:
        t = _song(track_id) or {}
        t.update(title=str(form.get("title") or ""), artist=str(form.get("artist") or ""))   # Eingaben nicht verlieren
        return render(request, "_song_edit.html", t=t, playlists=db.q("SELECT id, name FROM playlists ORDER BY name"), flash=(str(e), "warn"))
    text = ("Gespeichert: " + ", ".join(res["changes"])) if res["changes"] else tr("Keine Änderung.")
    # verschoben aus einer Quell-Playlist: neue Zeile hat eine andere ID, sie ersetzt die alte trotzdem an derselben Stelle
    return render(request, "_song_row.html", t=_song(res["id"]), flash=(text, "ok"), just=True)


# Loeschen aus der Songliste: wie bei den Duplikaten (manage.delete_track) kommt die Datei
# in den Papierkorb und der Sync laedt den Titel nicht neu. Die Zeile bleibt ausgegraut an ihrem Platz (ruhige Seite), an
# der Stelle des Loeschknopfs steht "Rueckgaengig".
def _trash_id(track_id: int, since: int = 0) -> int | None:
    """Papierkorb-Eintrag, den das Loeschen (manage.delete_track, Grund "entfernt aus …") angelegt hat. Upgrades und der Sync
    legen fuer denselben Titel eigene Eintraege an (die alte, ersetzte Datei): die darf "Rueckgaengig" nie zurueckholen.
    since: nur Eintraege nach dieser ID (vor dem Loeschen gemerkt), sonst gaelte ein frueherer Eintrag als der neue."""
    r = db.one("SELECT id FROM trash WHERE track_id=? AND restored IS NULL AND (reason LIKE 'entfernt aus %' OR reason LIKE 'removed from %') AND id>? "
               "ORDER BY id DESC LIMIT 1", (track_id, since))
    return r["id"] if r else None


def _last_trash_id() -> int:
    return db.one("SELECT COALESCE(MAX(id), 0) AS m FROM trash")["m"]


def _deleted_note(track_id: int, since: int) -> tuple[tuple[str, str], int | None]:
    """Kurz, eine Zeile: die Zeile soll beim Loeschen ihre Hoehe behalten (der Titel steht schon daneben)."""
    tid = _trash_id(track_id, since)
    return (tr("Gelöscht, Datei {0} Tage im Papierkorb", settings.trash_days) if tid else tr("Gelöscht (Datei bleibt bzw. fehlte)"), "ok"), tid


def _deleted_row(request: Request, track_id: int, since: int, oob: bool = False):
    note, tid = _deleted_note(track_id, since)
    return render(request, "_song_row.html", t=_song(track_id), deleted=True, trash_id=tid, oob=oob, rownote=note, just=not oob)


@router.post("/tracks/{track_id}/delete", response_class=HTMLResponse)
async def song_delete(request: Request, track_id: int):
    since = _last_trash_id()
    try:
        await manage.delete_track(track_id, tr("von Hand gelöscht"))
    except manage.UserError as e:
        return render(request, "_song_row.html", t=_song(track_id), rownote=(str(e), "warn"))
    return _deleted_row(request, track_id, since)


@router.post("/tracks/{track_id}/restore", response_class=HTMLResponse)
async def song_restore(request: Request, track_id: int):
    tid = _trash_id(track_id)
    try:
        if not tid:
            raise ValueError(tr("Nicht mehr im Papierkorb."))
        await extras.restore(tid)
    except (ValueError, OSError) as e:
        return render(request, "_song_row.html", t=_song(track_id), deleted=True, trash_id=None, rownote=(str(e), "warn"))
    return render(request, "_song_row.html", t=_song(track_id), rownote=("Wiederhergestellt, gilt jetzt als lokal", "ok"), just=True)


@router.post("/songs/delete", response_class=HTMLResponse)
async def songs_delete(request: Request):
    form = await request.form()
    ids = [int(x) for x in form.getlist("ids") if str(x).isdigit()][:500]
    if not ids:
        return render(request, "_song_bulk.html", ok=False, text=tr("Keine Titel ausgewählt."), rows=[])
    done, failed = [], []
    since = _last_trash_id()
    for tid in ids:
        try:
            await manage.delete_track(tid, tr("von Hand gelöscht"), refresh=False)
            done.append(tid)
        except manage.UserError as e:
            failed.append(str(e))
    if done:
        manage._after_change()   # Navidrome einmal auffrischen, nicht je Titel (bis zu 500 Scans gleichzeitig)
    rows = []
    for tid in done:
        note, trash = _deleted_note(tid, since)
        rows.append(_song(tid) | {"_note": note, "_trash": trash})
    trashed = sum(1 for r in rows if r["_trash"])
    text = tr("{0} Titel gelöscht", len(done)) + (tr(", {0} Dateien {1} Tage im Papierkorb.", trashed, settings.trash_days) if trashed else ".") \
        + (tr(" {0} nicht: {1}", len(failed), failed[0]) if failed else "")
    return render(request, "_song_bulk.html", ok=not failed, text=text, rows=rows)


def _track_row(request: Request, track_id: int, flash: tuple[str, str] | None = None):
    row = db.one("SELECT t.*, p.name AS playlist FROM tracks t JOIN playlists p ON p.id=t.playlist_id WHERE t.id=?", (track_id,))
    return render(request, "_missing_row.html", t=dict(row) if row else None, flash=flash, just=True)


@router.post("/tracks/{track_id}/link", response_class=HTMLResponse)
async def track_link(request: Request, track_id: int):
    form = await request.form()
    try:
        fname = await manage.load_link(track_id, str(form.get("url") or ""))
        return _track_row(request, track_id, (f"Geladen: {fname}", "ok"))
    except manage.UserError as e:
        return _track_row(request, track_id, (str(e), "warn"))


@router.post("/tracks/{track_id}/hide", response_class=HTMLResponse)
async def track_hide(request: Request, track_id: int):
    manage.set_hidden(track_id, True)
    return _track_row(request, track_id, (tr("Ausgeblendet. Wieder einblenden unter „Ausgeblendet“."), "ok"))


@router.post("/tracks/{track_id}/unhide", response_class=HTMLResponse)
async def track_unhide(request: Request, track_id: int):
    manage.set_hidden(track_id, False)
    return _track_row(request, track_id, ("Wieder eingeblendet.", "ok"))


# --- Playlists und Cookies ----------------------------------------------------------------------------
def _playlists_page(request: Request, flash: tuple[str, str] | None = None, just: int | None = None, status: int = 200):
    pls = catalog.playlists()
    ctx = {"playlists": pls, "shrink": {p["id"]: h for p in pls if (h := sync.shrink_hold(p["id"]))},
           "cookies": cookies.status(), "flash": flash, "just": just,
           "sync_running": scheduler.is_running("sync"),
           "cookie_tracks": db.one("SELECT COUNT(*) AS n FROM tracks WHERE status='missing' AND reason LIKE '%Cookies%'")["n"]}
    if request.headers.get("hx-request"):
        return render(request, "_playlists_body.html", **ctx)
    resp = render(request, "playlists.html", **ctx)
    resp.status_code = status
    return resp


@router.get("/playlists", response_class=HTMLResponse)
async def playlists_page(request: Request):
    return _playlists_page(request)


async def _do(request: Request, action, ok_text):
    try:
        res = await action()
        text, just = ok_text(res) if callable(ok_text) else (ok_text, None)
        return _playlists_page(request, (text, "ok"), just)
    except (manage.UserError, cookies.CookieError) as e:
        return _playlists_page(request, (str(e), "warn"))


@router.post("/playlists", response_class=HTMLResponse)
async def playlist_add(request: Request):
    form = await request.form()
    return await _do(request, lambda: manage.add_playlist(str(form.get("name") or ""), str(form.get("url") or "")),
                     lambda pid: (tr("Playlist angelegt, der Sync lädt sie jetzt."), pid))


@router.post("/playlists/{pid}/rename", response_class=HTMLResponse)
async def playlist_rename(request: Request, pid: int):
    form = await request.form()
    return await _do(request, lambda: manage.rename_playlist(pid, str(form.get("name") or "")),
                     lambda name: (tr("Umbenannt in „{0}“. Navidrome liest die Playlist beim nächsten Scan neu ein.", name), pid))


@router.post("/playlists/{pid}/toggle", response_class=HTMLResponse)
async def playlist_toggle(request: Request, pid: int):
    row = db.one("SELECT enabled FROM playlists WHERE id=?", (pid,))
    on = not (row and row["enabled"])
    return await _do(request, lambda: manage.set_enabled(pid, on),
                     lambda name: (tr("„{0}“ wird wieder abgeglichen.", name) if on else tr("„{0}“ pausiert: kein Abgleich, Dateien bleiben.", name), pid))


@router.post("/playlists/{pid}/delete", response_class=HTMLResponse)
async def playlist_delete(request: Request, pid: int):
    return await _do(request, lambda: manage.delete_playlist(pid),
                     lambda r: (tr("„{0}“ entfernt, {1} Datei(en) für 14 Tage im Papierkorb.", r[0], r[1]), None))


@router.post("/playlists/{pid}/shrink-accept", response_class=HTMLResponse)
async def playlist_shrink_accept(request: Request, pid: int):
    """Von der Notbremse zurueckgehaltene kuerzere Liste uebernehmen und gleich abgleichen (raeumt dann auf)."""
    async def go():
        try:
            h = sync.shrink_accept(pid)
        except ValueError as e:
            raise manage.UserError(str(e)) from None
        return h, scheduler.trigger("sync")
    return await _do(request, go, lambda r: (
        tr("Kürzere Liste übernommen ({0} statt {1} Einträge). {2}, entfernte Dateien liegen 14 Tage im Papierkorb.",
           r[0]['n'], r[0]['before'], tr("Der Sync räumt jetzt auf") if r[1] else tr("Der laufende bzw. nächste Sync räumt auf")), pid))


@router.post("/playlists/sync", response_class=HTMLResponse)
async def playlists_sync(request: Request):
    async def go():
        if not scheduler.trigger("sync"):
            raise manage.UserError(tr("Der Sync läuft schon."))
    return await _do(request, go, tr("Sync gestartet. Fortschritt in der Übersicht."))


@router.post("/cookies", response_class=HTMLResponse)
async def cookies_upload(request: Request):
    form = await request.form()
    upload = form.get("file")

    async def go():
        if not upload or not hasattr(upload, "read"):
            raise cookies.CookieError(tr("Bitte eine cookies.txt auswählen."))
        return cookies.save(await upload.read())
    return await _do(request, go, lambda st: (f"cookies.txt gespeichert: {st['count']} Cookies.", None))


@router.post("/cookies/delete", response_class=HTMLResponse)
async def cookies_delete(request: Request):
    async def go():
        cookies.remove()
    return await _do(request, go, tr("cookies.txt entfernt."))


@router.post("/cookies/retry", response_class=HTMLResponse)
async def cookies_retry(request: Request):
    async def go():
        n = db.changed("""UPDATE tracks SET status='pending', next_try=NULL, reason=NULL
                          WHERE status='missing' AND reason LIKE '%Cookies%' AND url IS NOT NULL""")
        scheduler.trigger("sync")
        return n
    return await _do(request, go, lambda n: (tr("{0} Titel werden beim Sync neu versucht (gestartet).", n), None))
