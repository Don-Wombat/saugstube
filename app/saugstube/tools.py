"""Externe Werkzeuge: yt-dlp im eigenen venv (/data/venv) und die Programme aus dem Image (ffmpeg, fpcalc, node).

yt-dlp muss aktuell bleiben (YouTube aendert oft etwas): beim Start installieren, falls es fehlt, und taeglich
"pip install -U". Das venv liegt auf dem Daten-Volume, ein Image-Rebuild ist dafuer nicht noetig.
"""
import asyncio
import logging
import shutil
import sys

from . import db, scheduler
from .config import settings
from .i18n import tr

log = logging.getLogger("saugstube.tools")
YTDLP_SPEC = "yt-dlp[default]"   # mit mutagen, websockets, brotli, certifi und yt-dlp-ejs (JS challenges via Node.js)
_lock = asyncio.Lock()


async def run(*args: str, timeout: float = 600) -> tuple[int, str]:
    """Programm ohne Shell starten, Ausgabe (stdout+stderr) zusammen zurueck. Argumente immer als Liste, nie als Text."""
    proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        proc.kill()
        await proc.wait()
        raise
    return proc.returncode, out.decode("utf-8", "replace")


def ytdlp_bin() -> str:
    return str(settings.venv_dir / "bin" / "yt-dlp")


async def ensure_ytdlp(update: bool = False) -> str:
    """venv anlegen, yt-dlp installieren bzw. aktualisieren. Gibt die Version zurueck."""
    async with _lock:
        py = settings.venv_dir / "bin" / "python"
        # bin/pip entsteht erst nach ensurepip: fehlt es, war das Anlegen unterbrochen (bin/python gibt es dann schon)
        if not py.exists() or not (settings.venv_dir / "bin" / "pip").exists():
            log.info("Lege venv fuer yt-dlp an: %s", settings.venv_dir)
            rc, out = await run(sys.executable, "-m", "venv", "--clear", str(settings.venv_dir))
            if rc:
                raise RuntimeError(f"venv anlegen fehlgeschlagen: {out.strip()[-300:]}")
        if update or not (settings.venv_dir / "bin" / "yt-dlp").exists():
            rc, out = await run(str(py), "-m", "pip", "install", "-q", "--disable-pip-version-check", "--no-cache-dir", "-U", YTDLP_SPEC)
            if rc:
                raise RuntimeError(f"pip install {YTDLP_SPEC} fehlgeschlagen: {out.strip()[-300:]}")
        rc, out = await run(ytdlp_bin(), "--version", timeout=60)
        if rc:
            raise RuntimeError(tr("yt-dlp startet nicht: {0}", out.strip()[-300:]))
        version = out.strip().splitlines()[-1]
        old = db.kv_get("ytdlp_version")
        db.kv_set("ytdlp_version", version)
        if old and old != version:
            db.event("ytdlp", tr("yt-dlp aktualisiert: {0} → {1}", old, version))
        return version


async def _job_update(ctx: scheduler.Ctx) -> str:
    ctx.progress(None, "pip install -U yt-dlp")
    return f"yt-dlp {await ensure_ytdlp(update=True)}"


scheduler.register(scheduler.Job("ytdlp-update", "yt-dlp aktualisieren", _job_update, every=24 * 3600, at_start=True))


def _first_line(args: list[str]) -> str | None:
    import subprocess
    try:
        out = subprocess.run(args, capture_output=True, text=True, timeout=10).stdout or ""
    except (OSError, subprocess.SubprocessError):
        return None
    return (out.strip().splitlines() or [""])[0][:80] or None


def image_tools() -> list[dict]:
    """Programme aus dem Image und ihre Version (fuer die Uebersicht; einmal beim Start ermittelt)."""
    found = []
    for name, args in (("ffmpeg", ["-version"]), ("fpcalc", ["-version"]), ("node", ["--version"])):
        path = shutil.which(name)
        found.append({"name": name, "ok": bool(path), "version": _first_line([path, *args]) if path else None})
    return found
