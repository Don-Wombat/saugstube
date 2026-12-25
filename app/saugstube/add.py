"""Seite Hinzufuegen: Suche (YouTube, SoundCloud, Usenet, Lidarr-Alben) bzw. direkter Link, Ziel-Playlist, Titelliste
importieren, laufende Downloads."""
import hashlib
import logging
from urllib.parse import quote, urlparse

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, PlainTextResponse

from . import db, discover, downloads, lidarr, manage, services, ytdlp, ytmusic
from .web import render
from .i18n import tr

log = logging.getLogger("saugstube.add")
router = APIRouter()
SOURCES = {"youtube": "YouTube", "soundcloud": "SoundCloud", "usenet": "Usenet", "link": "Link", "lidarr": "Lidarr"}
MAX_LIST_BYTES = 2_000_000


def sources() -> dict:
    return {k: v for k, v in SOURCES.items() if k != "lidarr" or lidarr.configured()}


def _ctx(**kw) -> dict:
    return {"sources": sources(), "playlists": db.q("SELECT id, name FROM playlists ORDER BY name"),
            "downloads": downloads.active(), **kw}


@router.get("/add", response_class=HTMLResponse)
async def add_page(request: Request):
    qp = request.query_params
    up = _up_track(qp.get("up"))
    if up:   # "Selbst suchen" von der Seite Upgrades: Usenet-Suche fuer diesen Titel, Treffer als Upgrade pruefen
        from . import upmatch
        ids = upmatch.identify(up["artist"] or "", up["title"] or "", up["channel"] or "")
        return render(request, "add.html", **_ctx(src="usenet", q=upmatch.queries(ids, 1)[0] if ids else up["title"], pl=up["playlist_id"], up=up))
    src = qp.get("src") if qp.get("src") in sources() else "youtube"
    q = str(qp.get("q") or "")[:200]
    song = _up_track(qp.get("song")) if src == "lidarr" else None
    if song:   # "Album an Lidarr" from a song: its album (MusicBrainz) as the search, else the artist
        from . import musicbrainz
        artist = song["artist"] or song["channel"] or ""
        try:
            albums = await musicbrainz.albums_for(artist, song["title"] or "", 1)
        except Exception:  # noqa: BLE001 - MusicBrainz down: search by artist
            albums = []
        q = f"{artist} {albums[0]}" if albums else artist
    return render(request, "add.html", **_ctx(src=src, q=q, pl=None, auto=bool(q)))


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
        return render(request, "_add_results.html", src=src, results=[], pl=pl, q=q, flash=(tr("Bitte einen Suchbegriff eingeben."), "warn"))
    try:
        if src == "lidarr":
            results = await lidarr.lookup(q)
        elif src == "usenet":
            results = downloads.remember(await services.prowlarr_search(q))
            results.sort(key=lambda r: (-r["level"], -(r.get("grabs") or 0)))
        else:
            raw = await ytdlp.search(q, 15, "scsearch" if src == "soundcloud" else "ytsearch")
            for r in raw:
                url = r.get("url") or r.get("webpage_url") or ""
                if src == "youtube" and not url.startswith("http"):
                    url = f"https://www.youtube.com/watch?v={r.get('id')}"
                page = r.get("webpage_url") or url   # SoundCloud: url is the API address, webpage_url the track page
                results.append({"id": r.get("id"), "url": url, "page": page, "title": r.get("title") or "", "duration": r.get("duration"),
                                "channel": r.get("channel") or r.get("uploader") or "",
                                "preview": preview_url(src, r.get("id"), page, r.get("duration"))})
    except Exception as e:  # noqa: BLE001 - Suche darf scheitern, die Seite zeigt den Grund
        log.warning("Suche %s fehlgeschlagen: %s", src, e)
        error = tr("Suche fehlgeschlagen: {0}", e)
    return render(request, "_add_results.html", src=src, results=results, pl=pl, q=q, up=up,
                  flash=(error, "warn") if error else (None if results else (tr("Keine Treffer."), "info")))


