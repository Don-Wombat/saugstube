"""Bereich Usenet: NZB-Dateien hochladen oder den Indexer (Prowlarr, alle Kategorien) von Hand durchsuchen, Download planen,
Fortschritt verfolgen, fertigen Download in einen Zielordner verschieben.

Ablauf: Eine Zeile in downloads mit kind='manual'. Sofort: an SABnzbd (Kategorie saugstube), sonst status='scheduled' mit
start_at; die versteckte Aufgabe "usenet-plan" gibt faellige Downloads an SABnzbd (NZB-Link von Prowlarr in nzb_url bzw.
hochgeladene Datei in nzb_file unter DATA_DIR/nzb). Den Fortschritt verfolgt downloads.poll wie bei allen Downloads; fertig
ruft es finish() auf: SABnzbd laedt in seinen eigenen Ordner, danach wird der Ordner in den Zielordner verschoben (gleicher
Mount /media, also nur umbenannt). Ziel leer: bleibt im SABnzbd-Ordner. Zielordner nur unter MEDIA_DIR (dem Medienordner).
"""
import asyncio
import logging
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from . import db, downloads, scheduler, services
from .config import settings
from .web import render
from .i18n import tr

log = logging.getLogger("saugstube.usenet")
router = APIRouter()
# Newznab-Kategorien (Prowlarr): leer = alle
CATEGORIES = {"": "Alle", "2000": "Filme", "5000": "Serien", "3000": "Musik", "7000": "Bücher", "4000": "Software", "8000": "Sonstiges"}
SKIP_DIRS = {"incomplete", "lost+found"}
NAME_RE = re.compile(r"^[\w .,()\[\]&+'-]{1,80}$")
MAX_NZB = 20 * 1024 * 1024


class UsenetError(ValueError):
    pass


# --- Zielordner ------------------------------------------------------------------------------------------------------
def folders(depth: int = 2, limit: int = 300) -> list[str]:
    """Ordner unter MEDIA_DIR (relativ), bis depth Ebenen tief, ohne versteckte und unfertige Download-Ordner."""
    root = settings.media_dir
    out: list[str] = []

    def walk(d: Path, level: int):
        if level > depth or len(out) >= limit:
            return
        try:
            subs = sorted((p for p in d.iterdir() if p.is_dir() and not p.name.startswith(".") and p.name not in SKIP_DIRS),
                          key=lambda p: p.name.lower())
        except OSError:
            return
        for p in subs:
            out.append(str(p.relative_to(root)))
            walk(p, level + 1)
    walk(root, 1)
    return out


def target_dir(rel: str, new: str = "") -> Path | None:
    """Zielordner aus der Auswahl (relativ zu MEDIA_DIR) und einem optionalen neuen Unterordner. None = im SABnzbd-Ordner lassen."""
    rel, new = (rel or "").strip().strip("/"), (new or "").strip()
    if not rel and not new:
        return None
    if new and not NAME_RE.match(new):
        raise UsenetError(tr("Neuer Ordner: nur Buchstaben, Ziffern, Leerzeichen und . , ( ) [ ] & + ' - (höchstens 80 Zeichen)."))
    if new.startswith("."):   # "." und ".." waeren der gewaehlte bzw. der uebergeordnete Ordner, ".x" ein versteckter
        raise UsenetError(tr("Neuer Ordner darf nicht mit einem Punkt beginnen."))
    root = settings.media_dir.resolve()
    p = (root / rel / new).resolve() if new else (root / rel).resolve()
    if p == root or not str(p).startswith(str(root) + "/") or ".." in Path(rel).parts:
        raise UsenetError(f"Zielordner muss unter {settings.media_dir} liegen.")
    if not new and not p.is_dir():
        raise UsenetError(tr("Zielordner {0} gibt es nicht (mehr).", rel))
    return p


def parse_start(value: str) -> str | None:
    """Startzeit aus <input type="datetime-local"> (Ortszeit) als UTC-ISO; leer oder vorbei = sofort (None)."""
    value = (value or "").strip()
    if not value:
        return None
    try:
        local = datetime.fromisoformat(value).replace(tzinfo=ZoneInfo(settings.tz))
    except ValueError:
        raise UsenetError(tr("Startzeit nicht lesbar.")) from None
    if local <= datetime.now(timezone.utc):
        return None
    return db.iso(local)


