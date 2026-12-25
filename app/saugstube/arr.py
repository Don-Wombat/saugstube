"""Radarr und Sonarr (API v3): Bibliothek, Suche, Hinzufuegen, Warteschlange, Ueberwachen, Suche anstossen, Entfernen.

Saugstube spricht direkt mit Radarr/Sonarr (Containername im proxy-net, API-Key in der .env). Seerr wird abgeloest (Entscheidung 2026-12-04);
Downloads gehen wie bisher ueber die Indexer und SABnzbd von Radarr/Sonarr.
"""
import hashlib
import logging
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx

from .config import settings
from .i18n import tr

log = logging.getLogger("saugstube.arr")
TIMEOUT = httpx.Timeout(20.0, connect=5.0)
POSTER_HOSTS = ("image.tmdb.org", "artworks.thetvdb.com", "thetvdb.com", "assets.fanart.tv",   # Bilder aus der Suche
                "lh3.googleusercontent.com", "yt3.googleusercontent.com", "i.ytimg.com", "yt3.ggpht.com",   # Cover von YouTube Music (Entdecken)
                "imagecache.lidarr.audio", "images.lidarr.audio")   # album covers from Lidarr's search
POSTER_MAX_AGE = 7 * 86400


class ArrError(RuntimeError):
    pass


