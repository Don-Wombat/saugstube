"""Seite Filme & Serien (Phase 7): Bibliothek, Warteschlange, Suche/Hinzufuegen, Ueberwachen, Suche anstossen, Entfernen."""
import asyncio
import logging
import secrets
import time

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse

from . import arr, db, jellyfin
from .config import settings
from .web import render
from .i18n import tr

log = logging.getLogger("saugstube.video")
router = APIRouter()
TABS = {"filme": "movie", "serien": "series"}
PER_PAGE = 60
_lib_cache: dict[str, tuple[float, list[dict]]] = {}
_lookups: dict[str, tuple[float, str, dict]] = {}   # Token -> (Ablauf, Art, Treffer aus lookup)
LIB_TTL, LOOKUP_TTL = 60, 3600
_added_at: dict[tuple[str, int], float] = {}
_summary_tasks: dict[str, asyncio.Task] = {}   # wann hinzugefuegt (Suche gilt die ersten 90 s als laufend)


def _norm_movie(m: dict) -> dict:
    mf = m.get("movieFile") or {}
    q = ((mf.get("quality") or {}).get("quality") or {}).get("name")
    if m.get("hasFile"):
        status = "vorhanden"
    elif not m.get("monitored"):
        status = "nicht überwacht"
    elif m.get("isAvailable") is False:
        status = "unveröffentlicht"
    else:
        status = "fehlt"
    return {"id": m["id"], "title": m.get("title"), "year": m.get("year"), "monitored": m.get("monitored"), "status": status,
            "quality": q, "size": m.get("sizeOnDisk") or 0, "added": m.get("added"), "overview": (m.get("overview") or "")[:300]}


def _norm_series(s: dict) -> dict:
    st = s.get("statistics") or {}
    have, total = st.get("episodeFileCount") or 0, st.get("episodeCount") or 0
    status = "vorhanden" if total and have >= total else ("fehlt" if s.get("monitored") else "nicht überwacht")
    return {"id": s["id"], "title": s.get("title"), "year": s.get("year"), "monitored": s.get("monitored"), "status": status,
            "have": have, "total": total, "size": st.get("sizeOnDisk") or 0, "network": s.get("network"),
            "ended": s.get("status") == "ended", "next": s.get("nextAiring"), "added": s.get("added"),
            "seasons": len([x for x in s.get("seasons") or [] if x.get("seasonNumber")])}


async def library(kind: str, fresh: bool = False) -> list[dict]:
    hit = _lib_cache.get(kind)
    if hit and not fresh and hit[0] > time.monotonic():
        return hit[1]
    raw = await arr.get(kind).library()
    items = [(_norm_movie if kind == "movie" else _norm_series)(x) for x in raw]
    items.sort(key=lambda x: (x["title"] or "").lower())
    _lib_cache[kind] = (time.monotonic() + LIB_TTL, items)
    return items


def _forget(kind: str) -> None:
    _lib_cache.pop(kind, None)


async def queue(kind: str) -> list[dict]:
    out = []
    for r in await arr.get(kind).queue():
        size, left = r.get("size") or 0, r.get("sizeleft") or 0
        ep = r.get("episode") or {}
        title = (r.get("movie") or r.get("series") or {}).get("title") or r.get("title")
        if ep:
            title = f"{title} · S{ep.get('seasonNumber', 0):02d}E{ep.get('episodeNumber', 0):02d}"
        msgs = [m for st in r.get("statusMessages") or [] for m in st.get("messages") or []]
        out.append({"id": r.get("id"), "title": title, "release": r.get("title"), "progress": (1 - left / size) if size else None,
                    "timeleft": r.get("timeleft"), "status": r.get("status"), "state": r.get("trackedDownloadState"),
                    "problem": r.get("trackedDownloadStatus") in ("warning", "error"), "message": r.get("errorMessage") or (msgs[0] if msgs else ""),
                    "client": r.get("downloadClient") or ""})
    return out


def _filter(items: list[dict], q: str, f: str) -> list[dict]:
    if q:
        ql = q.lower()
        items = [x for x in items if ql in (x["title"] or "").lower() or ql == str(x.get("year"))]
    if f:
        items = [x for x in items if x["status"] == f]
    return items