def _options(form) -> tuple[Path | None, str | None]:
    target = target_dir(str(form.get("target") or ""), str(form.get("new_dir") or ""))
    start = parse_start(str(form.get("start_at") or ""))
    db.kv_set("usenet_target", str(form.get("target") or ""))
    return target, start


# --- Anlegen, Starten ------------------------------------------------------------------------------------------------
def _insert(title: str, size, target: Path | None, start: str | None, nzb_file: str | None = None, nzb_url: str | None = None,
            indexer: str | None = None) -> int:
    if db.one("SELECT 1 FROM downloads WHERE title=? AND status IN ('scheduled','queued','downloading','importing')", (title,)):
        raise UsenetError(tr("Dieses Release ist schon eingeplant oder wird geladen."))
    now = db.now_iso()
    return db.ex("""INSERT INTO downloads(kind,title,size,status,message,target,start_at,nzb_file,nzb_url,indexer,created,updated)
                    VALUES('manual',?,?,'scheduled',?,?,?,?,?,?,?,?)""",
                 (title[:300], size, "geplant" if start else tr("wird an SABnzbd übergeben"), str(target) if target else None, start or now,
                  nzb_file, nzb_url, indexer, now, now))


# Downloads, die gerade an SABnzbd uebergeben werden (ein Prozess): "usenet-plan" (alle 30 s) und "Jetzt"/Sofort-Start
# sehen die Zeile sonst waehrend der Uebergabe noch als 'scheduled' und gaeben sie ein zweites Mal ab.
_submitting: set[int] = set()


async def submit(did: int) -> None:
    """Geplanten Download jetzt an SABnzbd geben. Fehler: Download 'failed' mit Meldung."""
    if did in _submitting:
        return
    _submitting.add(did)
    try:
        await _submit(did)
    finally:
        _submitting.discard(did)


async def _submit(did: int) -> None:
    d = db.one("SELECT * FROM downloads WHERE id=? AND status='scheduled'", (did,))
    if not d:
        return
    try:
        if d["nzb_file"]:
            nzo = await services.sab_add_file(d["nzb_file"], d["title"])
        elif d["nzb_url"]:
            nzo = await services.sab_add_url(d["nzb_url"], d["title"])
        else:
            raise UsenetError("Keine NZB zum Download gespeichert.")
    except Exception as e:  # noqa: BLE001 - SABnzbd weg, NZB kaputt: als fehlgeschlagen zeigen
        msg = str(e) or type(e).__name__
        if d["nzb_file"]:   # kein erneuter Versuch fuer 'failed': hochgeladene Datei sonst fuer immer in DATA_DIR/nzb
            Path(d["nzb_file"]).unlink(missing_ok=True)
        downloads._set(did, status="failed", message=f"Start fehlgeschlagen: {msg}"[:300], finished=db.now_iso(),
                       nzb_file=None, nzb_url=None)   # NZB-Link enthaelt den API-Key des Indexers
        db.event("download", tr("Usenet: Start von {0} fehlgeschlagen: {1}", d['title'], msg)[:400], "warn")
        return
    # created = Uebergabe an SABnzbd (poll() wertet "nach 3 min weder in Warteschlange noch Verlauf" daran aus)
    downloads._set(did, nzo_id=nzo, status="queued", message=tr("an SABnzbd übergeben"), created=db.now_iso(), nzb_url=None)
    if d["nzb_file"]:
        Path(d["nzb_file"]).unlink(missing_ok=True)
        downloads._set(did, nzb_file=None)
    db.event("download", tr("An SABnzbd übergeben: {0}", d['title']))
    scheduler.trigger("downloads")


async def grab(token: str, target: Path | None, start: str | None) -> int:
    r = downloads.lookup(token)
    did = _insert(r["title"], r.get("size"), target, start, nzb_url=r["downloadUrl"], indexer=r.get("indexer"))
    if not start:
        await submit(did)
    return did


async def upload(name: str, data: bytes, target: Path | None, start: str | None) -> int:
    if not name.lower().endswith(".nzb"):
        raise UsenetError(tr("{0}: keine .nzb-Datei.", name))
    if len(data) > MAX_NZB or b"<nzb" not in data[:4096].lower():
        raise UsenetError(tr("{0}: keine gültige NZB-Datei.", name))
    folder = settings.data_dir / "nzb"
    folder.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r"[^\w .,()\[\]&+'-]", "_", Path(name).stem)[:150] or "upload"
    path = folder / f"{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S%f')}-{stem}.nzb"
    tmp = path.with_name("." + path.name + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)
    try:
        did = _insert(stem, None, target, start, nzb_file=str(path))
    except UsenetError:
        path.unlink(missing_ok=True)
        raise
    if not start:
        await submit(did)
    return did


