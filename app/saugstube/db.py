"""SQLite-Zugriff (WAL). Ein Prozess, eine Verbindung, ein Lock: wie beim homelab-watchdog.

Schema-Aenderungen: neue Tabellen in SCHEMA (CREATE ... IF NOT EXISTS), neue Spalten als ALTER in MIGRATIONS anhaengen
(Reihenfolge nie aendern, die Nummer steht in PRAGMA user_version).
"""
import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

from .config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
-- Entdecken: ausgeblendete Vorschlaege ("Gefaellt nicht"); artist (kompakt) fuer Musik: ab 2 Eintraegen kein Vorschlag des Kuenstlers mehr
CREATE TABLE IF NOT EXISTS discover_hidden (key TEXT PRIMARY KEY, artist TEXT, label TEXT, created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, kind TEXT NOT NULL, level TEXT NOT NULL DEFAULT 'info',
  text TEXT NOT NULL, data TEXT);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS jobs (
  name TEXT PRIMARY KEY,
  status TEXT NOT NULL DEFAULT 'idle',     -- idle | running | ok | error | cancelled
  started TEXT, finished TEXT, next_run TEXT,
  progress REAL, message TEXT
);
-- Playlists aus SoundCloud/YouTube. name = Ordner unter Playlists/ und Name der .m3u in Navidrome
CREATE TABLE IF NOT EXISTS playlists (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL UNIQUE,
  url TEXT NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 1,
  created TEXT NOT NULL,
  last_sync TEXT, last_error TEXT,
  entries INTEGER NOT NULL DEFAULT 0       -- Eintraege der obersten Ebene beim letzten Abruf
);
-- Ein Eintrag je Titel einer Playlist (Quelle) bzw. je von Hand hinzugefuegtem Song (lokal=1).
-- file: Pfad relativ zum Musikordner (/music), z. B. "Playlists/Techno/A - B [id].opus"
CREATE TABLE IF NOT EXISTS tracks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
  source TEXT NOT NULL,                    -- soundcloud | youtube | usenet | link
  source_id TEXT NOT NULL,
  url TEXT,
  title TEXT, artist TEXT, duration REAL,  -- Kuenstler/Titel aus den Datei-Tags, solange es keine Datei gibt aus der Quelle
  channel TEXT,                            -- Uploader/Kanal laut Quelle (zum Erkennen vertauschter Tags)
  position INTEGER,                        -- Reihenfolge in der Quelle (0 = neuester Eintrag oben)
  status TEXT NOT NULL DEFAULT 'pending',  -- pending | ok | missing | removed
  file TEXT, format TEXT, bitrate INTEGER,
  via TEXT NOT NULL DEFAULT 'original',    -- original | ersatz (Ersatzsuche)
  alt_id TEXT,                             -- YouTube-ID des Ersatzes
  reason TEXT,                             -- warum nicht ladbar / kein Ersatz
  next_try TEXT,                           -- Ersatzsuche erst wieder ab
  fingerprint TEXT,
  lokal INTEGER NOT NULL DEFAULT 0,        -- von Hand hinzugefuegt: nie automatisch aufraeumen
  added TEXT NOT NULL, updated TEXT NOT NULL, seen TEXT,
  UNIQUE (playlist_id, source_id)
);
CREATE INDEX IF NOT EXISTS tracks_status ON tracks(playlist_id, status);
-- Papierkorb: verschobene Dateien, nach 14 Tagen endgueltig geloescht
-- Usenet-Downloads ueber SABnzbd (kind add = Hinzufuegen, upgrade = Kandidat fuer ein Upgrade)
CREATE TABLE IF NOT EXISTS downloads (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  nzo_id TEXT UNIQUE, kind TEXT NOT NULL, title TEXT NOT NULL, size INTEGER, fmt TEXT,
  playlist_id INTEGER REFERENCES playlists(id) ON DELETE SET NULL,
  track_id INTEGER REFERENCES tracks(id) ON DELETE SET NULL,
  want_artist TEXT, want_title TEXT, want_duration REAL,
  status TEXT NOT NULL DEFAULT 'queued',   -- queued | downloading | importing | done | failed | cancelled
  progress REAL, message TEXT, storage TEXT, album_id INTEGER,
  created TEXT NOT NULL, updated TEXT NOT NULL, finished TEXT
);
-- Ganze Alben unter Saugstube-Alben/ (aus Usenet-Downloads)
CREATE TABLE IF NOT EXISTS albums (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  path TEXT NOT NULL UNIQUE, artist TEXT, album TEXT, year TEXT, files INTEGER, fmt TEXT,
  download_id INTEGER, added TEXT NOT NULL
);
-- Upgrade-Kandidaten (Phase 4): bessere Fassung aus dem Usenet fuer einen Titel, ersetzt erst nach Freigabe
CREATE TABLE IF NOT EXISTS upgrades (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  track_id INTEGER REFERENCES tracks(id) ON DELETE CASCADE,
  download_id INTEGER REFERENCES downloads(id) ON DELETE SET NULL,
  release TEXT NOT NULL, fmt TEXT, level INTEGER,
  status TEXT NOT NULL,          -- downloading | ready | replaced | rejected | never | nomatch | failed
  staged TEXT,                   -- Release-Ordner im SABnzbd-Ordner (dient als Staging, absolut)
  file TEXT,                     -- passende Datei darin (absolut)
  new_length REAL, new_format TEXT, new_bitrate INTEGER,
  fp_score REAL, cutoff_khz REAL, drop_db REAL, suspect INTEGER,
  preview_old TEXT, preview_new TEXT, message TEXT,
  created TEXT NOT NULL, decided TEXT
);
CREATE TABLE IF NOT EXISTS trash (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  track_id INTEGER REFERENCES tracks(id) ON DELETE SET NULL,
  orig_path TEXT NOT NULL, trash_path TEXT NOT NULL,
  reason TEXT, deleted TEXT NOT NULL, purge_after TEXT NOT NULL, restored TEXT
);
"""
MIGRATIONS: list[str] = [
    # 1 (Phase 2): Titel ohne Quelle ausblenden ("nicht wiederherstellbar")
    "ALTER TABLE tracks ADD COLUMN hidden INTEGER NOT NULL DEFAULT 0",
    # 2: Dateigroesse in der DB (Speicher-Kennzahl ohne stat je Datei beim Seitenaufruf)
    "ALTER TABLE tracks ADD COLUMN size INTEGER",
    # 3: von Hand bearbeitet (Titel/Kuenstler): der Sync richtet dann keine "vertauschten" Tags mehr
    "ALTER TABLE tracks ADD COLUMN edited INTEGER NOT NULL DEFAULT 0",
    # 4, 5: Upgrade-Scan (zuletzt gesucht, nie wieder suchen)
    "ALTER TABLE tracks ADD COLUMN upgrade_checked TEXT",
    "ALTER TABLE tracks ADD COLUMN upgrade_never INTEGER NOT NULL DEFAULT 0",
    # 6: Ergebnis der letzten Upgrade-Suche je Titel (warum nichts gefunden, welcher Kandidat), fuer die Seite Upgrades
    "ALTER TABLE tracks ADD COLUMN upgrade_note TEXT",
    # 7: Indexer des Downloads (dasselbe Release fehlt bei einem Indexer im Usenet, bei einem anderen ist es eine andere NZB)
    "ALTER TABLE downloads ADD COLUMN indexer TEXT",
    # 8: Antworten von MusicBrainz (Alben zu einem Song) merken: erneute Scans fragen nicht alles neu (musicbrainz.py)
    "CREATE TABLE IF NOT EXISTS mb_albums (key TEXT PRIMARY KEY, albums TEXT NOT NULL, fetched TEXT NOT NULL)",
    # 9-12: Upgrade rueckgaengig machen (alte Datei, wie sie geladen war, Papierkorb-Eintrag)
    "ALTER TABLE upgrades ADD COLUMN old_file TEXT",
    "ALTER TABLE upgrades ADD COLUMN old_via TEXT",
    "ALTER TABLE upgrades ADD COLUMN old_alt_id TEXT",
    "ALTER TABLE upgrades ADD COLUMN trash_id INTEGER",
    # 13: Album-Mitnahme: welche Datei schon gegen welchen Titel geprueft wurde (nicht bei jedem Scan neu pruefen)
    """CREATE TABLE IF NOT EXISTS takeover_seen (track_id INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
       src TEXT NOT NULL, checked TEXT NOT NULL, PRIMARY KEY (track_id, src))""",
    # 14: Stern/Bewertung in Navidrome auf die neue Datei uebertragen, sobald Navidrome sie kennt (navidrome_marks.py)
    """CREATE TABLE IF NOT EXISTS nd_marks (id INTEGER PRIMARY KEY AUTOINCREMENT, track_id INTEGER, from_file TEXT NOT NULL,
       to_file TEXT NOT NULL, starred INTEGER NOT NULL DEFAULT 0, rating INTEGER NOT NULL DEFAULT 0, created TEXT NOT NULL,
       deadline TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', message TEXT)""",
    # 15-19: Bereich Usenet (usenet.py): Zielordner (verschieben nach dem Download), geplanter Start, NZB bis zum Start
    "ALTER TABLE downloads ADD COLUMN target TEXT",
    "ALTER TABLE downloads ADD COLUMN start_at TEXT",
    "ALTER TABLE downloads ADD COLUMN nzb_file TEXT",
    "ALTER TABLE downloads ADD COLUMN nzb_url TEXT",
    "ALTER TABLE downloads ADD COLUMN moved_to TEXT",
]