# --- Hörprobe in der Suche: 30 s, wie unter Entdecken › Musik (gleicher Zwischenspeicher, erst beim Abspielen geladen) ----
SOUNDCLOUD_HOSTS = {"soundcloud.com", "www.soundcloud.com", "m.soundcloud.com"}
# Listen-Seiten eines Kontos (/<konto>/sets, /<konto>/likes …): yt-dlp liefe dort durch alle Titel, --no-playlist hilft nicht
SOUNDCLOUD_LISTS = {"sets", "likes", "tracks", "reposts", "albums", "popular-tracks", "followers", "following",
                    "comments", "spotlight", "toptracks"}


def _soundcloud(url: str) -> bool:
    """Nur einzelne SoundCloud-Titel (/<konto>/<titel>, privat mit /s-<token>): die Route gibt die Adresse an yt-dlp
    weiter, also darf nichts anderes durch, auch keine Sets oder Like-Listen."""
    u = urlparse(url or "")
    if u.scheme != "https" or (u.hostname or "") not in SOUNDCLOUD_HOSTS:
        return False
    parts = [s for s in u.path.split("/") if s]
    return (len(parts) == 2 or (len(parts) == 3 and parts[2].startswith("s-"))) and parts[1] not in SOUNDCLOUD_LISTS


def preview_url(src: str, vid, url: str, duration) -> str | None:
    d = f"d={int(duration)}" if isinstance(duration, (int, float)) and 0 < duration < 86400 else ""
    if src == "youtube" and vid and ytmusic.VIDEO_ID.match(str(vid)):
        return f"/entdecken/hoerprobe/{vid}" + (f"?{d}" if d else "")   # kurze Titel (Shorts) ab 40 % statt ab 40 s
    if src == "soundcloud" and _soundcloud(url):
        return f"/add/hoerprobe?u={quote(url, safe='')}" + (f"&{d}" if d else "")
    return None


@router.get("/add/hoerprobe")
async def add_preview(u: str = "", d: float | None = None):
    if not _soundcloud(u):
        return PlainTextResponse(tr("unbekannt"), status_code=404)
    key = "sc-" + hashlib.sha1(u.encode()).hexdigest()[:16]
    return await discover.serve_preview(key, u, discover.preview_start(d))


@router.post("/add/lidarr", response_class=HTMLResponse)
async def add_lidarr(request: Request):
    form = await request.form()
    try:
        r = await lidarr.add_album(str(form.get("mbid") or ""))
    except lidarr.LidarrError as e:
        return render(request, "_add_done.html", ok=False, text=str(e))
    db.event("lidarr", tr("„{0} – {1}“ an Lidarr übergeben", r["artist"], r["title"]))
    text = tr("Lidarr sucht „{0}“.", r["title"]) if r["state"] == "search" else tr("In Lidarr angelegt, Suche läuft: „{0}“.", r["title"])
    return render(request, "_add_done.html", ok=True, text=text)


@router.post("/add/list", response_class=HTMLResponse)
async def add_list(request: Request):
    form = await request.form()
    text = str(form.get("text") or "")
    upload = form.get("file")
    if upload is not None and hasattr(upload, "read"):
        raw = await upload.read(MAX_LIST_BYTES + 1)
        if len(raw) > MAX_LIST_BYTES:
            return render(request, "_add_list_done.html", flash=(tr("Datei zu groß (höchstens 2 MB)."), "warn"))
        if raw.strip():
            text = raw.decode("utf-8-sig", "replace")
    try:
        pl = int(str(form.get("pl") or 0) or 0)
    except ValueError:
        pl = 0
    try:
        r = await manage.import_list(text[:MAX_LIST_BYTES], pl, str(form.get("new_name") or ""))
    except manage.UserError as e:
        return render(request, "_add_list_done.html", flash=(str(e), "warn"))
    parts = [tr("{0} Titel in „{1}“ übernommen", r["added"], r["name"])]
    if r["dup"]:
        parts.append(tr("{0} schon vorhanden", r["dup"]))
    if r["skipped"]:
        parts.append(tr("{0} Zeilen nicht erkannt", r["skipped"]))
    note = tr("Der Abgleich sucht sie jetzt auf YouTube; Fortschritt unter System › Aufgaben.") if r["added"] else ""
    return render(request, "_add_list_done.html", flash=(" · ".join(parts) + (". " + note if note else "."), "ok" if r["added"] else "info"),
                  new_pl=r if str(form.get("new_name") or "").strip() else None)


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