async def start_now(did: int) -> None:
    if not db.changed("UPDATE downloads SET start_at=? WHERE id=? AND kind='manual' AND status='scheduled'", (db.now_iso(), did)):
        raise UsenetError(tr("Download ist nicht (mehr) geplant."))
    await submit(did)


async def cancel(did: int) -> None:
    d = db.one("SELECT * FROM downloads WHERE id=? AND kind IN ('manual','add')", (did,))
    if not d:
        raise UsenetError(tr("Download nicht gefunden."))
    if did in _submitting:   # sonst setzte die laufende Uebergabe danach 'queued' und SABnzbd luede trotzdem
        raise UsenetError(tr("Wird gerade an SABnzbd übergeben, gleich noch einmal versuchen."))
    if d["status"] == "scheduled":
        if d["nzb_file"]:
            Path(d["nzb_file"]).unlink(missing_ok=True)
        downloads._set(did, status="cancelled", message=tr("abgebrochen"), finished=db.now_iso(), nzb_file=None, nzb_url=None)
        return
    try:
        await downloads.cancel(did)
    except downloads.DownloadError as e:
        raise UsenetError(str(e)) from None


async def plan(ctx=None) -> str:
    """Faellige geplante Downloads an SABnzbd geben (versteckte Aufgabe, alle 30 s)."""
    due = db.q("SELECT id FROM downloads WHERE kind='manual' AND status='scheduled' AND start_at <= ? ORDER BY start_at, id", (db.now_iso(),))
    for r in due:
        await submit(r["id"])
    return tr("{0} gestartet", len(due)) if due else tr("nichts fällig")


# --- Fertig: verschieben ---------------------------------------------------------------------------------------------
def _unique(dest: Path, is_file: bool) -> Path:
    """Freier Name im Zielordner. Ordner: Zaehler an den ganzen Namen (Release-Namen enthalten Punkte: "Film.2024.1080p"),
    Dateien: vor die Endung."""
    if not dest.exists():
        return dest
    for i in range(2, 1000):
        cand = dest.with_name(f"{dest.stem} ({i}){dest.suffix}" if is_file else f"{dest.name} ({i})")
        if not cand.exists():
            return cand
    raise UsenetError(tr("Kein freier Name für {0} im Zielordner.", dest.name))


def _move(src: Path, target: Path) -> Path:
    target.mkdir(parents=True, exist_ok=True)
    dest = _unique(target / src.name, src.is_file())
    shutil.move(str(src), str(dest))   # gleicher Mount (/media): nur umbenannt
    return dest


def already_moved(d: dict) -> Path | None:
    """Schon verschoben (moved_to gesetzt und vorhanden): nach einem Neustart setzt downloads.recover() 'importing' zurueck,
    poll findet den Verlaufseintrag erneut - der Quellordner ist dann schon weg."""
    p = Path(d["moved_to"]) if d.get("moved_to") else None
    return p if p and p.exists() else None


async def finish(d: dict, storage: Path) -> str:
    """Von downloads._complete aufgerufen, wenn SABnzbd fertig ist."""
    if already_moved(d):
        try:
            await services.sab_delete(d["nzo_id"], history=True)
        except Exception as e:  # noqa: BLE001
            log.warning("SABnzbd-Verlauf nicht bereinigt: %s", e)
        return f"Fertig, liegt in {d['moved_to']}"
    if not d.get("target"):
        try:   # Verlaufseintrag weg, Dateien bleiben im SABnzbd-Ordner
            await services.sab_delete(d["nzo_id"], history=True)
        except Exception as e:  # noqa: BLE001
            log.warning("SABnzbd-Verlauf nicht bereinigt: %s", e)
        downloads._set(d["id"], moved_to=str(storage))
        return tr("Fertig, liegt im SABnzbd-Ordner: {0}", storage)
    downloads._set(d["id"], message=tr("wird verschoben nach {0}", d['target']))
    target = Path(d["target"])
    root = settings.media_dir.resolve()
    if not str(target.resolve()).startswith(str(root) + "/"):
        raise downloads.DownloadError(tr("Zielordner {0} liegt nicht unter {1}", target, settings.media_dir))
    dest = await asyncio.to_thread(_move, storage, target)
    downloads._set(d["id"], moved_to=str(dest))
    try:
        await services.sab_delete(d["nzo_id"], history=True)
    except Exception as e:  # noqa: BLE001
        log.warning("SABnzbd-Verlauf nicht bereinigt: %s", e)
    return tr("Fertig, verschoben nach {0}", dest)


