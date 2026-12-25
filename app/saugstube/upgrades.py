"""Upgrade-Scan (Phase 4): fuer verlustbehaftete Titel aus YouTube/SoundCloud bessere Fassungen im Usenet finden,
vorab laden, pruefen und erst nach Freigabe ersetzen.

Scan (Aufgabe "upgrade-scan", taeglich und von Hand): je Lauf hoechstens UPGRADE_BATCH Titel der Stufe <= 2, die noch nie
oder vor mehr als UPGRADE_RECHECK_DAYS Tagen gesucht wurden ("Alle neu scannen": alle). Kuenstler/Titel erkennen, suchen in
drei Stufen (search_track: Kuenstler + Titel, Album laut MusicBrainz, nur Titel), Treffer bewerten (upmatch.py: Format auch
aus der Kategorie, unbekanntes Format erlaubt, andere Fassung/anderer Interpret ausgeschlossen). Bester Treffer wird
geladen, solange das Staging unter UPGRADE_STAGING_GB bleibt; das Ergebnis je Titel steht in tracks.upgrade_note.
Scheitert ein Kandidat (nicht im Release, nicht besser, Download kaputt), sucht retry_track sofort den naechsten.
Fertig geladen (downloads.py ruft on_download_complete): Titel im Release finden (nur Stuecke in der gesuchten Fassung,
Interpret laut Tags muss passen), Fingerabdruck mit der jetzigen Datei
vergleichen (unter UPGRADE_FP_REJECT: andere Aufnahme, verwerfen und naechsten Kandidaten suchen), Spektrum pruefen (falsches
FLAC), Hoerproben. Danach wartet der Kandidat auf der Seite Upgrades.
Ersetzen: ganzes Album nach Saugstube-Alben (FLAC -> Opus 256), Playlist-Eintrag zeigt auf den Albumtitel, alte Datei in den
Papierkorb (14 Tage rueckgaengig zu machen: undo). Stern und Bewertung nimmt navidrome_marks mit; Wiedergabezahlen haengen in
Navidrome an der alten Datei und gehen verloren (andere Datei, anderes Album; die API kann sie nicht setzen).
Album-Mitnahme (take_along, _take_from): ein vorhandenes Release (Staging oder Saugstube-Alben) liefert Vorschlaege fuer
weitere Titel ohne neuen Download. Indexer-Ausfall: leere Antworten bei gesperrten Indexern zaehlen nicht als "keine
Treffer", alle gesperrt oder SCAN_MAX_FAILS Fehler in Folge brechen den Scan ab.
"""
import asyncio
import logging
import re
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import albums, analysis, db, downloads, library, musicbrainz, navidrome_marks, quality, scheduler, services, sync, upmatch
from .config import settings
from .i18n import tr

log = logging.getLogger("saugstube.upgrades")
OPEN = ("downloading", "ready", "replacing", "checking")   # checking: Album-Mitnahme prueft gerade
BY_HAND = "von Hand gewählt"   # upgrades.message eines von Hand gewaehlten Releases (keine Kuenstler-Pruefung)
DECIDED = ("replaced", "rejected", "never")
FP_REJECTED = "andere Aufnahme"   # Anfang der Meldung eines automatisch verworfenen Kandidaten (UPGRADE_FP_REJECT)


def _base_title(artist: str, title: str) -> str:
    """Titel ohne Kuenstlernamen und ohne Klammerzusaetze (Regel in upmatch.base_title)."""
    return upmatch.base_title(artist, title)


# Releases, die nicht vom Kuenstler selbst sind oder eine andere Darbietung: Tribute, Cover, Karaoke, Instrumental ...
OTHER_ACT = re.compile(r"tribute|karaok|originally performed|made (famous|popular)|in the style of|instrumental|\binstr\b|"
                       r"nightcore|sped[ -]?up|slowed|string quartet|piano (version|cover|tribute)|lullaby|8[ -]?bit|cover version|"
                       r"\bcovers?\b|workout|orchestra(l)? (version|tribute)|acoustic version|re-?recorded|backing track|minus one|"
                       r"sing[ -]?a?[ -]?long|playback|\bmidi\b|ringtone|cover band|\bkaraoke\b|"
                       r"\bparod(y|ie)\b|\bremake\b|\bas made famous\b|\bperformance track\b|\bsoundalike\b", re.I)


def other_act(text: str, original: str) -> bool:
    """Karaoke, Tribute, Cover, Instrumental ... in text, aber nicht im Original."""
    return bool(OTHER_ACT.search(text or "")) and not OTHER_ACT.search(original or "")


# "(Remixes)"/"(Remixed)": Remix-Sammlung, nicht das Original
VERSION_WORDS = r"remix(?:es|ed)?|rmx|edits?|bootleg|vip|rework(?:ed)?|refix|flip|mashup|cover|live|dub"
# Andere Darbietung desselben Kuenstlers (Auswertung 2026-11-10: "(chill)", "(Guitar Version)", "(Acoustic)" kamen als Vorschlag):
# zaehlt wie ein Remix, wenn das Original gesucht ist
VARIANT_WORDS = r"acoustic|akustik|unplugged|stripped|demos?|orchestral|symphonic|a ?cappella|lo-?fi|chill(?:ed)?|reprise"
NEUTRAL = {"original", "extended", "radio", "mix", "remix", "remixes", "rmx", "edit", "edits", "version", "bootleg", "vip", "rework", "flip",
           "mashup", "dub", "the", "and", "feat", "featuring", "remastered", "remaster", "mixed", "club"}
# Zusaetze vor "Mix"/"Version", die dieselbe Aufnahme meinen ("Album Version", "Original Mix"); alles andere ist eine
# eigene Fassung ("Crossroads Mix", "Guitar Version")
SAME_TAKE = {"original", "extended", "radio", "album", "single", "main", "full", "explicit", "clean", "video", "international",
             "uk", "us", "stereo", "mono", "remastered", "remaster", "lp", "digital", "deluxe", "mix", "version", "edit", "the",
             "feat", "featuring", "ft", "with", "and", "inch", "vinyl", "special", "expanded", "anniversary", "bonus", "limited",
             "retail", "promo", "cd", "web", "standard", "short", "long", "new", "japan", "japanese"}


def _version_tags(title: str) -> list[str]:
    """Fassungs-Angaben im Titel, z. B. ['scheppertus remix', 'plattenlieferant edit'] aus Klammern und nach ' - '."""
    parts = re.findall(r"[\(\[]([^\)\]]+)[\)\]]", title or "")
    parts += [p for p in re.split(r"\s[-–]\s", title or "")[1:]]
    return [p.strip().lower() for p in parts if re.search(rf"\b({VERSION_WORDS})\b", p, re.I)
            and not re.fullmatch(r"\s*(original|extended|radio)( mix| edit| version)?\s*", p, re.I)]


def version_ok(want_title: str, release_title: str, want_artist: str = "") -> tuple[bool, str]:
    """Passt die Fassung? Gesuchter Remix/Edit: seine kennzeichnenden Woerter (Remixer, Edit-Name) muessen im Release stehen.
    Gesuchtes Original: das Release darf kein Remix/Edit/Bootleg/Live/Akustik sein (Radio Edit, Extended, Original Mix und
    Album Version gelten als Original). Woerter, die schon im gesuchten Titel oder Kuenstler stehen ("Live Forever",
    "Dub Be Good to Me"), sind kein Hinweis auf eine andere Fassung."""
    rel = (release_title or "").lower().replace("_", " ").replace(".", " ")
    tags = _version_tags(want_title)
    if tags:
        need = {w for t in tags for w in re.findall(r"[^\W_]{3,}", t) if w not in NEUTRAL}
        missing = [w for w in need if w not in rel]
        return (not missing, tr("andere Fassung (gesucht: {0})", ', '.join(tags)) if missing else "")
    own = set(upmatch.fold(f"{want_title} {want_artist}").split())
    rel_wo_neutral = re.sub(r"\b(original|extended|radio|album|single)[ -](mix|edit|version)\b", " ", rel)
    for m in re.finditer(rf"\b({VERSION_WORDS}|{VARIANT_WORDS})\b", rel_wo_neutral):
        if not set(upmatch.fold(m.group(0)).split()) <= own:
            return False, tr("Release ist eine andere Fassung ({0}), gesucht ist das Original", m.group(0))
    for group in re.findall(r"[\(\[]([^\)\]]+)[\)\]]", rel_wo_neutral):
        if not re.search(r"\b(mix|version)\b", group):
            continue
        extra = [w for w in upmatch.fold(group).split() if w not in SAME_TAKE and w not in own and not w.isdigit()]
        if extra:
            return False, tr("Release ist eine andere Fassung ({0}), gesucht ist das Original", group.strip())
    # dasselbe ohne Klammern ("Kuenstler-Titel Country Version-WEB"); nur "Version", "Mix" steht auch in Sampler-Namen
    for m in re.finditer(r"([^\W\d_]+)[ -]version\b", rel_wo_neutral):
        w = upmatch.fold(m.group(1))
        if w and w not in SAME_TAKE and w not in own:
            return False, tr("Release ist eine andere Fassung ({0}), gesucht ist das Original", m.group(0))
    return True, ""


