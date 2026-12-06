"""Hint about new releases: once a day the latest GitHub release is compared with the running version.

Only the public GitHub API is asked (no data is sent besides the request itself). UPDATE_CHECK=false turns it off.
The result shows on the System page; a new version is written to the events once.
"""
import logging
import re

import httpx

from . import db, scheduler
from .config import settings
from .i18n import tr
from .web import APP_VERSION

log = logging.getLogger("saugstube.updates")
REPO = "Don-Wombat/saugstube"
API = f"https://api.github.com/repos/{REPO}/releases/latest"
KV = "update"


def _parts(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", v.split("-")[0])[:3]) or (0,)


def newer(latest: str, current: str = APP_VERSION) -> bool:
    return _parts(latest) > _parts(current)


def available() -> dict | None:
    """{'version', 'url'} when GitHub has a newer release than the running one, else None."""
    st = db.kv_get(KV) or {}
    if not settings.update_check or not st.get("version") or not newer(st["version"]):
        return None
    return {"version": st["version"], "url": st.get("url") or f"https://github.com/{REPO}/releases"}


async def check(ctx: scheduler.Ctx) -> str:
    if not settings.update_check:
        return tr("aus (UPDATE_CHECK=false)")
    async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=5.0), headers={"Accept": "application/vnd.github+json",
                                                                                   "User-Agent": "saugstube-update-check"}) as c:
        r = await c.get(API)
    if r.status_code == 404:
        return tr("noch kein Release")
    r.raise_for_status()
    body = r.json()
    version = str(body.get("tag_name") or "").lstrip("v")
    old = (db.kv_get(KV) or {}).get("version")
    db.kv_set(KV, {"version": version, "url": body.get("html_url"), "checked": db.now_iso()})
    if newer(version):
        if version != old:
            db.event("update", tr("Neue Version {0} verfügbar (läuft: {1})", version, APP_VERSION))
        return tr("neue Version {0}", version)
    return tr("aktuell ({0})", APP_VERSION)


scheduler.register(scheduler.Job("update-check", "Nach neuer Version suchen", check, every=24 * 3600, first_delay=300, hidden=True))
