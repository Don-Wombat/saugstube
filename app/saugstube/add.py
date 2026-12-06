"""Seite Hinzufuegen: Suche (YouTube, SoundCloud, Usenet) bzw. direkter Link, Ziel-Playlist, laufende Downloads."""
import logging

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from . import db, downloads, manage, services, ytdlp
from .web import render
from .i18n import tr

log = logging.getLogger("saugstube.add")
router = APIRouter()
SOURCES = {"youtube": "YouTube", "soundcloud": "SoundCloud", "usenet": "Usenet", "link": "Link"}


def _ctx(**kw) -> dict:
    return {"sources": SOURCES, "playlists": db.q("SELECT id, name FROM playlists ORDER BY name"),
            "downloads": downloads.active(), **kw}


@router.get("/add", response_class=HTMLResponse)
async def add_page(request: Request):
    qp = request.query_params
    up = _up_track(qp.get("up"))
    if up:   # "Selbst suchen" von der Seite Upgrades: Usenet-Suche fuer diesen Titel, Treffer als Upgrade pruefen
        from . import upmatch
        ids = upmatch.identify(up["artist"] or "", up["title"] or "", up["channel"] or "")
        return render(request, "add.html", **_ctx(src="usenet", q=upmatch.queries(ids, 1)[0] if ids else up["title"], pl=up["playlist_id"], up=up))
    return render(request, "add.html", **_ctx(src=qp.get("src") if qp.get("src") in SOURCES else "youtube", q="", pl=None))


def _up_track(v) -> dict | None:
    try:
        r = db.one("SELECT * FROM tracks WHERE id=? AND status='ok'", (int(v),)) if v else None
    except ValueError:
        return None
    return dict(r) if r else None


@router.post("/add/search", response_class=HTMLResponse)
async def add_search(request: Request):
    form = await request.form()
    q, src = str(form.get("q") or "").strip()[:200], str(form.get("src") or "youtube")
    try:
        pl = int(str(form.get("pl") or 0)) or None
    except ValueError:
        pl = None
    up = _up_track(form.get("up")) if src == "usenet" else None
    results, error = [], None
    if src == "link":
        try:
            t = await manage.add_media(q, pl or 0)
            return render(request, "_add_results.html", src=src, results=[], pl=pl, q=q,
                          flash=(tr("Hinzugefügt: {0} – {1}", t['artist'], t['title']), "ok"))
        except manage.UserError as e:
            return render(request, "_add_results.html", src=src, results=[], pl=pl, q=q, flash=(str(e), "warn"))
    if len(q) < 2:
        return render(request, "_add_results.html", src=src, results=[], pl=pl, q=q, flash=("Bitte einen Suchbegriff eingeben.", "warn"))
    try:
        if src == "usenet":
            results = downloads.remember(await services.prowlarr_search(q))
            results.sort(key=lambda r: (-r["level"], -(r.get("grabs") or 0)))
        else:
            raw = await ytdlp.search(q, 15, "scsearch" if src == "soundcloud" else "ytsearch")
            for r in raw:
                url = r.get("url") or r.get("webpage_url") or ""
                if src == "youtube" and not url.startswith("http"):
                    url = f"https://www.youtube.com/watch?v={r.get('id')}"
                results.append({"id": r.get("id"), "url": url, "title": r.get("title") or "", "duration": r.get("duration"),
                                "channel": r.get("channel") or r.get("uploader") or ""})
    except Exception as e:  # noqa: BLE001 - Suche darf scheitern, die Seite zeigt den Grund
        log.warning("Suche %s fehlgeschlagen: %s", src, e)
        error = tr("Suche fehlgeschlagen: {0}", e)
    return render(request, "_add_results.html", src=src, results=results, pl=pl, q=q, up=up,
                  flash=(error, "warn") if error else (None if results else ("Keine Treffer.", "info")))


@router.post("/add/media", response_class=HTMLResponse)
async def add_media(request: Request):
    form = await request.form()
    try:
        t = await manage.add_media(str(form.get("url") or ""), int(form.get("pl") or 0))
        return render(request, "_add_done.html", ok=True, text=tr("In „{0}“: {1} – {2}", t['file'].split('/')[1], t['artist'], t['title']))
    except (manage.UserError, ValueError) as e:
        return render(request, "_add_done.html", ok=False, text=str(e))


@router.post("/add/usenet", response_class=HTMLResponse)
async def add_usenet(request: Request):
    form = await request.form()
    try:
        await downloads.start(str(form.get("token") or ""), "add", int(form.get("pl") or 0) or None,
                              want_artist=str(form.get("want_artist") or ""), want_title=str(form.get("want_title") or ""))
        resp = render(request, "_add_done.html", ok=True, text=tr("An SABnzbd übergeben. Fortschritt unter „Downloads“."))
        resp.headers["HX-Trigger"] = "downloads-changed"
        return resp
    except (downloads.DownloadError, services.ServiceError, ValueError) as e:
        return render(request, "_add_done.html", ok=False, text=str(e))
    except Exception as e:  # noqa: BLE001 - z. B. SABnzbd nicht erreichbar
        return render(request, "_add_done.html", ok=False, text=f"SABnzbd: {e}")


@router.get("/_downloads", response_class=HTMLResponse)
async def downloads_card(request: Request):
    return render(request, "_downloads.html", downloads=downloads.active())


@router.post("/downloads/{did}/cancel", response_class=HTMLResponse)
async def download_cancel(request: Request, did: int):
    try:
        await downloads.cancel(did)
        flash = ("Abgebrochen.", "ok")
    except downloads.DownloadError as e:
        flash = (str(e), "warn")
    return render(request, "_downloads.html", downloads=downloads.active(), flash=flash, just=did)