def score_release(r: dict, artist: str, title: str) -> float | None:
    """Passung eines Prowlarr-Treffers (None = unpassend); Regeln in upmatch.evaluate."""
    return upmatch.evaluate(r, upmatch.Ident(artist, title)).score


def candidates_sql() -> str:
    return f"""SELECT t.* FROM tracks t WHERE t.status='ok' AND t.upgrade_never=0 AND t.source IN ('youtube','soundcloud','link','spotify','deezer','liste')
               AND t.via<>'usenet' AND ({quality.SQL_LEVEL.replace('format', 't.format').replace('bitrate', 't.bitrate')}) BETWEEN 1 AND 2
               AND NOT EXISTS (SELECT 1 FROM upgrades u WHERE u.track_id=t.id AND u.status IN ('downloading','ready','replacing','checking'))"""


def staging_bytes() -> int:
    """Belegtes Staging; ein Release, aus dem mehrere Titel vorgeschlagen sind (Album-Mitnahme), zaehlt einmal."""
    return db.one("""SELECT COALESCE(SUM(size),0) AS n FROM downloads WHERE id IN (SELECT download_id FROM upgrades
                     WHERE status='downloading' OR (status IN ('ready','replacing','checking') AND staged IS NOT NULL))""")["n"]


_search_lock = asyncio.Lock()   # Scan und Sofort-Wiederholung nicht gleichzeitig (Indexer schonen)
SEARCH_PAUSE = 1.0              # Sekunden nach jeder Prowlarr-Suche (Indexer schonen)
RETRY_PER_DAY = 3                # hoechstens so viele Kandidaten je Titel und Tag nacheinander laden


def _tried(track_id: int) -> tuple[set[str], set[tuple[str, str]]]:
    """Schon versuchte Releases: (Namen, die nie wieder, (Name, Indexer), die nur bei diesem Indexer nicht wieder).
    Fehlten im Usenet Teile, kann dieselbe Veroeffentlichung bei einem anderen Indexer eine andere, vollstaendige NZB sein
    (Auswertung 2026-11-08: 43 von 254 Upgrade-Downloads "not-complete", fast alle mit Kopien bei anderen Indexern)."""
    names, pairs = set(), set()
    for x in db.q("""SELECT u.release, u.status, u.message, d.indexer FROM upgrades u LEFT JOIN downloads d ON d.id=u.download_id
                     WHERE u.track_id=? AND u.status IN ('failed','nomatch','rejected','undone')""", (track_id,)):
        if x["status"] == "failed" and x["indexer"] and downloads.incomplete(x["message"]):
            pairs.add((x["release"], x["indexer"]))
        else:
            names.add(x["release"])
    return names, pairs


def _was_tried(r: dict, tried) -> bool:
    names, pairs = tried
    return r["title"] in names or (r["title"], r.get("indexer")) in pairs


MB_PENDING = "MusicBrainz nicht erreichbar"   # steht in der Notiz: der Scan sucht den Titel am naechsten Tag erneut
BUSY_RELEASE = "Release lädt schon für einen anderen Titel"   # dito: das Release ist bekannt, nur gerade belegt
NOT_STARTED = "Download nicht gestartet"                      # dito: SABnzbd/Prowlarr nahm den Download nicht an
INDEXER_GAP = "Indexer gesperrt"                               # dito: Abfragelimit/Fehler, die leere Antwort sagt nichts
SOON = (MB_PENDING, BUSY_RELEASE, NOT_STARTED, INDEXER_GAP)
FAILED = "Suche fehlgeschlagen"   # Anfang der Notiz: Titel nicht als gesucht markieren, beim naechsten Lauf erneut
SCAN_MAX_FAILS = 5                # so viele fehlgeschlagene Suchen in Folge: Scan abbrechen statt alle Titel durchzulaufen


class IndexersDown(RuntimeError):
    """Alle Usenet-Indexer gesperrt (Abfragelimit, pausiert): weitersuchen ergaebe nur leere Antworten."""


async def _indexer_gap() -> tuple[str, bool]:
    """Nach einer Suche ohne Treffer: (Zusatz fuer die Notiz, alle gesperrt). Leer, wenn alle Indexer liefern oder der
    Zustand nicht pruefbar ist."""
    st = await services.prowlarr_blocked()
    if not st or not st["blocked"]:
        return "", False
    every = len(st["blocked"]) >= st["total"]
    return f"{INDEXER_GAP}: {', '.join(st['blocked'])}"[:300], every
ALBUMS_PER_TRACK = 3