class Arr:
    def __init__(self, kind: str) -> None:
        self.kind = kind   # movie | series

    @property
    def name(self) -> str:
        return "Radarr" if self.kind == "movie" else "Sonarr"

    @property
    def base(self) -> str:
        return (settings.radarr_url if self.kind == "movie" else settings.sonarr_url).rstrip("/")

    @property
    def key(self) -> str:
        return settings.radarr_api_key if self.kind == "movie" else settings.sonarr_api_key

    @property
    def configured(self) -> bool:
        return bool(self.key)

    async def call(self, method: str, path: str, **kw):
        if not self.key:
            raise ArrError(tr("{0}: API-Key fehlt ({1}_API_KEY)", self.name, 'RADARR' if self.kind == 'movie' else 'SONARR'))
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT) as c:
                r = await c.request(method, f"{self.base}/api/v3/{path}", headers={"X-Api-Key": self.key}, **kw)
        except httpx.HTTPError as e:   # nicht erreichbar, Zeitueberschreitung: die Routen fangen nur ArrError
            raise ArrError(tr("{0} nicht erreichbar ({1})", self.name, type(e).__name__)) from None
        if r.status_code == 401:
            raise ArrError(tr("{0}: API-Key falsch (401)", self.name))
        if r.status_code >= 400:
            try:
                body = r.json()
                msg = body[0].get("errorMessage") if isinstance(body, list) and body else (body.get("message") if isinstance(body, dict) else "")
            except (ValueError, AttributeError):   # kein JSON bzw. Liste ohne Objekte
                msg = r.text[:200]
            raise ArrError(f"{self.name}: {msg or f'HTTP {r.status_code}'}")
        try:
            return r.json() if r.content else None
        except ValueError:   # 200 mit HTML (Login-/Fehlerseite eines Proxys): Routen fangen nur ArrError
            raise ArrError(f"{self.name}: unerwartete Antwort (kein JSON)") from None

    async def status(self) -> str:
        return (await self.call("GET", "system/status")).get("version", "?")

    async def library(self) -> list[dict]:
        return await self.call("GET", self.kind)

    async def lookup(self, term: str) -> list[dict]:
        return await self.call("GET", f"{self.kind}/lookup", params={"term": term})

    async def profiles(self) -> list[dict]:
        return await self.call("GET", "qualityprofile")

    async def roots(self) -> list[dict]:
        return await self.call("GET", "rootfolder")

    async def queue(self) -> list[dict]:
        extra = {"includeMovie": "true"} if self.kind == "movie" else {"includeSeries": "true", "includeEpisode": "true"}
        body = await self.call("GET", "queue", params={"pageSize": 2000, **extra})   # Sonarr: ein Eintrag je Folge, 200 schnitt grosse Staffeln ab
        return (body or {}).get("records") or []

    async def tag_id(self, label: str) -> int:
        """ID eines Tags (z. B. "stream" fuer AltMount); fehlt er, wird er angelegt."""
        for t in await self.call("GET", "tag") or []:
            if (t.get("label") or "").lower() == label.lower():
                return t["id"]
        return (await self.call("POST", "tag", json={"label": label}))["id"]

    async def stream_problems(self, label: str) -> list[str]:
        """Warnungen zur AltMount-Zuordnung (nur lesend). AltMount soll nur Eintraege mit dem Tag `label` laden: ein Download-Client
        ohne Tag ist in Radarr/Sonarr fuer ALLES zustaendig, und mit Prioritaet 1 vor SABnzbd laedt AltMount dann jeden Titel
        (auch ohne Haekchen gestreamt, fehlende Artikel ohne PAR2-Reparatur). Ein Indexer mit fest eingetragenem
        Download-Client uebergeht die Tags ebenso. Erkannt wird AltMount an Name oder Host. STREAM_TAG leer: keine Pruefung."""
        if not label:
            return []
        tags = {t["id"]: (t.get("label") or "").lower() for t in await self.call("GET", "tag") or []}
        alt = {}
        for c in await self.call("GET", "downloadclient") or []:
            host = next((str(f.get("value") or "") for f in c.get("fields") or [] if f.get("name") == "host"), "")
            if "altmount" in f"{c.get('name', '')} {host}".lower():
                alt[c["id"]] = c
        out = []
        for c in alt.values():
            if not c.get("enable", True):
                continue
            mine = [tags.get(t) or f"#{t}" for t in c.get("tags") or []]   # #<id>: Tag geloescht, Verweis haengt noch
            other = [m for m in mine if m != label.lower()]
            if not mine:
                out.append(tr("Download-Client „{0}“ ohne Tag „{1}“: lädt alles über AltMount", c.get('name'), label))
            elif len(other) == len(mine):
                out.append(tr("Download-Client „{0}“ hat Tag {1} statt „{2}“", c.get('name'), ', '.join(mine), label))
            elif other:   # Radarr/Sonarr nehmen den Client, sobald EIN Tag passt: auch Titel nur mit 4k liefen ueber AltMount
                out.append(tr("Download-Client „{0}“ hat neben „{1}“ auch Tag {2}: lädt auch diese Titel über AltMount", c.get('name'), label, ', '.join(other)))
        active = {k: c for k, c in alt.items() if c.get("enable", True)}   # abgeschalteter Client laedt nichts, auch nicht per Indexer
        if active:
            for i in await self.call("GET", "indexer") or []:
                if i.get("downloadClientId") in active:
                    out.append(tr("Indexer „{0}“ lädt fest über „{1}“", i.get('name'), active[i['downloadClientId']].get('name')))
        return out

    async def add(self, item: dict, profile_id: int, root: str, search: bool = True, tags: list[int] | None = None) -> dict:
        """Eintrag aus der Suche (lookup) mit Profil und Ordner anlegen und gleich suchen lassen."""
        body = {k: v for k, v in item.items() if k not in ("id",)}
        body.update(qualityProfileId=profile_id, rootFolderPath=root, monitored=True)
        if tags:
            body["tags"] = sorted(set((body.get("tags") or []) + tags))
        if self.kind == "movie":
            body.setdefault("minimumAvailability", "released")
            body["addOptions"] = {"searchForMovie": search, "monitor": "movieOnly"}
        else:
            body.setdefault("seasonFolder", True)
            body["addOptions"] = {"searchForMissingEpisodes": search, "monitor": "all"}
        return await self.call("POST", self.kind, json=body)

    @staticmethod
    def _season_list(seasons: list[dict], chosen: set[int], shown: set[int] | None = None, keep: bool = False) -> list[dict]:
        """monitored-Flags der Sonarr-Staffeln nach der Auswahl. shown: die zur Wahl gezeigten Staffeln (Nummern von TMDB).
        Sonarr zaehlt nach TVDB, das teilt manche Serien (Anime, Jahres-Staffeln) anders auf: Staffeln, die TMDB nicht kennt,
        bleiben bei einer vorhandenen Serie (keep) unveraendert und werden bei einer neuen ueberwacht, wenn alle gezeigten
        gewaehlt sind ("alle"). Specials (0) nur, wenn ausdruecklich gewaehlt."""
        all_on = bool(shown) and shown <= chosen
        out = []
        for x in seasons or []:
            n = x.get("seasonNumber")
            if shown is None or n in shown or n in chosen:
                mon = n in chosen
            elif keep:
                mon = bool(x.get("monitored"))
            else:
                mon = bool(n) and all_on
            out.append({**x, "monitored": mon})
        return out

    async def add_series(self, item: dict, profile_id: int, root: str, chosen: set[int], future: bool, search: bool = True,
                         tags: list[int] | None = None, shown: set[int] | None = None) -> dict:
        """Serie mit ausgewaehlten Staffeln anlegen (Entdecken). Wie Overseerr/Seerr: Staffeln mit monitored-Flag, addOptions ohne
        "monitor" (sonst ueberschreibt Sonarr die Auswahl), die Suche betrifft dann nur ueberwachte Folgen."""
        body = {k: v for k, v in item.items() if k not in ("id",)}
        body.update(qualityProfileId=profile_id, rootFolderPath=root, monitored=True, seasonFolder=True,
                    seasons=self._season_list(item.get("seasons") or [], chosen, shown), monitorNewItems="all" if future else "none")
        if tags:
            body["tags"] = sorted(set((body.get("tags") or []) + tags))
        body["addOptions"] = {"ignoreEpisodesWithFiles": True, "searchForMissingEpisodes": search}
        return await self.call("POST", "series", json=body)

    async def set_seasons(self, series_id: int, chosen: set[int], future: bool, search: bool = True,
                          shown: set[int] | None = None) -> dict:
        """Staffelauswahl einer vorhandenen Serie: Sonarr setzt die Folgen passend zur Staffel (wie der Lesezeichen-Knopf in
        Sonarr). Danach Suche nach den ueberwachten Folgen, aber nur, wenn eine Staffel dazukam (nur abwaehlen sucht nicht).
        Im Ergebnis steht unter "_searched", ob gesucht wurde."""
        item = await self.call("GET", f"series/{series_id}")
        before = {x.get("seasonNumber") for x in item.get("seasons") or [] if x.get("monitored")}
        item["seasons"] = self._season_list(item.get("seasons") or [], chosen, shown, keep=True)
        after = {x.get("seasonNumber") for x in item["seasons"] if x.get("monitored")}
        item["monitored"] = bool(after) or future
        item["monitorNewItems"] = "all" if future else "none"
        out = await self.call("PUT", f"series/{series_id}", json=item)
        searched = bool(search and after - before)
        if searched:
            await self.call("POST", "command", json={"name": "SeriesSearch", "seriesId": series_id})
        return {**(out or {}), "_searched": searched}

    async def item(self, item_id: int) -> dict:
        return await self.call("GET", f"{self.kind}/{item_id}")

    async def commands(self) -> list[dict]:
        return await self.call("GET", "command") or []

    async def stage(self, item_id: int, added_at: float | None = None) -> dict:
        """Wo steckt die Anfrage gerade? Stufen: 0 angelegt · 1 Suche (Prowlarr) · 2 Download (SABnzbd) · 3 Import · 4 fertig.
        done=True: nichts mehr zu verfolgen (fertig oder Suche ohne Treffer)."""
        it = await self.item(item_id)
        title = it.get("title")
        if self.kind == "movie":
            have, total = (1 if it.get("hasFile") else 0), 1
        else:
            st = it.get("statistics") or {}
            have, total = st.get("episodeFileCount") or 0, st.get("episodeCount") or 0
        recs = [r for r in await self.queue() if (r.get("movieId") if self.kind == "movie" else r.get("seriesId")) == item_id]
        if recs:
            size = sum(r.get("size") or 0 for r in recs)
            left = sum(r.get("sizeleft") or 0 for r in recs)
            states = {r.get("trackedDownloadState") for r in recs}
            pct = round(100 * (1 - left / size)) if size else None
            if states & {"importPending", "importing", "importBlocked"}:
                return {"step": 3, "label": f"{self.name}: Import", "pct": pct, "title": title, "done": False,
                        "detail": tr("Import blockiert, bitte in {0} prüfen", self.name) if "importBlocked" in states else ""}
            extra = f" · {len(recs)} Downloads" if len(recs) > 1 else ""
            return {"step": 2, "label": f"SABnzbd: Download {pct if pct is not None else '?'} %{extra}", "pct": pct, "title": title, "done": False, "detail": ""}
        if total and have >= total:
            return {"step": 4, "label": "Fertig", "pct": 100, "title": title, "done": True, "detail": ""}
        if have:
            return {"step": 4, "label": tr("{0}/{1} Folgen vorhanden", have, total), "pct": round(100 * have / total), "title": title, "done": True,
                    "detail": tr("{0} lädt fehlende Folgen, sobald sie verfügbar sind", self.name)}
        name = "MoviesSearch" if self.kind == "movie" else "SeriesSearch"
        running = [c for c in await self.commands() if c.get("name") == name and c.get("status") in ("queued", "started")
                   and (item_id in ((c.get("body") or {}).get("movieIds") or []) or (c.get("body") or {}).get("seriesId") == item_id)]
        if running or (added_at and time.time() - added_at < 90):
            return {"step": 1, "label": tr("Prowlarr: Suche läuft"), "pct": None, "title": title, "done": False, "detail": ""}
        return {"step": 1, "label": tr("Keine passende Veröffentlichung gefunden"), "pct": None, "title": title, "done": True,
                "detail": tr("{0} sucht regelmäßig weiter (RSS); manuell: Lupe in der Bibliothek", self.name)}

    async def set_monitored(self, item_id: int, monitored: bool) -> None:
        item = await self.call("GET", f"{self.kind}/{item_id}")
        item["monitored"] = monitored
        await self.call("PUT", f"{self.kind}/{item_id}", json=item)

    async def search(self, item_id: int) -> None:
        cmd = {"name": "MoviesSearch", "movieIds": [item_id]} if self.kind == "movie" else {"name": "SeriesSearch", "seriesId": item_id}
        await self.call("POST", "command", json=cmd)

    async def delete(self, item_id: int, delete_files: bool) -> None:
        await self.call("DELETE", f"{self.kind}/{item_id}", params={"deleteFiles": str(delete_files).lower(), "addImportExclusion": "false"})

    async def poster(self, item_id: int) -> bytes:
        if not self.key:
            raise ArrError(tr("kein API-Key"))
        async with httpx.AsyncClient(timeout=TIMEOUT) as c:
            r = await c.get(f"{self.base}/api/v3/mediacover/{item_id}/poster-250.jpg", headers={"X-Api-Key": self.key})
        if r.status_code != 200 or not r.headers.get("content-type", "").startswith("image/"):
            raise ArrError(tr("kein Poster"))
        return r.content