downloads._on_manual = finish
downloads._already_moved = already_moved


# --- Seite -----------------------------------------------------------------------------------------------------------
KEEP_MIN = 15


def rows() -> list[dict]:
    """Geplante, laufende und in den letzten 24 h beendete Downloads des Bereichs (abgebrochene 15 min), aelteste oben:
    neue kommen unten dazu (ruhige Seite)."""
    from datetime import timedelta
    now = datetime.now(timezone.utc)
    # die neuesten 200 (nicht die aeltesten: sonst fehlten bei vielen Uploads gerade die neuen), dann aelteste oben
    # kind 'add': Songs aus "Hinzufuegen" ueber das Usenet
    return [dict(r) for r in reversed(db.q("""SELECT d.*, p.name AS pl_name FROM downloads d LEFT JOIN playlists p ON p.id=d.playlist_id
                                     WHERE d.kind IN ('manual','add') AND (d.status IN ('scheduled','queued','downloading','importing')
                                     OR (d.status<>'cancelled' AND d.finished >= ?) OR (d.status='cancelled' AND d.finished >= ?))
                                     ORDER BY d.id DESC LIMIT 200""", (db.iso(now - timedelta(hours=24)), db.iso(now - timedelta(minutes=KEEP_MIN)))))]


def shown(path: str | None) -> str:
    """Pfad unter MEDIA_DIR so, wie er in der Auswahl steht ("filme/Action"); sonst unveraendert."""
    if not path:
        return ""
    try:
        return str(Path(path).resolve().relative_to(settings.media_dir.resolve()))
    except ValueError:
        return path


def _ctx(**kw) -> dict:
    last = db.kv_get("usenet_target") or ""
    return {"folders": folders(), "target": last, "categories": CATEGORIES, "rows": rows(),
            "prowlarr": bool(settings.prowlarr_api_key), "sab": bool(settings.sabnzbd_api_key), "now_iso": db.now_iso(), **kw}


# Die Seite wartet hoechstens so lange auf Radarr/Sonarr (je 20 s Timeout); haengen sie, kommt die Karte leer und laedt sich nach
VIDEO_PAGE_WAIT = 3.0


@router.get("/usenet", response_class=HTMLResponse)
async def usenet_page(request: Request):
    vq, err, lazy = [], None, False
    if video_on():
        try:
            vq, err = await asyncio.wait_for(video_queue(), VIDEO_PAGE_WAIT)
        except asyncio.TimeoutError:
            lazy = True
    return render(request, "usenet.html", **_ctx(video_on=video_on(), vq=vq, vq_error=err, vq_lazy=lazy))


async def video_queue() -> tuple[list[dict], str | None]:
    """Warteschlangen von Radarr und Sonarr (auch AltMount), fuer die Karte "Filme & Serien" der Usenet-Seite. Beide gleichzeitig."""
    from . import arr, video
    kinds = [(kind, label) for kind, label in (("movie", tr("Film")), ("series", tr("Serie"))) if arr.get(kind).configured]
    results = await asyncio.gather(*(video.queue(kind) for kind, _ in kinds), return_exceptions=True)
    out, errors = [], []
    for (kind, label), res in zip(kinds, results):
        if isinstance(res, BaseException):   # Radarr/Sonarr kurz weg: die Karte nennt den Grund
            if not isinstance(res, Exception):
                raise res
            errors.append(f"{arr.get(kind).name}: {res}"[:160])
        else:
            out += [{**q, "kind": kind, "label": label} for q in res]
    return out, "; ".join(errors) or None


def video_on() -> bool:
    from . import arr
    return arr.radarr.configured or arr.sonarr.configured


@router.get("/_usenet/video", response_class=HTMLResponse)
async def usenet_video(request: Request):
    q, err = await video_queue()
    return render(request, "_usenet_video.html", vq=q, vq_error=err)