async def search_track(t, fallback_ok: bool = True) -> dict:
    """Einen Titel im Usenet suchen und den besten passenden Kandidaten laden.
    Ergebnis: {"found": bool, "started": bool, "fallback": bool, "note": str}; die Notiz steht danach in tracks.upgrade_note.

    Drei Stufen, die naechste nur, wenn die vorige nichts Passendes fand (Auswertung 2026-11-10):
    1. Kuenstler + Titel (Singles, Maxi-CDs, Sampler mit dem Kuenstler im Namen).
    2. Kuenstler + Album laut MusicBrainz: Musik liegt im Usenet fast nur als ganzes Album, der Songtitel steht dann nicht
       im Release-Namen ("The_Killers-Hot_Fuss-2004" fuer "Mr. Brightside"). Nicht fuer Remixe/Edits.
    3. Nur der Titel: letzter Versuch fuer abweichend geschriebene Kuenstler; liefert vor allem fremde Fassungen."""
    idents = upmatch.identify(t["artist"] or "", t["title"] or "", t["channel"] or "")
    if not idents:
        return {"found": False, "started": False, "fallback": False, "note": tr("kein Titel zum Suchen")}
    tried = _tried(t["id"])
    counts: dict[str, int] = {}
    hits = 0
    scored: list[tuple[float, dict, upmatch.Ident]] = []
    out = {"found": False, "started": False, "fallback": False, "note": ""}
    asked: list[str] = []
    seen: set[str] = set()

    async def ask(q: str) -> list[dict]:
        """Neue Treffer einer Suche (ohne die aus frueheren Suchen dieses Titels); ServiceError/Netzfehler steigen auf."""
        nonlocal hits
        res = await services.prowlarr_search(q)
        asked.append(q)
        await asyncio.sleep(SEARCH_PAUSE)
        fresh = [r for r in res if (r.get("guid") or r["title"]) not in seen]
        seen.update(r.get("guid") or r["title"] for r in fresh)
        hits += len(fresh)
        return fresh

    def rate(res: list[dict]) -> None:
        for r in res:
            reason = "kuenstler"
            if _was_tried(r, tried):
                counts["versucht"] = counts.get("versucht", 0) + 1
                continue
            best = None
            for ident in idents:
                v = upmatch.evaluate(r, ident)
                if v.score is not None and (best is None or v.score > best[0]):
                    best = (v.score, r, ident)
                elif v.score is None and best is None:
                    reason = v.reason
            if best:
                scored.append(best)
            else:
                counts[reason] = counts.get(reason, 0) + 1

    via_album = mb_note = ""
    try:
        for q in upmatch.queries(idents, title_only=False):
            rate(await ask(q))
            if scored:
                break
        if not scored and fallback_ok:
            for ident in [i for i in idents if not _version_tags(i.title)][:2]:
                out["fallback"] = True
                main = ident.artists[0] if ident.artists else ident.artist
                try:
                    albums_ = await musicbrainz.albums_for(main, ident.base, limit=ALBUMS_PER_TRACK, also_artist=ident.artist)
                except musicbrainz.Unavailable:
                    mb_note = tr(" · {0}, Album-Suche folgt beim nächsten Lauf", MB_PENDING)
                    break
                for album in albums_:
                    res = []
                    for aq in upmatch.with_ascii([f"{main} {album}"]):   # ASCII-Variante nur, wenn sie abweicht
                        res += await ask(aq)
                    cas = [upmatch.compact(a) for a in upmatch.with_spellings([album])]   # Album auch in ASCII-Schreibweise
                    a_ident = upmatch.Ident(ident.artist, album)
                    cands = []
                    for r in res:
                        if _was_tried(r, tried):
                            counts["versucht"] = counts.get("versucht", 0) + 1
                            continue
                        v = upmatch.evaluate(r, a_ident)
                        if v.score is None:
                            counts[v.reason] = counts.get(v.reason, 0) + 1
                        elif not cas or not any(c in upmatch.compact(r["title"]) for c in cas):   # Albumname muss im Release stehen
                            counts["kuenstler"] = counts.get("kuenstler", 0) + 1
                        else:
                            cands.append((v.score, r, ident))
                    if cands:
                        scored, via_album = cands, album
                        break
                if scored:
                    break
        if not scored:
            for q in upmatch.title_queries(idents):
                rate(await ask(q))
                if scored:
                    break
    except Exception as e:  # noqa: BLE001 - Indexer-Fehler: Titel spaeter erneut
        log.warning("Prowlarr-Suche fuer %r: %s", t["title"], e)
        out["note"] = f"{FAILED}: {e}"[:200]
        return out
    if not scored:
        # Leere oder duenne Antwort, weil Indexer gesperrt sind (Abfragelimit): nicht 30 Tage als "keine Treffer" werten
        gap, every = await _indexer_gap()
        if every:
            out["note"] = f"{FAILED}: {gap}"[:300]
            out["down"] = True
            return out
        out["note"] = upmatch.summary(counts, hits) + (f" · {gap}, erneut in einem Tag" if gap else "") \
            + (tr(" · gesucht: {0}", ' | '.join(asked)) if asked else "") + mb_note
        return out
    out["found"] = True
    scored.sort(key=lambda x: -x[0])
    best, ident = scored[0][1], scored[0][2]
    if db.one("SELECT 1 FROM downloads WHERE title=? AND status IN ('queued','downloading','importing')", (best["title"],)):
        out["note"] = f"{BUSY_RELEASE}: {best['title']}"
        return out   # beim naechsten Lauf erneut (SOON)
    token = downloads.remember([best])[0]["token"]
    try:
        did = await downloads.start(token, "upgrade", t["playlist_id"], t["id"], ident.artist, ident.title, t["duration"])
    except Exception as e:  # noqa: BLE001
        log.warning("Upgrade-Download %s: %s", best["title"], e)
        out["note"] = f"{NOT_STARTED}: {e}"[:200]
        return out
    fmt, level = upmatch.release_format(best["title"], best.get("categories"))
    db.ex("INSERT INTO upgrades(track_id,download_id,release,fmt,level,status,message,created) VALUES(?,?,?,?,?,'downloading',?,?)",
          (t["id"], did, best["title"], fmt or "?", level, tr("über Album „{0}“ (MusicBrainz)", via_album) if via_album else None, db.now_iso()))
    out["started"] = True
    out["note"] = f"Kandidat: {best['title']}" + (f" (über Album „{via_album}“)" if via_album else "")
    return out


def _note(track_id: int, note: str) -> None:
    db.ex("UPDATE tracks SET upgrade_checked=?, upgrade_note=? WHERE id=?", (db.now_iso(), note[:500], track_id))


async def scan(ctx: scheduler.Ctx) -> str:
    if not settings.prowlarr_api_key or not settings.sabnzbd_api_key:
        return tr("Prowlarr/SABnzbd nicht eingerichtet")
    cut = db.iso(datetime.now(timezone.utc) - timedelta(days=settings.upgrade_recheck_days))
    # Von Hand gestartet ("Jetzt scannen", "Alle neu scannen", Auswahl in Songs): alle faelligen Titel. Tageslauf: UPGRADE_BATCH.
    # Die Abfragelimits je Indexer haelt Prowlarr selbst ein (ueberzogene Indexer werden dann nur uebersprungen).
    full = bool(db.kv_get("upgrade_scan_full"))
    db.kv_set("upgrade_scan_full", False)
    # Voruebergehendes Hindernis beim letzten Mal (SOON in der Notiz: MusicBrainz nicht erreichbar, Release gerade fuer
    # einen anderen Titel in Arbeit, Download nicht angenommen): schon nach einem Tag wieder faellig statt nach 30
    soon = db.iso(datetime.now(timezone.utc) - timedelta(hours=20))
    rows = db.q(candidates_sql() + f""" AND (t.upgrade_checked IS NULL OR t.upgrade_checked < ?
                                       OR (t.upgrade_checked < ? AND ({' OR '.join(['t.upgrade_note LIKE ?'] * len(SOON))})))
                                       ORDER BY t.upgrade_checked IS NOT NULL, t.upgrade_checked LIMIT ?""",
                (cut, soon, *(f"%{s}%" for s in SOON), -1 if full else settings.upgrade_batch))
    if not rows:
        return tr("keine fälligen Titel (alle in den letzten {0} Tagen gesucht; „Alle neu scannen“ sucht sie erneut)", settings.upgrade_recheck_days)
    st = await services.prowlarr_blocked()
    if st and st["total"] and len(st["blocked"]) >= st["total"]:
        raise IndexersDown(tr("nicht gestartet, alle Usenet-Indexer gesperrt: {0}", ', '.join(st['blocked']))[:400])
    limit = settings.upgrade_staging_gb * 1e9
    found = started = fallbacks = taken = fails = in_lidarr = 0
    ctx.progress(None, tr("vorhandene Alben lesen …"))
    sources = await asyncio.to_thread(local_sources)
    from . import lidarr
    lidarr_lib = lidarr.Library()
    async with _search_lock:
        for i, t in enumerate(rows):
            if staging_bytes() >= limit:
                return tr("{0} geprüft, {1} Kandidaten geladen; Staging voll ({2:g} GB), Rest beim nächsten Lauf", i, started, settings.upgrade_staging_gb)
            ctx.progress(i / len(rows), tr("{0}/{1} · {2} – {3} · {4} gefunden", i + 1, len(rows), t['artist'] or t['channel'] or '', t['title'] or '', found))
            # Liste stammt vom Laufbeginn: inzwischen offener Vorschlag (Album-Mitnahme, Download fertig) oder Titel entfernt
            t = db.one(candidates_sql() + " AND t.id=?", (t["id"],))
            if not t:
                continue
            # Lidarr hat den Song schon als Datei: Lidarr haelt ihn in der Qualitaet seines Profils, keine eigene Suche
            album = await lidarr_lib.album_of(t["artist"] or t["channel"] or "", t["title"] or "")
            if album:
                _note(t["id"], f"in Lidarr vorhanden („{album}“)")
                in_lidarr += 1
                continue
            # Album-Mitnahme: steckt der Titel in einem Album, das schon da ist, braucht es keine Suche und keinen Download
            if sources and await asyncio.to_thread(_take_from, dict(t), sources):
                found += 1
                taken += 1
                fails = 0
                continue
            # Album-Suche: im Tageslauf hoechstens UPGRADE_ALBUM_FALLBACKS (kostet MusicBrainz + weitere Suchen), von Hand alle
            r = await search_track(t, fallback_ok=full or fallbacks < settings.upgrade_album_fallbacks)
            if r["note"].startswith(FAILED):
                # nicht als geprueft markieren: beim naechsten Lauf erneut. Alle Indexer gesperrt oder mehrere Fehler in
                # Folge: abbrechen, der Rest liefe nur in dieselbe Wand (und zaehlte sonst 30 Tage als "keine Treffer")
                fails += 1
                if r.get("down"):
                    raise IndexersDown(tr("nach {0} von {1} Titeln abgebrochen ({2} gefunden, {3} geladen): {4}", i, len(rows), found, started, r['note'][len(FAILED) + 2:])[:400])
                if fails >= SCAN_MAX_FAILS:
                    raise RuntimeError(tr("nach {0} von {1} Titeln abgebrochen, {2} Suchen in Folge fehlgeschlagen ({3} gefunden, {4} geladen): {5}", i + 1, len(rows), fails, found, started, r['note'][len(FAILED) + 2:])[:400])
                continue
            fails = 0
            _note(t["id"], r["note"])
            fallbacks += r["fallback"]
            found += r["found"]
            started += r["started"]
    await drop_other_acts()
    return tr("{0} Titel gesucht, {1} mit passendem Release, {2} Kandidaten werden geladen", len(rows), found, started) + \
        (tr(", {0} aus vorhandenen Alben", taken) if taken else "") + (tr(", {0} schon in Lidarr", in_lidarr) if in_lidarr else "")