_lock = threading.RLock()
_conn: sqlite3.Connection | None = None


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_from_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def conn() -> sqlite3.Connection:
    global _conn
    with _lock:
        if _conn is None:
            c = sqlite3.connect(settings.db_path, check_same_thread=False, isolation_level=None)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA foreign_keys=ON")
            c.executescript(SCHEMA)
            ver = c.execute("PRAGMA user_version").fetchone()[0]
            for i, ddl in enumerate(MIGRATIONS[ver:], start=ver + 1):
                # Schritt und Versionsnummer zusammen: endet der Prozess dazwischen, stuende die Spalte schon da und jeder
                # weitere Start scheiterte an "duplicate column name"
                c.execute("BEGIN")
                try:
                    c.execute(ddl)
                    c.execute(f"PRAGMA user_version={i}")
                    c.execute("COMMIT")
                except BaseException:
                    c.execute("ROLLBACK")
                    raise
            _conn = c
        return _conn


def close() -> None:
    global _conn
    with _lock:
        if _conn is not None:
            _conn.close()
            _conn = None


def q(sql: str, args=()) -> list[sqlite3.Row]:
    with _lock:
        return conn().execute(sql, args).fetchall()


def one(sql: str, args=()):
    rows = q(sql, args)
    return rows[0] if rows else None


def ex(sql: str, args=()) -> int:
    with _lock:
        return conn().execute(sql, args).lastrowid


def changed(sql: str, args=()) -> int:
    with _lock:
        return conn().execute(sql, args).rowcount


def kv_get(key: str, default=None):
    row = one("SELECT value FROM kv WHERE key=?", (key,))
    return json.loads(row["value"]) if row else default


def kv_del(key: str) -> None:
    ex("DELETE FROM kv WHERE key=?", (key,))


def kv_set(key: str, value) -> None:
    ex("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
       (key, json.dumps(value, ensure_ascii=False)))


def event(kind: str, text: str, level: str = "info", data=None) -> None:
    ex("INSERT INTO events(ts,kind,level,text,data) VALUES(?,?,?,?,?)",
       (now_iso(), kind, level, text, json.dumps(data, ensure_ascii=False) if data is not None else None))


def recent_events(limit: int = 20) -> list[sqlite3.Row]:
    return q("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))


def prune(events_days: int = 180) -> int:
    cut = iso(datetime.now(timezone.utc) - timedelta(days=events_days))
    return changed("DELETE FROM events WHERE ts < ?", (cut,))