async def _page_ctx(tab: str, q: str = "", f: str = "", page: int = 1, **kw) -> dict:
    kind = TABS[tab]
    a = arr.get(kind)
    ctx = {"tab": tab, "kind": kind, "arr_name": a.name, "configured": a.configured, "q": q, "f": f, "items": [], "total": 0,
           "page": page, "per": PER_PAGE, "counts": {}, "queue": [], "error": None, **kw}
    if not a.configured:
        return ctx
    try:
        items = await library(kind)
        ctx["queue"] = await queue(kind)
    except (arr.ArrError, Exception) as e:  # noqa: BLE001 - Radarr/Sonarr kurz weg: Seite zeigt den Grund
        ctx["error"] = str(e)
        return ctx
    for x in items:
        ctx["counts"][x["status"]] = ctx["counts"].get(x["status"], 0) + 1
    sel = _filter(items, q, f)
    ctx["total"] = len(sel)
    page = max(1, min(page, (len(sel) + PER_PAGE - 1) // PER_PAGE or 1))
    ctx["page"], ctx["items"] = page, sel[(page - 1) * PER_PAGE: page * PER_PAGE]
    ctx["all_count"] = len(items)
    return ctx


def _int(v, default=1) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


@router.get("/video", response_class=HTMLResponse)
async def video_page(request: Request):
    qp = request.query_params
    tab = qp.get("tab") if qp.get("tab") in TABS else "filme"
    ctx = await _page_ctx(tab, (qp.get("q") or "")[:100], qp.get("f") or "", _int(qp.get("page")))
    if request.headers.get("hx-request") and request.headers.get("hx-target") == "video-lib":
        return render(request, "_video_lib.html", **ctx)
    # Jellyfin-Karte laedt nachtraeglich (/_jellyfin): ein haengendes Jellyfin haelt die Seite nicht auf
    return render(request, "video.html", **ctx, jf_on=jellyfin.configured())


@router.get("/_video/queue", response_class=HTMLResponse)
async def video_queue(request: Request):
    tab = request.query_params.get("tab") if request.query_params.get("tab") in TABS else "filme"
    try:
        q = await queue(TABS[tab])
    except Exception:  # noqa: BLE001
        q = []
    return render(request, "_video_queue.html", tab=tab, queue=q)


@router.post("/video/lookup", response_class=HTMLResponse)
async def video_lookup(request: Request):
    form = await request.form()
    tab = form.get("tab") if form.get("tab") in TABS else "filme"
    term = str(form.get("term") or "").strip()[:100]
    a = arr.get(TABS[tab])
    if len(term) < 2:
        return render(request, "_video_lookup.html", tab=tab, results=[], flash=(tr("Bitte einen Titel eingeben."), "warn"))
    try:
        found, profiles, roots = await a.lookup(term), await a.profiles(), await a.roots()
    except arr.ArrError as e:
        return render(request, "_video_lookup.html", tab=tab, results=[], flash=(str(e), "warn"))
    now = time.monotonic()
    for k in [k for k, v in _lookups.items() if v[0] < now]:
        del _lookups[k]
    results = []
    for x in found[:10]:
        tok = secrets.token_urlsafe(10)
        _lookups[tok] = (now + LOOKUP_TTL, TABS[tab], x)
        results.append({"token": tok, "title": x.get("title"), "year": x.get("year"), "overview": (x.get("overview") or "")[:240],
                        "poster": arr.poster_url(x), "exists": bool(x.get("id")), "network": x.get("network"),
                        "seasons": len([s for s in x.get("seasons") or [] if s.get("seasonNumber")])})
    return render(request, "_video_lookup.html", tab=tab, results=results, profiles=profiles, roots=roots,
                  flash=None if results else (tr("Nichts gefunden."), "info"))


@router.post("/video/add", response_class=HTMLResponse)
async def video_add(request: Request):
    form = await request.form()
    hit = _lookups.get(str(form.get("token") or ""))
    if not hit or hit[0] < time.monotonic():
        return render(request, "_add_done.html", ok=False, text=tr("Treffer abgelaufen, bitte erneut suchen."))
    _, kind, item = hit
    a = arr.get(kind)
    stream = form.get("stream") == "1" and bool(settings.stream_tag)
    try:
        tags = [await a.tag_id(settings.stream_tag)] if stream else None
        added = await a.add(item, _int(form.get("profile"), 0), str(form.get("root") or ""), form.get("search") == "1", tags)
    except arr.ArrError as e:
        return render(request, "_add_done.html", ok=False, text=str(e))
    _forget(kind)
    _added_at[(kind, added.get("id"))] = time.time()
    db.event("video", (tr("Film hinzugefügt: {0} ({1})", added.get('title'), added.get('year')) if kind == 'movie'
                      else tr("Serie hinzugefügt: {0} ({1})", added.get('title'), added.get('year')))
             + (tr(", Tag „{0}“ (AltMount)", settings.stream_tag) if stream else ""))
    tab = "filme" if kind == "movie" else "serien"
    st = {"step": 0, "label": f"{a.name}: angelegt", "pct": None, "title": added.get("title"), "done": form.get("search") != "1",
          "detail": tr("ohne Suche angelegt") if form.get("search") != "1" else ""}
    resp = render(request, "_video_stage.html", tab=tab, item_id=added.get("id"), st=st, stream=stream)
    resp.headers["HX-Trigger"] = "video-changed"
    return resp


@router.get("/video/{tab}/{item_id}/stage", response_class=HTMLResponse)
async def video_stage(request: Request, tab: str, item_id: int):
    """Fortschritt einer Anfrage: fragt sich alle 3 s neu ab, bis sie fertig ist oder nichts gefunden wurde."""
    kind = TABS.get(tab)
    if not kind:
        return PlainTextResponse(tr("unbekannt"), status_code=404)
    try:
        st = await arr.get(kind).stage(item_id, _added_at.get((kind, item_id)))
    except arr.ArrError as e:
        st = {"step": 0, "label": str(e), "pct": None, "title": "", "done": True, "detail": ""}
    return render(request, "_video_stage.html", tab=tab, item_id=item_id, st=st, stream=False)


async def _row_action(request: Request, tab: str, item_id: int, action):
    kind = TABS.get(tab)
    if not kind:
        return PlainTextResponse(tr("unbekannt"), status_code=404)
    try:
        text = await action(arr.get(kind))
        ok = True
    except arr.ArrError as e:
        text, ok = str(e), False
    # Fehlschlag: Zeile aus dem Zwischenspeicher mit Warnung an ihrem Platz lassen (sie ist ja noch da), nicht entfernen
    cached = _lib_cache.get(kind)
    if ok:
        _forget(kind)
    try:
        items = await library(kind, fresh=True) if ok else (cached[1] if cached else [])
    except arr.ArrError as e:   # Aktion lief, nur die Liste kam nicht: Bestaetigung statt Fehlerseite
        items, text = [], tr("{0} (Liste nicht neu lesbar: {1})", text, e)
    item = next((x for x in items if x["id"] == item_id), None)
    if item is None:   # entfernt (oder nicht mehr da): die Zeile wird zur Bestaetigung
        return render(request, "_video_gone.html", ok=ok, text=text)
    return render(request, "_video_row.html", tab=tab, kind=kind, x=item, flash=(text, "ok" if ok else "warn"), just=True)


@router.post("/video/{tab}/{item_id}/search", response_class=HTMLResponse)
async def video_search(request: Request, tab: str, item_id: int):
    async def go(a):
        await a.search(item_id)
        return tr("Suche gestartet.")
    return await _row_action(request, tab, item_id, go)


@router.post("/video/{tab}/{item_id}/monitor", response_class=HTMLResponse)
async def video_monitor(request: Request, tab: str, item_id: int):
    form = await request.form()
    on = form.get("on") == "1"

    async def go(a):
        await a.set_monitored(item_id, on)
        return tr("Wird überwacht.") if on else tr("Nicht mehr überwacht.")
    return await _row_action(request, tab, item_id, go)


@router.post("/video/{tab}/{item_id}/delete", response_class=HTMLResponse)
async def video_delete(request: Request, tab: str, item_id: int):
    form = await request.form()
    files = form.get("files") == "1"

    async def go(a):
        await a.delete(item_id, files)
        db.event("video", tr("{0}: Eintrag {1} samt Dateien entfernt", a.name, item_id) if files else tr("{0}: Eintrag {1} entfernt", a.name, item_id))
        return tr("Entfernt (Dateien gelöscht).") if files else tr("Entfernt (Dateien bleiben).")
    return await _row_action(request, tab, item_id, go)


@router.get("/poster/remote")
async def poster_remote(request: Request):
    try:
        p = await arr.remote_poster_file(request.query_params.get("u") or "")
    except (arr.ArrError, Exception):  # noqa: BLE001
        return PlainTextResponse(tr("kein Bild"), status_code=404)
    return FileResponse(p, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=604800"})


@router.get("/poster/{kind}/{item_id}")
async def poster(kind: str, item_id: int):
    try:
        p = await arr.poster_file("movie" if kind == "movie" else "series", item_id)
    except (arr.ArrError, Exception):  # noqa: BLE001
        return PlainTextResponse(tr("kein Bild"), status_code=404)
    return FileResponse(p, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=604800"})


# --- Jellyfin -----------------------------------------------------------------------------
_jf_cache: dict = {"at": 0.0, "st": None}


async def _jf_ctx(flash=None, fresh: bool = False) -> dict:
    """Zustand des Jellyfin-Scans: hoechstens 4 s warten, 3 s Zwischenspeicher (die Karte fragt waehrend eines Scans alle 3 s)."""
    if not jellyfin.configured():
        return {"jf": None, "jf_flash": flash}
    if not fresh and _jf_cache["st"] is not None and time.monotonic() - _jf_cache["at"] < 3:
        return {"jf": _jf_cache["st"], "jf_flash": flash}
    try:
        st = await asyncio.wait_for(jellyfin.status(), 4)
    except asyncio.TimeoutError:
        st = {"error": tr("Jellyfin antwortet nicht")}
    except (jellyfin.JellyfinError, Exception) as e:  # noqa: BLE001
        st = {"error": str(e)[:160]}
    _jf_cache.update(at=time.monotonic(), st=st)
    return {"jf": st, "jf_flash": flash}


@router.get("/_jellyfin", response_class=HTMLResponse)
async def jellyfin_card(request: Request):
    return render(request, "_jellyfin.html", **await _jf_ctx())


@router.post("/jellyfin/scan", response_class=HTMLResponse)
async def jellyfin_scan(request: Request):
    try:
        await jellyfin.scan()
        db.event("jellyfin", tr("Bibliotheks-Scan in Jellyfin angestoßen"))
        flash = (tr("Scan gestartet."), "ok")
    except jellyfin.JellyfinError as e:
        flash = (str(e), "warn")
    import asyncio
    await asyncio.sleep(0.5)   # Jellyfin meldet den Lauf kurz darauf als "Running"
    return render(request, "_jellyfin.html", **await _jf_ctx(flash, fresh=True))


async def summary(kind: str) -> dict | None:
    """Kurzfassung fuer die Uebersicht: Anzahl je Zustand, Groesse, Warteschlange. None = nicht eingerichtet.
    Hoechstens 3 s warten (Zwischenspeicher 60 s), damit die Uebersicht nie an Radarr/Sonarr haengt."""
    a = arr.get(kind)
    if not a.configured:
        return None
    # Abruf als eigene Aufgabe, die nach dem Timeout weiterlaeuft (shield): so fuellt sich der Zwischenspeicher auch bei
    # einer langsamen Bibliothek, und die naechste Uebersicht hat die Daten; ein laufender Abruf wird nicht verdoppelt.
    task = _summary_tasks.get(kind)
    if task is None or task.done():
        async def fetch():
            return await asyncio.gather(library(kind), queue(kind))
        task = asyncio.get_running_loop().create_task(fetch())
        _summary_tasks[kind] = task
    try:
        items, q = await asyncio.wait_for(asyncio.shield(task), 3)
    except asyncio.TimeoutError:
        return {"name": a.name, "error": tr("lädt noch, gleich wieder da")}
    except (arr.ArrError, Exception) as e:  # noqa: BLE001
        return {"name": a.name, "error": str(e)[:120]}
    counts: dict[str, int] = {}
    for x in items:
        counts[x["status"]] = counts.get(x["status"], 0) + 1
    out = {"name": a.name, "error": None, "total": len(items), "counts": counts, "size": sum(x["size"] for x in items),
           "queue": q, "tab": "filme" if kind == "movie" else "serien"}
    if kind == "series":
        out["episodes"] = (sum(x["have"] for x in items), sum(x["total"] for x in items))
    return out