async def retry_track(track_id: int) -> None:
    """Kandidat gescheitert (nicht im Release, falsche Fassung, Download kaputt): gleich den naechsten versuchen, statt auf
    den naechsten Tageslauf zu warten. Hoechstens RETRY_PER_DAY Versuche je Titel und Tag."""
    since = db.iso(datetime.now(timezone.utc) - timedelta(days=1))
    n = db.one("SELECT COUNT(*) AS n FROM upgrades WHERE track_id=? AND status IN ('failed','nomatch') AND created > ?", (track_id, since))["n"]
    if n >= RETRY_PER_DAY or not settings.prowlarr_api_key:
        return
    async with _search_lock:
        t = db.one(candidates_sql() + " AND t.id=?", (track_id,))   # erst unter dem Lock: ein laufender Scan kann ihn bedient haben
        if not t:
            return
        r = await search_track(t, fallback_ok=True)
    if not r["note"].startswith(FAILED):
        _note(track_id, r["note"])


_retry_tasks: set[asyncio.Task] = set()


def schedule_retry(track_ids) -> None:
    asyncio.get_running_loop()   # RuntimeError ohne Event-Loop, bevor eine Coroutine entsteht
    for tid in track_ids:
        task = asyncio.create_task(retry_track(tid))
        _retry_tasks.add(task)
        task.add_done_callback(_retry_tasks.discard)


def _locate(rel: albums.Release, storage: Path, t: dict, want: tuple[str, str] | None, by_hand: bool):
    """Gesuchten Titel im Release finden und alles pruefen, was nur Tags und Audio-Angaben braucht (Fassung, Karaoke,
    Interpret, Qualitaet). Ergebnis (Treffer, Format, Bitrate, "") oder (None, None, None, Grund)."""
    own = (t["artist"] or "", t["title"] or "")
    w_artist, w_title = want if want and want[1] else own
    # Gesuchtes Original: nur Stuecke, die selbst kein Remix/Live/Akustik sind ("Ballroom Blitz (Live 1976)" in einer
    # Anthologie kam als Vorschlag). Gesuchter Remix: der Remixer steht mal im Stueck, mal nur im Release-Namen.
    remix = bool(_version_tags(w_title))
    fits = [x for x in rel.tracks if version_ok(w_title, f"{x.title} {storage.name}" if remix else x.title, w_artist)[0]]
    hit = albums.match_track(fits, w_title, t["duration"], w_artist)
    if not hit and (w_artist, w_title) != own:
        hit = albums.match_track(fits, own[1], t["duration"], own[0])
    if not hit:
        other = albums.match_track(rel.tracks, w_title, t["duration"], w_artist)
        listing = " " + tr("({0} Titel: {1})", len(rel.tracks), ", ".join(x.title for x in rel.tracks[:3]) + (" …" if len(rel.tracks) > 3 else ""))
        if other:
            return None, None, None, tr("nur als andere Fassung im Release: {0}", other.title)[:200] + listing
        ok, why = version_ok(t["title"] or "", " ".join(x.title for x in rel.tracks) + " " + storage.name)
        return None, None, None, (why if not ok else tr("„{0}“ nicht im Release gefunden", t['title'])) + listing
    # Release-Name war unauffaellig, aber Datei/Album/Ordner verraten Karaoke, Tribute, Cover ... (Nutzer: viele Karaoke-Treffer)
    look = " ".join([storage.name, hit.src.name, hit.title, hit.album, hit.artist, hit.albumartist])
    if other_act(look, f"{t['artist']} {t['title']}"):
        return None, None, None, f"Karaoke/Cover/Tribute-Fassung ({hit.artist} – {hit.title}, {hit.album})"
    # Tags nennen einen anderen Interpreten (Parodie, Cover-Band, Sampler mit gleichnamigem Stueck). Von Hand gewaehlte
    # Releases ausgenommen: dort hat der Nutzer entschieden.
    if not by_hand and not any(upmatch.same_artist(a, hit.artist, hit.albumartist) for a in {w_artist, own[0], t.get("channel") or ""} if a):
        return None, None, None, f"anderer Interpret laut Tags ({hit.artist or hit.albumartist} – {hit.title})"[:200]
    fmt, br = library.info(hit.src)
    # Format stand nicht im Release-Namen (Rework 2026-11-08): erst jetzt wissen wir, ob die Datei wirklich besser ist
    if quality.level(fmt, br) <= quality.level(t["format"], t["bitrate"]):
        return None, None, None, tr("nicht besser als jetzt ({0} statt {1})", quality.label(fmt, br), quality.label(t['format'], t['bitrate']))
    return hit, fmt, br, ""


def _check(u: dict, t: dict, hit: albums.Track, fmt, br, storage: Path, by_hand: bool) -> dict:
    """Blockierend: Fingerabdruck gegen die jetzige Datei, Spektrum (falsches FLAC), Hoerproben."""
    old = settings.music_dir / t["file"]
    out = {"status": "ready", "file": str(hit.src), "new_length": hit.length, "new_format": fmt, "new_bitrate": br,
           "staged": str(storage), "message": f"Treffer: {hit.title}"}
    fp = analysis.compare(analysis.fingerprint(old), analysis.fingerprint(hit.src))
    # Klingt anders als die jetzige Datei (anderes Master, Neuaufnahme, Live): nicht vorlegen, der naechste Kandidat ist dran
    #. Von Hand gewaehlte Releases bleiben mit der Warnung stehen.
    if not by_hand and fp is not None and fp < settings.upgrade_fp_reject:
        return {"status": "nomatch", "fp_score": fp, "new_length": hit.length,
                "message": f"{FP_REJECTED} (Fingerabdruck {fp:.2f}".replace(".", ",") + f", {hit.title})"[:160]}
    out["fp_score"] = fp
    if hit.src.suffix.lower() in albums.LOSSLESS:
        spec = analysis.spectrum_cutoff(hit.src, hit.length)
        if spec:
            out.update(cutoff_khz=spec["cutoff_khz"], drop_db=spec["drop_db"], suspect=1 if spec["suspect"] else 0)
    for side, src, length in (("old", old, t["duration"]), ("new", hit.src, hit.length)):
        name = f"up{u['id']}-{side}.m4a"
        if analysis.preview(src, settings.previews_dir / name, length):
            out[f"preview_{side}"] = name
    return out


def _analyse(u: dict, t: dict, storage: Path, want: tuple[str, str] | None = None) -> dict:
    """Blockierend (Thread): Titel im Release finden, pruefen, Hoerproben erzeugen. want = (Kuenstler, Titel), wie der Scan
    den Titel erkannt hat (z. B. "Kuenstler - Titel" aus einem YouTube-Titel); sonst die Angaben des Titels."""
    by_hand = (u.get("message") or "") == BY_HAND
    hit, fmt, br, why = _locate(albums.plan_release(storage), storage, t, want, by_hand)
    if not hit:
        return {"status": "nomatch", "message": why}
    return _check(u, t, hit, fmt, br, storage, by_hand)


# --- Album-Mitnahme ------------------------------------------------------------------------------------------------
# Liegt ein Release schon im Staging (fertig geladener Kandidat) oder als Album unter Saugstube-Alben, werden alle anderen
# Kandidaten-Titel dagegen geprueft und ohne zweiten Download vorgeschlagen (spart Indexer-Abfragen, und dasselbe Album
# wird nicht fuer jeden Titel einzeln geladen). Gleiche Pruefungen wie nach einem Download (_locate, _check).
TAKEN = "aus vorhandenem Album"   # steht in tracks.upgrade_note und upgrades.message solcher Vorschlaege


class Source:
    """Ein vorhandenes Release: Ordner, gelesene Tags, Anzeigename; staged = Ordner im Staging (sonst in der Bibliothek)."""

    def __init__(self, path: Path, release: str, download_id: int | None, staged: bool) -> None:
        self.path, self.release, self.download_id, self.staged = path, release, download_id, staged
        self.rel = albums.plan_release(path)
        self.keys = _artist_keys(*(x for tr in self.rel.tracks for x in (tr.artist, tr.albumartist)))


