"""MusicBrainz: auf welchen Alben ist ein Song erschienen? Fuer den Upgrade-Rueckfall: findet die Suche nach
"Kuenstler Titel" im Usenet nichts, wird nach "Kuenstler Album" gesucht (Musik liegt im Usenet meist nur als ganzes Album).

Regeln von MusicBrainz: hoechstens 1 Anfrage je Sekunde, eigener User-Agent (ohne persoenliche Daten).

Ueberarbeitet 2026-11-10 (Auswertung: bei 318 Titeln ohne Treffer lief die Album-Suche fast nie):
- MusicBrainz antwortet oft mit 503 ("server is currently busy"). Das galt als "kein Album bekannt", der Titel war dann
  30 Tage erledigt. Jetzt: mehrere Versuche mit Pause, danach Unavailable (der Scan sucht den Titel am naechsten Tag erneut).
- Antworten liegen in der Tabelle mb_albums (Treffer 180 Tage, leere 30 Tage): "Alle neu scannen" fragt nicht alles erneut.
- Gesucht wird mit dem Hauptkuenstler ("JAŸ-Z, Alicia Keys" kennt MusicBrainz so nicht), dann mit der vollen Angabe.
"""
import asyncio
import json
import logging
import time
from datetime import datetime, timedelta, timezone

import httpx

from . import db

log = logging.getLogger("saugstube.musicbrainz")
URL = "https://musicbrainz.org/ws/2/recording"
UA = "Saugstube/0.11 (self-hosted music manager; https://github.com/Don-Wombat/saugstube)"
_lock = asyncio.Lock()
_last = 0.0
RETRY_WAITS = (2.0, 5.0, 10.0)      # Pausen vor dem 2., 3., 4. Versuch bei 503/Netzfehler
CACHE_DAYS_HIT, CACHE_DAYS_EMPTY = 180, 30


class Unavailable(RuntimeError):
    """MusicBrainz nicht erreichbar oder ueberlastet: die Antwort ist unbekannt, nicht "kein Album"."""


def _q(s: str) -> str:
    return (s or "").replace('"', " ").replace("\\", " ").strip()


def _key(artist: str, title: str) -> str:
    return f"{artist.strip().lower()}\x1f{title.strip().lower()}"


def _cached(key: str) -> list[str] | None:
    row = db.one("SELECT albums, fetched FROM mb_albums WHERE key=?", (key,))
    if not row:
        return None
    albums = json.loads(row["albums"])
    age = datetime.now(timezone.utc) - timedelta(days=CACHE_DAYS_HIT if albums else CACHE_DAYS_EMPTY)
    return albums if row["fetched"] >= db.iso(age) else None


async def _fetch(query: str) -> dict:
    """Eine Anfrage, hoechstens 1 je Sekunde; bei 503/Netzfehler erneut (RETRY_WAITS), danach Unavailable."""
    global _last
    async with _lock:
        last_error = ""
        for wait_before in (0.0, *RETRY_WAITS):
            await asyncio.sleep(max(wait_before, 1.1 - (time.monotonic() - _last)))
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=5.0), headers={"User-Agent": UA}) as c:
                    r = await c.get(URL, params={"query": query, "fmt": "json", "limit": 25})
                if r.status_code in (429, 502, 503, 504):
                    last_error = f"HTTP {r.status_code}"
                    continue
                r.raise_for_status()
                return r.json()
            except (httpx.HTTPError, ValueError) as e:
                last_error = str(e) or type(e).__name__
            finally:
                _last = time.monotonic()
        raise Unavailable(last_error)


def _albums(data: dict) -> list[str]:
    """Offizielle Alben/EPs aus einer Antwort, aelteste zuerst. Sampler, Live, Soundtrack, Remix-Alben zaehlen nicht."""
    found: list[tuple[str, str]] = []
    for rec in data.get("recordings") or []:
        if (rec.get("score") or 0) < 80:
            continue
        for rel in rec.get("releases") or []:
            rg = rel.get("release-group") or {}
            if rel.get("status") not in (None, "Official") or rg.get("primary-type") not in ("Album", "EP"):
                continue
            if rg.get("secondary-types"):   # Compilation, Live, Soundtrack, Remix ... nicht als Quelle des Originals
                continue
            found.append((rel.get("date") or "9999", rel.get("title") or ""))
    out: list[str] = []
    for _, t in sorted(found):
        if t and t.lower() not in (x.lower() for x in out):
            out.append(t)
    return out


async def albums_for(artist: str, title: str, limit: int = 3, also_artist: str = "") -> list[str]:
    """Offizielle Alben/EPs mit diesem Song, aelteste zuerst (meist das Original-Album). Leer = MusicBrainz kennt keins.
    also_artist: zweite Schreibweise (volle Kuenstlerangabe), falls die erste nichts findet. Unavailable bei Stoerung."""
    if not artist or not title:
        return []
    key = _key(artist, title)
    hit = _cached(key)
    if hit is not None:
        return hit[:limit]
    albums: list[str] = []
    for a in dict.fromkeys(x for x in (artist, also_artist) if x):
        # in der Suche auf Alben/EPs eingrenzen (sonst fuellen Singles die Trefferliste); Sampler, Live usw. sortiert der Code aus.
        # "NOT secondarytype:..." in der Anfrage liess MusicBrainz 0 Treffer liefern (2026-11-08 geprueft).
        query = f'recording:"{_q(title)}" AND artist:"{_q(a)}" AND (primarytype:album OR primarytype:ep)'
        try:
            albums = _albums(await _fetch(query))
        except Unavailable as e:
            log.warning("MusicBrainz %r: %s", query, e)
            raise
        if albums:
            break
    db.ex("INSERT INTO mb_albums(key, albums, fetched) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET albums=excluded.albums, fetched=excluded.fetched",
          (key, json.dumps(albums[:10], ensure_ascii=False), db.now_iso()))
    return albums[:limit]