@router.get("/_usenet/downloads", response_class=HTMLResponse)
async def usenet_downloads(request: Request):
    return render(request, "_usenet_downloads.html", rows=rows(), now_iso=db.now_iso())


def _list(request: Request, did: int | None = None, note=None):
    return render(request, "_usenet_downloads.html", rows=rows(), just=did, row_flash=note, now_iso=db.now_iso())


@router.post("/usenet/search", response_class=HTMLResponse)
async def usenet_search(request: Request):
    form = await request.form()
    q, cat = str(form.get("q") or "").strip()[:200], str(form.get("cat") or "")
    if len(q) < 2:
        return render(request, "_usenet_results.html", results=[], flash=("Bitte einen Suchbegriff eingeben.", "warn"))
    cats = [int(cat)] if cat in CATEGORIES and cat else None
    try:
        res = downloads.remember(await services.prowlarr_search(q, categories=cats))
    except Exception as e:  # noqa: BLE001 - Prowlarr weg, Zeitueberschreitung
        return render(request, "_usenet_results.html", results=[], flash=(tr("Suche fehlgeschlagen: {0}", e)[:300], "warn"))
    res.sort(key=lambda r: -(r.get("size") or 0) if form.get("sort") == "size" else 0)
    return render(request, "_usenet_results.html", results=res, q=q,
                  flash=None if res else (tr("Keine Treffer für „{0}“ ({1}).", q, CATEGORIES.get(cat, 'Alle')), "info"))


@router.post("/usenet/grab", response_class=HTMLResponse)
async def usenet_grab(request: Request):
    form = await request.form()
    try:
        target, start = _options(form)
        did = await grab(str(form.get("token") or ""), target, start)
        d = db.one("SELECT status, message FROM downloads WHERE id=?", (did,))
        ok = d["status"] != "failed"
        text = tr("Geplant für {0}", _local(start)) if start else d["message"]
        resp = render(request, "_add_done.html", ok=ok, text=text)
    except (UsenetError, downloads.DownloadError) as e:
        resp = render(request, "_add_done.html", ok=False, text=str(e))
    resp.headers["HX-Trigger"] = "usenet-changed"
    return resp


@router.post("/usenet/upload", response_class=HTMLResponse)
async def usenet_upload(request: Request):
    form = await request.form()
    files = [f for f in form.getlist("nzb") if getattr(f, "filename", "")]
    if not files:
        return render(request, "_usenet_upload_note.html", note=(tr("Keine Datei ausgewählt."), "warn"))
    try:
        target, start = _options(form)
    except UsenetError as e:
        return render(request, "_usenet_upload_note.html", note=(str(e), "warn"))
    ok, errors = 0, []
    for f in files:
        try:
            await upload(f.filename, await f.read(MAX_NZB + 1), target, start)   # groesser: upload() lehnt ab
            ok += 1
        except UsenetError as e:
            errors.append(str(e))
    text = ((tr("1 Datei") if ok == 1 else tr("{0} Dateien", ok)) + " "
            + (tr("geplant für {0}", _local(start)) if start else tr("an SABnzbd übergeben"))) if ok else ""
    text += (" · " if text and errors else "") + " · ".join(errors)
    resp = render(request, "_usenet_upload_note.html", note=(text, "ok" if ok and not errors else "warn"))
    resp.headers["HX-Trigger"] = "usenet-changed"
    return resp


@router.post("/usenet/{did:int}/start", response_class=HTMLResponse)
async def usenet_start(request: Request, did: int):
    try:
        await start_now(did)
        d = db.one("SELECT status, message FROM downloads WHERE id=?", (did,))
        return _list(request, did, (tr("gestartet"), "ok") if d["status"] != "failed" else (d["message"], "warn"))
    except UsenetError as e:
        return _list(request, did, (str(e), "warn"))


@router.post("/usenet/{did:int}/cancel", response_class=HTMLResponse)
async def usenet_cancel(request: Request, did: int):
    try:
        await cancel(did)
        return _list(request, did, (tr("abgebrochen"), "ok"))
    except UsenetError as e:
        return _list(request, did, (str(e), "warn"))


def _local(iso: str | None) -> str:
    from .web import f_local
    return f_local(iso) if iso else "sofort"


scheduler.register(scheduler.Job("usenet-plan", "Geplante Usenet-Downloads starten", plan, every=30, at_start=True, hidden=True))