def _artist_keys(*names: str) -> set[str]:
    out = set()
    for n in names:
        for a in [n or ""] + upmatch.split_artists(n or ""):
            c = upmatch.compact(a)
            if c and not upmatch.VA.match(a or ""):
                out.add(c)
    return out


def _may_contain(src: Source, wants: set[str]) -> bool:
    """Grobe Vorauswahl ueber die Kuenstler (die genaue Pruefung macht _locate): erspart das Vergleichen mit jedem Album."""
    return any(w == k or (len(w) >= 4 and w in k) or (len(k) >= 4 and k in w) for w in wants for k in src.keys)


def _take_key(src: Source, hit: albums.Track) -> str:
    """Kennung eines Stuecks, gleich im Staging und nach dem Import (dort liegt es unter einem anderen Pfad)."""
    return upmatch.compact(f"{src.rel.artist}|{src.rel.album}|{hit.title}") or str(hit.src)


def _take_from(t: dict, sources: list["Source"]) -> str | None:
    """Blockierend: Titel gegen vorhandene Releases pruefen; passt eins, Vorschlag anlegen. Gibt den Release-Namen zurueck."""
    idents = upmatch.identify(t["artist"] or "", t["title"] or "", t["channel"] or "")
    if not idents or not t["file"]:
        return None
    wants = _artist_keys(t["artist"] or "", t["channel"] or "", *(i.artist for i in idents))
    tried = _tried(t["id"])[0]
    for src in sources:
        if src.release in tried or not _may_contain(src, wants):
            continue
        for ident in idents:
            hit, fmt, br, _ = _locate(src.rel, src.path, t, (ident.artist, ident.title), False)
            if not hit:
                continue
            key = _take_key(src, hit)
            # Pruefen und Anlegen in einem Zug: Scan und Album-Mitnahme laufen in parallelen Threads, die Zeilen des
            # Aufrufers koennen veraltet sein. Sonst bekaeme derselbe Titel zwei offene Vorschlaege.
            with db._lock:
                if db.one("SELECT 1 FROM takeover_seen WHERE track_id=? AND src=?", (t["id"], key)):
                    break   # schon einmal geprueft (z. B. andere Aufnahme laut Fingerabdruck)
                if db.one(f"SELECT 1 FROM upgrades WHERE track_id=? AND status IN ({','.join('?' * len(OPEN))})", (t["id"], *OPEN)):
                    return None
                db.ex("INSERT OR REPLACE INTO takeover_seen(track_id,src,checked) VALUES(?,?,?)", (t["id"], key, db.now_iso()))
                label = "FLAC" if hit.src.suffix.lower() in albums.LOSSLESS else quality.label(fmt, br)
                # staged/file gleich mit: _shared und replace muessen die pruefende Zeile sehen (sonst loeschen sie das
                # Staging unter ihr weg bzw. biegen sie nicht auf das importierte Album um)
                uid = db.ex("""INSERT INTO upgrades(track_id,download_id,release,fmt,level,status,message,created,staged,file)
                               VALUES(?,?,?,?,?,'checking',?,?,?,?)""",
                            (t["id"], src.download_id if src.staged else None, src.release, label, quality.level(fmt, br), TAKEN, db.now_iso(),
                             str(src.path) if src.staged else None, str(hit.src)))
            try:
                out = _check({"id": uid}, t, hit, fmt, br, src.path, False)
            except Exception:  # noqa: BLE001 - sonst bliebe die Zeile auf 'checking' (Titel bis zum Neustart gesperrt) und der Scan braeche ab
                log.exception("Album-Mitnahme: Prüfung von %s gegen %s fehlgeschlagen", t["id"], src.release)
                _cleanup_previews({"preview_old": f"up{uid}-old.m4a", "preview_new": f"up{uid}-new.m4a"})
                db.ex("DELETE FROM upgrades WHERE id=?", (uid,))
                db.ex("DELETE FROM takeover_seen WHERE track_id=? AND src=?", (t["id"], key))
                break
            # Ohne eigenen Download und ohne Suche nach genau diesem Titel: nur mit bestaetigtem Fingerabdruck vorschlagen
            # (der Titelvergleich allein liess "Fremdes Lied" zu "Erstes Lied" passen)
            if out["status"] != "ready" or out.get("fp_score") is None or out["fp_score"] < max(settings.upgrade_fp_reject, 0.6):
                for name in (out.get("preview_old"), out.get("preview_new")):
                    if name:
                        (settings.previews_dir / name).unlink(missing_ok=True)
                db.ex("DELETE FROM upgrades WHERE id=?", (uid,))
                break
            if not src.staged:
                out["staged"] = None
            out["message"] = f"{TAKEN}: {hit.title}"
            # nur, solange die Zeile noch prueft: delete_track kann sie inzwischen geschlossen haben (Titel entfernt)
            with db._lock:
                cur = db.one("SELECT staged FROM upgrades WHERE id=? AND status='checking'", (uid,))
                if cur and src.staged and cur["staged"] is None:
                    out.pop("file", None)     # replace hat sie inzwischen auf das importierte Album umgebogen,
                    out.pop("staged", None)   # das Staging ist weg
                if not cur or not db.changed(f"UPDATE upgrades SET {', '.join(f'{k}=?' for k in out)} WHERE id=? AND status='checking'",
                                             (*out.values(), uid)):
                    _cleanup_previews({"preview_old": out.get("preview_old"), "preview_new": out.get("preview_new")})
                    return None
            db.ex("UPDATE tracks SET upgrade_checked=?, upgrade_note=? WHERE id=?",
                  (db.now_iso(), f"Kandidat: {src.release} ({TAKEN})"[:500], t["id"]))
            db.event("upgrade", tr("Upgrade-Vorschlag für „{0} – {1}“ {2} {3}", t['artist'], t['title'], TAKEN, src.release))
            return src.release
    return None


def _sources(path: Path, release: str, download_id: int | None, staged: bool) -> list[Source]:
    try:
        return [Source(path, release, download_id, staged)]
    except (albums.ImportError_, OSError) as e:
        log.info("Album-Mitnahme: %s nicht lesbar: %s", path, e)
        return []


def take_along(path: Path, release: str, download_id: int | None = None, staged: bool = False, skip=()) -> int:
    """Blockierend: alle anderen Kandidaten-Titel gegen ein gerade vorhandenes Release pruefen. Gibt die Zahl neuer
    Vorschlaege zurueck."""
    sources = _sources(path, release, download_id, staged)
    if not sources:
        return 0
    n = 0
    for t in db.q(candidates_sql()):
        if t["id"] not in skip and _take_from(dict(t), sources):
            n += 1
    return n


def local_sources() -> list[Source]:
    """Blockierend: alle vorhandenen Releases (Alben unter Saugstube-Alben, Kandidaten im Staging), fuer den Scan."""
    out: list[Source] = []
    for a in db.q("""SELECT a.path, COALESCE(d.title, a.artist || ' – ' || a.album) AS release FROM albums a
                     LEFT JOIN downloads d ON d.id=a.download_id ORDER BY a.id"""):
        p = settings.music_dir / a["path"]
        if p.is_dir():
            out += _sources(p, a["release"], None, False)
    for u in db.q("SELECT staged, release, download_id FROM upgrades WHERE status='ready' AND staged IS NOT NULL GROUP BY staged"):
        if Path(u["staged"]).is_dir():
            out += _sources(Path(u["staged"]), u["release"], u["download_id"], True)
    return out


_take_tasks: set[asyncio.Task] = set()


def take_along_bg(path: Path, release: str, download_id: int | None = None, staged: bool = False, skip=()) -> None:
    """Album-Mitnahme im Hintergrund (Fingerabdruecke und Hoerproben dauern)."""
    async def run():
        try:
            n = await asyncio.to_thread(take_along, path, release, download_id, staged, set(skip))
            if n:
                db.event("upgrade", tr("{0} weitere Upgrade-Vorschläge aus {1} (ohne neuen Download)", n, release))
        except Exception:  # noqa: BLE001
            log.exception("Album-Mitnahme %s", release)
    try:
        task = asyncio.get_running_loop().create_task(run())
    except RuntimeError:
        return
    _take_tasks.add(task)
    task.add_done_callback(_take_tasks.discard)


def _album_imported(album_dir: Path, release: str) -> None:
    take_along_bg(album_dir, release)