radarr, sonarr = Arr("movie"), Arr("series")


def get(kind: str) -> Arr:
    if kind in ("movie", "filme"):
        return radarr
    if kind in ("series", "serien"):
        return sonarr
    raise ArrError("unbekannte Art")


# --- Poster-Zwischenspeicher (der Browser laedt nichts von fremden Bildservern) ---------------------------
def _poster_dir() -> Path:
    d = settings.data_dir / "posters"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _fresh(p: Path) -> bool:
    return p.is_file() and time.time() - p.stat().st_mtime < POSTER_MAX_AGE


async def poster_file(kind: str, item_id: int) -> Path:
    p = _poster_dir() / f"{kind}-{int(item_id)}.jpg"
    if not _fresh(p):
        data = await get(kind).poster(item_id)
        tmp = p.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(p)
    return p


def remote_allowed(url: str) -> bool:
    u = urlparse(url or "")
    return u.scheme == "https" and (u.hostname or "") in POSTER_HOSTS


async def remote_poster_file(url: str) -> Path:
    if not remote_allowed(url):
        raise ArrError(tr("Bildquelle nicht erlaubt"))
    p = _poster_dir() / f"r-{hashlib.sha1(url.encode()).hexdigest()}.jpg"
    if not _fresh(p):
        async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=False) as c:
            r = await c.get(url)
        if r.status_code != 200 or not r.headers.get("content-type", "").startswith("image/") or len(r.content) > 3_000_000:
            raise ArrError(tr("kein Bild"))
        tmp = p.with_suffix(".tmp")
        tmp.write_bytes(r.content)
        tmp.replace(p)
    return p


def poster_url(item: dict) -> str | None:
    for img in item.get("images") or []:
        if img.get("coverType") == "poster" and img.get("remoteUrl"):
            # TMDB liefert jede Groesse: kleine Fassung statt Original (~500 KB je Poster)
            return img["remoteUrl"].replace("image.tmdb.org/t/p/original/", "image.tmdb.org/t/p/w185/")
    return None