downloads._on_album = _album_imported


def _set(uid: int, **kw) -> None:
    db.ex(f"UPDATE upgrades SET {', '.join(f'{k}=?' for k in kw)} WHERE id=?", (*kw.values(), uid))


async def on_download_complete(d: dict, storage: Path) -> str:
    u = db.one("SELECT * FROM upgrades WHERE download_id=?", (d["id"],))
    t = db.one("SELECT * FROM tracks WHERE id=?", (d["track_id"],)) if d["track_id"] else None
    if not u or not t or not t["file"]:
        await downloads.cleanup_source(d, storage)
        if u:
            _set(u["id"], status="failed", message=tr("Titel nicht mehr vorhanden"))
        return tr("Upgrade verworfen: Titel nicht mehr vorhanden")
    try:
        res = await asyncio.to_thread(_analyse, dict(u), dict(t), storage, (d.get("want_artist") or "", d.get("want_title") or ""))
    except albums.ImportError_ as e:
        res = {"status": "failed", "message": str(e)}
    if res["status"] != "ready":
        res["decided"] = db.now_iso()   # bleibt eine Weile ausgegraut unter "Kandidaten laden" stehen (upgrade_pages)
    # Nur schreiben, solange der Vorschlag offen ist: waehrend der Pruefung (Download 'importing', cancel greift nicht)
    # kann ihn delete_track/drop_other_acts geschlossen haben; sonst kaeme ein Vorschlag fuer einen geloeschten Titel zurueck.
    # 'ready' bleibt erlaubt: Wiederholung nach Neustart (downloads.recover) mitten zwischen hier und status='done'.
    if not db.changed(f"UPDATE upgrades SET {', '.join(f'{k}=?' for k in res)} WHERE id=? AND status IN ('downloading','ready')",
                      (*res.values(), u["id"])):
        cur = db.one("SELECT status FROM upgrades WHERE id=?", (u["id"],))
        if cur and cur["status"] in ("rejected", "never"):
            _cleanup_previews({"preview_old": res.get("preview_old"), "preview_new": res.get("preview_new")})
            await downloads.cleanup_source(d, storage)
        return tr("Upgrade für „{0}“ verworfen: Vorschlag inzwischen geschlossen", t['title'])
    # Album-Mitnahme: weitere Titel aus demselben Release vorschlagen, ohne sie einzeln zu laden
    more = 0
    if res["status"] != "failed":
        more = await asyncio.to_thread(take_along, storage, u["release"], d["id"], True, {t["id"]})
    also = tr(" (+{0} weitere Titel aus dem Release)", more) if more else ""
    if res["status"] != "ready":
        db.ex("UPDATE tracks SET upgrade_note=? WHERE id=?", (f"Verworfen: {u['release']} – {res['message']}"[:500], t["id"]))
        if not more:
            await downloads.cleanup_source(d, storage)
        schedule_retry([t["id"]])   # gleich den naechsten Kandidaten versuchen
        return tr("Upgrade für „{0}“: {1}{2}", t['title'], res['message'], also)
    db.event("upgrade", tr("Upgrade-Vorschlag für „{0} – {1}“: {2} ({3}){4}", t['artist'], t['title'], u['fmt'], res.get('message', ''), also))
    return tr("Upgrade-Vorschlag bereit: {0}{1}", t['title'], also)


downloads._on_upgrade = on_download_complete
downloads._on_upgrade_failed = schedule_retry


def checks_ok(u) -> bool:
    """Ohne Abweichung: Fingerabdruck passt, kein Verdacht auf falsches FLAC, Laenge +-5 s."""
    t = db.one("SELECT duration FROM tracks WHERE id=?", (u["track_id"],))
    length_ok = not (t and t["duration"] and u["new_length"]) or abs(t["duration"] - u["new_length"]) <= 5
    return bool(u["fp_score"] is not None and u["fp_score"] >= analysis.FP_OK and not u["suspect"] and length_ok)


def _cleanup_previews(u) -> None:
    for name in (u["preview_old"], u["preview_new"]):
        if name:
            (settings.previews_dir / name).unlink(missing_ok=True)


def _shared(u) -> bool:
    """Brauchen andere offene Vorschlaege denselben Staging-Ordner (Album-Mitnahme)?"""
    return bool(u["staged"] and db.one("""SELECT 1 FROM upgrades WHERE staged=? AND id<>? AND status IN ('ready','replacing','checking')""",
                                       (u["staged"], u["id"])))


async def _drop_staging(u) -> None:
    d = db.one("SELECT * FROM downloads WHERE id=?", (u["download_id"],)) if u["download_id"] else None
    if u["staged"] and d and not _shared(u):
        try:
            await downloads.cleanup_source(dict(d), downloads._safe_storage(u["staged"]))
        except downloads.DownloadError:
            pass


async def replace(uid: int) -> str:
    u = db.one("SELECT * FROM upgrades WHERE id=?", (uid,))
    if not u or u["status"] not in ("ready", "replacing"):
        raise ValueError(tr("Kein offener Vorschlag."))
    t = db.one("SELECT t.*, p.name AS pl FROM tracks t JOIN playlists p ON p.id=t.playlist_id WHERE t.id=?", (u["track_id"],))
    if not t or t["status"] != "ok" or not t["file"]:
        raise ValueError(tr("Titel nicht mehr vorhanden (entfernt, verschoben oder ohne Datei)."))
    staged = None
    if u["staged"]:
        staged = downloads._safe_storage(u["staged"])
    elif not u["file"] or not _in_albums(Path(u["file"])):
        raise ValueError(tr("Kein Staging-Ordner zum Vorschlag gespeichert."))
    old = t["file"]
    marks = await navidrome_marks.read(old)   # Stern/Bewertung lesen, solange Navidrome die alte Datei kennt
    async with sync.LOCK:
        # Waehrend des Wartens (Navidrome, laufender Sync) kann der Titel umbenannt, verschoben oder entfernt worden sein:
        # mit dem alten Pfad/Playlistnamen bliebe die echte Datei verwaist und eine Geister-.m3u entstuende
        t = db.one("SELECT t.*, p.name AS pl FROM tracks t JOIN playlists p ON p.id=t.playlist_id WHERE t.id=?", (u["track_id"],))
        if not t or t["status"] != "ok" or t["file"] != old:
            raise ValueError(tr("Titel hat sich inzwischen geändert (entfernt, verschoben oder umbenannt), bitte erneut prüfen."))
        if staged:
            rel = await asyncio.to_thread(albums.import_release, staged)
            downloads.register_album(rel, u["download_id"])
            dests = {str(x.src): x.dest for x in rel.tracks}
            new = dests.get(u["file"])
            # Weitere Vorschlaege aus demselben Release (Album-Mitnahme) zeigen ab jetzt auf das importierte Album
            for o in db.q("SELECT id, file FROM upgrades WHERE staged=? AND id<>? AND status IN ('ready','replacing','checking')", (u["staged"], uid)):
                dest = dests.get(o["file"])
                if dest and dest.exists():
                    _set(o["id"], file=str(dest), staged=None)
                else:
                    _set(o["id"], status="failed", staged=None, decided=db.now_iso(), message=tr("Datei im importierten Album nicht gefunden"))
        else:
            new = Path(u["file"])
        if not new or not new.exists():
            raise ValueError(tr("Datei im importierten Album nicht gefunden."))
        fmt, br = library.info(new)
        length, size = library.facts(new)
        # Reihenfolge: erst die alte Datei wegraeumen (scheitert das, ist noch nichts geaendert), dann Titel und Vorschlag
        # zusammen umstellen. Vorher zeigte der Titel nach einem Fehler schon auf die neue Datei, der Vorschlag stand wieder
        # auf 'ready' ohne old_file, und ein zweites Ersetzen merkte sich die neue Datei als "alte".
        trash = None
        if library.is_playlist_file(old):   # nur eigene Playlist-Dateien wegraeumen, nie Album-Dateien
            trash = await asyncio.to_thread(library.to_trash, old, tr("ersetzt durch {0}", u['release']), t["id"])
        elif staged and old in rel.replaced:   # Album-Datei an derselben Stelle durch das bessere Release ersetzt (import_release)
            trash = rel.replaced[old]
            db.ex("UPDATE trash SET track_id=? WHERE trash_path=? AND track_id IS NULL", (t["id"], trash))
        trash_id = db.one("SELECT id FROM trash WHERE trash_path=? ORDER BY id DESC", (trash,))["id"] if trash else None
        db.ex("""UPDATE tracks SET file=?, format=?, bitrate=?, duration=COALESCE(?,duration), size=?, via='usenet', alt_id=?, updated=?,
                 fingerprint=NULL WHERE id=?""", (library.rel(new), fmt, br, length, size, u["release"][:200], db.now_iso(), t["id"]))
        _set(uid, status="replaced", decided=db.now_iso(), message=tr("ersetzt durch {0}", library.rel(new)), staged=None,
             old_file=old, old_via=t["via"], old_alt_id=t["alt_id"], trash_id=trash_id)
        await asyncio.to_thread(sync._write_m3u, t["playlist_id"], t["pl"])
    navidrome_marks.queue(t["id"], old, library.rel(new), marks)
    d = db.one("SELECT * FROM downloads WHERE id=?", (u["download_id"],)) if staged else None
    if d:
        await downloads.cleanup_source(dict(d), staged)
    db.event("upgrade", tr("„{0} – {1}“ ersetzt: {2} aus {3}", t['artist'], t['title'], quality.label(fmt, br), u['release']))
    asyncio.get_running_loop().create_task(sync.refresh_music_server())
    if staged:   # Album liegt jetzt in der Bibliothek: weitere Titel daraus vorschlagen
        take_along_bg(rel.album_dir, u["release"], skip={t["id"]})
    return t["title"]


def _in_albums(p: Path) -> bool:
    try:
        return p.resolve().is_relative_to(settings.albums_dir.resolve())
    except OSError:
        return False


def _undo_plan(u) -> dict | None:
    """Was ein Rueckgaengig braucht: alte Datei (im Papierkorb oder, war sie eine Album-Datei, noch an ihrem Platz), und
    der Titel zeigt noch auf die Datei aus dem Upgrade. None = nicht (mehr) moeglich."""
    if u["status"] != "replaced" or not u["decided"]:
        return None
    if u["decided"] < db.iso(datetime.now(timezone.utc) - timedelta(days=settings.trash_days)):
        return None
    t = db.one("SELECT * FROM tracks WHERE id=?", (u["track_id"],))
    new = (u["message"] or "")
    for lang in ("de", "en"):   # stored in the default language of the time it was written
        new = new.removeprefix(tr("ersetzt durch {0}", "", lang=lang))
    if not t or t["status"] != "ok" or t["file"] != new:
        return None
    trash = db.one("SELECT * FROM trash WHERE id=? AND restored IS NULL", (u["trash_id"],)) if u["trash_id"] else None
    if not trash and not u["old_file"]:   # ersetzt vor 0.12: Papierkorb-Eintrag ueber den Grund finden
        trash = db.one("""SELECT * FROM trash WHERE track_id=? AND reason=? AND restored IS NULL ORDER BY id DESC""",
                       (t["id"], tr("ersetzt durch {0}", u['release'])))
    old = u["old_file"] or (trash["orig_path"] if trash else None)
    if not old:
        return None
    if trash:
        try:
            if not library.absolute(trash["trash_path"]).exists():
                return None
        except ValueError:
            return None
    elif library.is_playlist_file(old) or not (settings.music_dir / old).exists():
        return None   # Playlist-Datei ohne Papierkorb-Eintrag (endgueltig geloescht)
    return {"track": t, "trash": trash, "old": old, "new": new}


def can_undo(u) -> bool:
    return _undo_plan(u) is not None


async def undo(uid: int) -> str:
    """Upgrade rueckgaengig: alte Datei aus dem Papierkorb zurueck, Eintrag zeigt wieder darauf. Die Datei aus dem Usenet
    bleibt im Album (gehoert zum Album in Navidrome). Der Upgrade-Scan schlaegt dasselbe Release nicht wieder vor."""
    u = db.one("SELECT * FROM upgrades WHERE id=?", (uid,))
    plan = _undo_plan(u) if u else None
    if not plan:
        raise ValueError(tr("Nicht mehr rückgängig zu machen (alte Datei nicht mehr im Papierkorb oder Titel seither geändert)."))
    marks = await navidrome_marks.read(plan["new"])
    async with sync.LOCK:
        plan = _undo_plan(db.one("SELECT * FROM upgrades WHERE id=?", (uid,)))   # neu lesen: inzwischen geaendert/rueckgaengig?
        if not plan:
            raise ValueError(tr("Nicht mehr rückgängig zu machen (Titel seither geändert)."))
        t, old = plan["track"], plan["old"]
        if plan["trash"]:
            if plan["trash"]["orig_path"] == plan["new"]:   # an derselben Stelle ersetzt: die neue Datei muss dem Platz weichen
                await asyncio.to_thread(library.to_trash, plan["new"], tr("Upgrade rückgängig: {0}", u['release'])[:300], t["id"])
            await asyncio.to_thread(library.restore, plan["trash"]["id"])
        path = settings.music_dir / old
        fmt, br = library.info(path)
        length, size = library.facts(path)
        via, alt = u["old_via"], u["old_alt_id"]
        if not via:   # ersetzt vor 0.12: aus dem Dateinamen ("... [ID].opus", ID des Ersatzes, wenn nicht die eigene)
            fid = library.id_from_name(path.name)
            via, alt = ("ersatz", fid) if fid and fid != t["source_id"] else ("original", None)
        db.ex("""UPDATE tracks SET file=?, format=?, bitrate=?, duration=COALESCE(?,duration), size=?, via=?, alt_id=?, updated=?,
                 fingerprint=NULL, upgrade_checked=?, upgrade_note=? WHERE id=?""",
              (old, fmt, br, length, size, via, alt, db.now_iso(), db.now_iso(), tr("Upgrade rückgängig gemacht: {0}", u['release'])[:500], t["id"]))
        pl = db.one("SELECT name FROM playlists WHERE id=?", (t["playlist_id"],))
        if pl:
            await asyncio.to_thread(sync._write_m3u, t["playlist_id"], pl["name"])
    # decided bleibt: die Zeile steht danach dort, wo der Knopf war (Kachel oben bzw. unter „Erledigt“), statt zu springen
    _set(uid, status="undone", message=tr("rückgängig, wieder {0}", old))
    navidrome_marks.queue(t["id"], plan["new"], old, marks)
    db.event("upgrade", tr("Upgrade von „{0} – {1}“ rückgängig gemacht, wieder {2}", t['artist'], t['title'], quality.label(fmt, br)))
    asyncio.get_running_loop().create_task(sync.refresh_music_server())
    return t["title"]


async def reject_many(uids: list[int], never: bool = False) -> tuple[int, list[str]]:
    ok, errors = 0, []
    for uid in uids:
        try:
            await reject(uid, never)
            ok += 1
        except ValueError as e:
            errors.append(str(e))
    return ok, errors


async def reject(uid: int, never: bool = False) -> None:
    u = db.one("SELECT * FROM upgrades WHERE id=?", (uid,))
    if not u or u["status"] not in ("ready", "nomatch", "failed"):
        raise ValueError(tr("Kein offener Vorschlag."))
    await _drop_staging(u)
    _set(uid, status="never" if never else "rejected", decided=db.now_iso())
    if never:
        db.ex("UPDATE tracks SET upgrade_never=1 WHERE id=?", (u["track_id"],))


_bg: set[asyncio.Task] = set()


async def _replace_bg(uid: int) -> None:
    try:
        await replace(uid)
    except Exception as e:  # noqa: BLE001 - jeder Fehler muss den Vorschlag wieder freigeben, sonst haengt er auf "wird ersetzt"
        # nur, solange er noch ersetzt wird: scheitert erst etwas nach dem Umstellen (m3u, Aufraeumen), ist er ersetzt
        if db.changed("UPDATE upgrades SET status='ready', message=? WHERE id=? AND status='replacing'", (f"Ersetzen fehlgeschlagen: {e}"[:300], uid)):
            db.event("upgrade", f"Ersetzen fehlgeschlagen: {e}", "warn")
        else:
            log.exception("Ersetzen von %s: Fehler nach dem Umstellen", uid)
            db.event("upgrade", f"Ersetzt, danach Fehler: {e}", "warn")


def start_replace(uids: list[int]) -> int:
    """Ersetzen im Hintergrund (ein Album umzuwandeln kann laenger dauern als der Proxy auf eine Antwort wartet).
    Die Seite zeigt solange 'wird ersetzt' und fragt nach."""
    todo = [uid for uid in uids if db.changed("UPDATE upgrades SET status='replacing', message='wird ersetzt' WHERE id=? AND status='ready'", (uid,))]
    if not todo:
        return 0

    async def run_all():
        for uid in todo:
            await _replace_bg(uid)
    task = asyncio.get_running_loop().create_task(run_all())
    _bg.add(task)
    task.add_done_callback(_bg.discard)
    return len(todo)


def clean_ids() -> list[int]:
    return [u["id"] for u in db.q("SELECT * FROM upgrades WHERE status='ready' ORDER BY id") if checks_ok(u)]


async def drop_other_acts() -> int:
    """Vorhandene Vorschlaege und laufende Kandidaten mit Karaoke/Cover/Tribute im Release, in der Datei oder im Ordner
    abraeumen (stammen z. B. aus Laeufen vor der Sperrliste). Laeuft beim Start und nach jedem Scan."""
    n = 0
    for u in db.q("""SELECT u.*, t.artist, t.title FROM upgrades u JOIN tracks t ON t.id=u.track_id
                     WHERE u.status IN ('ready','downloading')"""):
        if not other_act(" ".join(x or "" for x in (u["release"], u["file"], u["staged"])), f"{u['artist']} {u['title']}"):
            continue
        try:
            if u["status"] == "ready":
                await reject(u["id"])
            else:
                await downloads.cancel(u["download_id"])
                downloads.release_failed_upgrades()
            _set(u["id"], status="rejected" if u["status"] == "ready" else "failed",
                 message="automatisch verworfen: Karaoke/Cover/Tribute-Fassung", decided=db.now_iso())
            db.ex("UPDATE tracks SET upgrade_checked=NULL WHERE id=?", (u["track_id"],))   # mit anderem Release erneut suchen
            n += 1
        except (ValueError, downloads.DownloadError) as e:
            log.warning("Verwerfen %s: %s", u["id"], e)
    if n:
        db.event("upgrade", tr("{0} Karaoke-/Cover-/Tribute-Vorschläge automatisch verworfen", n))
    return n


async def drop_low_fingerprint() -> int:
    """Wartende Vorschlaege unter UPGRADE_FP_REJECT verwerfen und fuer den Titel den naechsten Kandidaten suchen (Altbestand
    aus der Zeit vor der Schwelle; neue Kandidaten faengt _analyse ab). Laeuft beim Start."""
    if settings.upgrade_fp_reject <= 0:
        return 0
    n = 0
    # von Hand gewaehlte bleiben stehen (die Notiz des Titels merkt sich das, upgrades.message ist nach der Pruefung ueberschrieben)
    for u in db.q("""SELECT u.* FROM upgrades u JOIN tracks t ON t.id=u.track_id WHERE u.status='ready' AND u.fp_score IS NOT NULL
                     AND u.fp_score < ? AND COALESCE(t.upgrade_note,'') NOT LIKE '%(von Hand)'""", (settings.upgrade_fp_reject,)):
        try:
            await _drop_staging(u)
        except Exception as e:  # noqa: BLE001
            log.warning("Verwerfen %s: %s", u["id"], e)
            continue
        msg = f"{FP_REJECTED} (Fingerabdruck {u['fp_score']:.2f})".replace(".", ",")
        _set(u["id"], status="nomatch", message=msg, decided=db.now_iso())
        db.ex("UPDATE tracks SET upgrade_note=? WHERE id=?", (f"Verworfen: {u['release']} – {msg}"[:500], u["track_id"]))
        try:
            schedule_retry([u["track_id"]])
        except RuntimeError:
            pass
        n += 1
    if n:
        db.event("upgrade", tr("{0} Vorschläge mit anderer Aufnahme (Fingerabdruck unter {1:g}) automatisch verworfen", n, settings.upgrade_fp_reject))
    return n


async def cleanup_previews(ctx=None) -> str:
    """Hoerproben entschiedener Vorschlaege loeschen, sobald ihre Kachel nicht mehr angezeigt wird (nach 1 h; die Seite
    zeigt Entschiedenes 15 min lang an ihrem Platz, dort sollen die Hoerproben noch spielen)."""
    cut = db.iso(datetime.now(timezone.utc) - timedelta(hours=1))
    n = 0
    for u in db.q("""SELECT * FROM upgrades WHERE (preview_old IS NOT NULL OR preview_new IS NOT NULL)
                     AND status NOT IN ('ready','replacing','downloading','checking') AND COALESCE(decided, created) < ?""", (cut,)):
        _cleanup_previews(u)
        db.ex("UPDATE upgrades SET preview_old=NULL, preview_new=NULL WHERE id=?", (u["id"],))
        n += 1
    return tr("{0} Hörproben gelöscht", n) if n else tr("nichts fällig")


def recover() -> None:
    """Nach einem Neustart: abgebrochenes Ersetzen wieder freigeben (der Vorgang ist wiederholbar), halb gepruefte
    Album-Mitnahmen verwerfen (der naechste Scan prueft sie erneut)."""
    db.ex("UPDATE upgrades SET status='ready', message='Ersetzen durch Neustart unterbrochen, bitte erneut' WHERE status='replacing'")
    for u in db.q("SELECT * FROM upgrades WHERE status='checking'"):
        _cleanup_previews(u)
        db.ex("DELETE FROM takeover_seen WHERE track_id=?", (u["track_id"],))
        db.ex("DELETE FROM upgrades WHERE id=?", (u["id"],))


def start_full_scan() -> bool:
    """Von Hand: alle faelligen Titel suchen (statt UPGRADE_BATCH)."""
    if scheduler.is_running("upgrade-scan"):
        return False
    db.kv_set("upgrade_scan_full", True)
    return scheduler.trigger("upgrade-scan")


def rescan_all() -> int:
    """Knopf "Alle neu scannen": alle noch nicht verbesserten Titel wieder faellig machen (auch die in den letzten
    UPGRADE_RECHECK_DAYS Tagen gesuchten) und einen vollen Lauf starten. "Nie mehr" bleibt ausgenommen."""
    n = db.changed(f"UPDATE tracks SET upgrade_checked=NULL WHERE id IN (SELECT id FROM ({candidates_sql()}))")
    start_full_scan()
    return n


def misses(limit: int = 200) -> list[dict]:
    """Titel, fuer die die letzte Suche nichts Passendes fand, mit Grund und Suchbegriff fuer "selbst suchen"."""
    rows = [dict(r) for r in db.q(candidates_sql() + """ AND t.upgrade_note IS NOT NULL AND t.upgrade_note NOT LIKE 'Kandidat:%'
                                  ORDER BY t.upgrade_checked DESC LIMIT ?""", (limit,))]
    for r in rows:
        ids = upmatch.identify(r["artist"] or "", r["title"] or "", r["channel"] or "")
        r["query"] = upmatch.queries(ids, 1)[0] if ids else (r["title"] or "")
        r["level"], r["qlabel"] = quality.level(r["format"], r["bitrate"]), quality.label(r["format"], r["bitrate"])
    return rows


def manual_candidate(track_id: int, did: int, release: str, categories=None) -> int:
    """Von Hand gewaehltes Release (Seite Hinzufuegen, "Als Upgrade pruefen"): wie ein Scan-Kandidat behandeln."""
    fmt, level = upmatch.release_format(release, categories)
    db.ex("UPDATE tracks SET upgrade_never=0, upgrade_note=? WHERE id=?", (f"Kandidat: {release} (von Hand)", track_id))
    return db.ex("INSERT INTO upgrades(track_id,download_id,release,fmt,level,status,message,created) VALUES(?,?,?,?,?,'downloading',?,?)",
                 (track_id, did, release, fmt or "?", level, BY_HAND, db.now_iso()))


def request_scan(track_ids: list[int]) -> int:
    """Auswahl aus der Songs-Seite: sofort (wieder) suchen, auch wenn sie frueher abgelehnt wurden."""
    n = 0
    for tid in track_ids:
        n += db.changed("UPDATE tracks SET upgrade_checked=NULL, upgrade_never=0 WHERE id=?", (tid,))
    start_full_scan()
    return n


scheduler.register(scheduler.Job("hoerproben", "Hörproben aufräumen", cleanup_previews, every=3600, first_delay=900, hidden=True))
scheduler.register(scheduler.Job("upgrade-scan", "Upgrade-Scan (Usenet)", scan, every=24 * 3600, first_delay=3600))
