"""Einstellungen aus der Umgebung (.env im Stack-Ordner, per env_file).

Pfade, Adressen und Geheimnisse kommen nur aus der .env. Intervalle, Grenzen und Auswahlen lassen sich zusaetzlich unter
System › Einstellungen aendern (prefs.py): ein dort gespeicherter Wert gilt vor dem aus der .env.
"""
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _password_hash_from_env() -> str:
    from .auth import hash_from_env_password  # lokal: auth haengt nicht von config ab
    pw = os.environ.get("SAUGSTUBE_PASSWORD", "")  # absichtlich ungetrimmt (Leerzeichen am Rand koennen zum Passwort gehoeren)
    if pw:
        if len(pw) < 12:
            logging.getLogger("saugstube.config").warning("SAUGSTUBE_PASSWORD is shorter than 12 characters, use a long sentence.")
        return hash_from_env_password(pw)
    return _env("SAUGSTUBE_PASSWORD_HASH")


LEGACY_ALBUMS = "Saugstube-Alben"   # folder name before 0.17


@dataclass
class Settings:
    tz: str = field(default_factory=lambda: _env("TZ", "UTC"))
    data_dir: Path = field(default_factory=lambda: Path(_env("DATA_DIR", "/data")))
    db_path: str = field(default_factory=lambda: _env("SAUGSTUBE_DB", "/data/saugstube.db"))
    # yt-dlp lebt in einem eigenen venv auf dem Daten-Volume: beim Start und taeglich "pip install -U", ohne Image-Rebuild
    venv_dir: Path = field(default_factory=lambda: Path(_env("YTDLP_VENV", "/data/venv")))
    # Mount the media folder at the same path as in SABnzbd (and Radarr/Sonarr): paths from the SABnzbd API then match 1:1.
    # Navidrome must see MUSIC_DIR as its music folder, the .m3u files use paths relative to it.
    media_dir: Path = field(default_factory=lambda: Path(_env("MEDIA_DIR", "/media")))
    music_dir: Path = field(default_factory=lambda: Path(_env("MUSIC_DIR", "/media/music")))
    # Subfolders of MUSIC_DIR (playlists and whole albums from Usenet).
    playlists_name: str = field(default_factory=lambda: _env("PLAYLISTS_DIR_NAME", "Playlists"))
    # Empty = "Albums"; installations from before 0.17 keep their existing "Saugstube-Alben" folder (see albums_dir).
    albums_name_env: str = field(default_factory=lambda: _env("ALBUMS_DIR_NAME"))
    sync_limit: int = field(default_factory=lambda: int(_env("SYNC_LIMIT", "0") or 0))   # max. Downloads je Playlist und Lauf, 0 = alle
    sync_interval: int = field(default_factory=lambda: int(_env("SYNC_INTERVAL", "21600")))
    fallback_retry_days: float = field(default_factory=lambda: float(_env("FALLBACK_RETRY_DAYS", "7")))
    upgrade_batch: int = field(default_factory=lambda: int(_env("UPGRADE_BATCH", "100")))   # Titel je Lauf (taeglich); jede Suche fragt alle Indexer (API-Limits!)
    upgrade_staging_gb: float = field(default_factory=lambda: float(_env("UPGRADE_STAGING_GB", "20")))   # Grenze fuer vorab geladene Kandidaten
    upgrade_album_fallbacks: int = field(default_factory=lambda: int(_env("UPGRADE_ALBUM_FALLBACKS", "100")))   # Album-Suchen je Tageslauf (von Hand gestartet: alle)
    # Fingerabdruck unter diesem Wert: andere Aufnahme, Kandidat wird ohne Rueckfrage verworfen und der naechste geladen (0 = aus).
    # Auswertung 2026-11-10: darunter lagen 28 von 40 abgelehnten und 3 von 130 ersetzten Vorschlaegen.
    upgrade_fp_reject: float = field(default_factory=lambda: float(_env("UPGRADE_FP_REJECT", "0.6")))
    upgrade_recheck_days: int = field(default_factory=lambda: int(_env("UPGRADE_RECHECK_DAYS", "30")))
    trash_days: int = field(default_factory=lambda: int(_env("TRASH_DAYS", "14")))
    # Address under which Saugstube is reached (only reported by /api/status), e.g. https://saugstube.example.org
    public_url: str = field(default_factory=lambda: _env("PUBLIC_URL"))
    # Reverse proxy allowed to set X-Forwarded-* (container name, IP or network, comma separated). Empty = direct access, no proxy
    # trusted. Set it when Saugstube runs behind a proxy: then only the proxy (and the healthcheck) may connect. See proxy.py.
    trusted_proxies: str = field(default_factory=lambda: _env("TRUSTED_PROXIES"))
    username: str = field(default_factory=lambda: _env("SAUGSTUBE_USERNAME", "admin"))
    password_hash: str = field(default_factory=_password_hash_from_env)
    # Only for setups where something else guards the UI (e.g. an auth proxy): AUTH_DISABLED=true turns the login off
    auth_disabled: bool = field(default_factory=lambda: _env("AUTH_DISABLED").lower() in ("1", "true", "yes"))
    # Forward auth (Authelia, Authentik, oauth2-proxy): header with the signed-in user, e.g. Remote-User. Only honoured on requests
    # from TRUSTED_PROXIES (the header is stripped from everybody else); a request with it needs no Saugstube password.
    auth_header: str = field(default_factory=lambda: _env("AUTH_HEADER"))
    # Language of the UI when the browser expresses no preference, and of messages written by background jobs (en | de)
    language: str = field(default_factory=lambda: _env("LANGUAGE", "en"))
    # Token fuer /api/status (Watchdog: Zustand abfragen, nur lesend). Leer = Schnittstelle aus.
    api_token: str = field(default_factory=lambda: _env("SAUGSTUBE_API_TOKEN"))
    session_secret: str = field(default_factory=lambda: _env("SESSION_SECRET"))
    # Services, by container name in a shared Docker network (or any URL)
    prowlarr_url: str = field(default_factory=lambda: _env("PROWLARR_URL", "http://prowlarr:9696"))
    prowlarr_api_key: str = field(default_factory=lambda: _env("PROWLARR_API_KEY"))
    sabnzbd_url: str = field(default_factory=lambda: _env("SABNZBD_URL", "http://sabnzbd:8080"))
    sabnzbd_api_key: str = field(default_factory=lambda: _env("SABNZBD_API_KEY"))
    sabnzbd_category: str = field(default_factory=lambda: _env("SABNZBD_CATEGORY", "saugstube"))
    # Like "Remote Path Mappings" in Radarr: SABnzbd's path prefix and the same folder inside this container, e.g.
    # SABNZBD_PATH_MAP=/downloads:/media/downloads (several pairs comma separated). Empty = SABnzbd sees the same paths.
    sabnzbd_path_map: str = field(default_factory=lambda: _env("SABNZBD_PATH_MAP"))
    navidrome_url: str = field(default_factory=lambda: _env("NAVIDROME_URL", "http://navidrome:4533"))
    navidrome_user: str = field(default_factory=lambda: _env("NAVIDROME_USER"))
    navidrome_password: str = field(default_factory=lambda: _env("NAVIDROME_PASSWORD"))
    # Music server that gets a library scan after changes: navidrome | jellyfin | plex | none; empty = the first one configured
    # (Navidrome, then Jellyfin, then Plex). Navidrome additionally gets stars/ratings carried over and stale playlists removed.
    music_server_env: str = field(default_factory=lambda: _env("MUSIC_SERVER").lower())
    plex_url: str = field(default_factory=lambda: _env("PLEX_URL", "http://plex:32400"))
    plex_token: str = field(default_factory=lambda: _env("PLEX_TOKEN"))
    # Movies and shows
    radarr_url: str = field(default_factory=lambda: _env("RADARR_URL", "http://radarr:7878"))
    radarr_api_key: str = field(default_factory=lambda: _env("RADARR_API_KEY"))
    sonarr_url: str = field(default_factory=lambda: _env("SONARR_URL", "http://sonarr:8989"))
    sonarr_api_key: str = field(default_factory=lambda: _env("SONARR_API_KEY"))
    # Lidarr: whole albums from Add › Lidarr; songs Lidarr has a file of are left out of the upgrade scan.
    # Profiles and root folder: Settings page (empty = the first one Lidarr lists).
    lidarr_url: str = field(default_factory=lambda: _env("LIDARR_URL", "http://lidarr:8686"))
    lidarr_api_key: str = field(default_factory=lambda: _env("LIDARR_API_KEY"))
    lidarr_quality_profile: int = field(default_factory=lambda: int(_env("LIDARR_QUALITY_PROFILE", "0") or 0))
    lidarr_metadata_profile: int = field(default_factory=lambda: int(_env("LIDARR_METADATA_PROFILE", "0") or 0))
    lidarr_root: str = field(default_factory=lambda: _env("LIDARR_ROOT_FOLDER"))
    lidarr_skip_upgrades: bool = field(default_factory=lambda: _env("LIDARR_SKIP_UPGRADES", "true").lower() not in ("0", "false", "no", "off"))
    # Jellyfin: Bibliotheks-Scan anstossen (API-Key unter Dashboard > API-Schluessel)
    jellyfin_url: str = field(default_factory=lambda: _env("JELLYFIN_URL", "http://jellyfin:8096"))
    jellyfin_api_key: str = field(default_factory=lambda: _env("JELLYFIN_API_KEY"))
    # Optional: raw container logs via homelab-watchdog (https://github.com/Don-Wombat/homelab-watchdog, /api/logs with the
    # same WATCHDOG_LOGS_TOKEN as there; empty token = off)
    watchdog_url: str = field(default_factory=lambda: _env("WATCHDOG_URL", "http://homelab-watchdog:8080"))
    watchdog_logs_token: str = field(default_factory=lambda: _env("WATCHDOG_LOGS_TOKEN"))
    # Entdecken: TMDB (Read Access Token oder API-Key, themoviedb.org > Einstellungen > API)
    tmdb_token: str = field(default_factory=lambda: _env("TMDB_TOKEN"))
    # Country for "streaming" shelves and providers (ISO 3166-1, e.g. US, GB, DE); empty = from LANGUAGE (en -> US, de -> DE)
    tmdb_region: str = field(default_factory=lambda: _env("TMDB_REGION").upper())
    # Deezer playlist id for the music charts shelf (empty = by country: Germany, USA, else worldwide)
    deezer_chart: str = field(default_factory=lambda: _env("DEEZER_CHART"))
    # Tag fuer Downloads ueber AltMount (Usenet-Streaming): Radarr/Sonarr leiten Eintraege mit diesem Tag an AltMount
    stream_tag: str = field(default_factory=lambda: _env("STREAM_TAG", "stream"))
    # Once a day: is there a newer release on GitHub? (hint on the System page)
    update_check: bool = field(default_factory=lambda: _env("UPDATE_CHECK", "true").lower() not in ("0", "false", "no", "off"))
    # Demo mode: sample data, fake services, nothing is downloaded or changed (try it out, README screenshots). See demo.py.
    demo: bool = field(default_factory=lambda: _env("DEMO").lower() in ("1", "true", "yes"))
    # Tests: keine Hintergrundaufgaben (yt-dlp-Installation, Scheduler) beim Start der App
    background: bool = field(default_factory=lambda: _env("SAUGSTUBE_BACKGROUND", "1") != "0")

    def path_map(self) -> list[tuple[str, str]]:
        """(SABnzbd prefix, local prefix), longest prefix first. "remote:local"; split at the last colon so a Windows path
        like C:\\Downloads works as remote."""
        pairs = []
        for item in self.sabnzbd_path_map.split(","):
            remote, sep, local = item.strip().rpartition(":")
            if sep and remote.strip() and local.strip():
                pairs.append((remote.strip().rstrip("/\\"), local.strip().rstrip("/") or "/"))
        return sorted(pairs, key=lambda p: len(p[0]), reverse=True)

    def sab_path(self, path: str) -> str:
        """A path reported by SABnzbd as seen inside this container (SABNZBD_PATH_MAP)."""
        for remote, local in self.path_map():
            if path == remote or path.startswith(remote + "/") or path.startswith(remote + "\\"):
                rest = path[len(remote):].replace("\\", "/")
                return (local.rstrip("/") + rest) or "/"
        return path

    @property
    def playlists_dir(self) -> Path:
        return self.music_dir / self.playlists_name

    def __post_init__(self) -> None:
        if self.demo:   # demo data lives apart from real data: DATA_DIR/demo (opened at import time by the scheduler)
            base = self.data_dir / "demo"
            base.mkdir(parents=True, exist_ok=True)
            self.data_dir, self.db_path = base, str(base / "demo.db")
            self.media_dir, self.music_dir = base / "media", base / "media" / "music"
            self.albums_name_env, self.sabnzbd_path_map = "", ""

    @property
    def albums_name(self) -> str:
        if self.albums_name_env:
            return self.albums_name_env
        return LEGACY_ALBUMS if (self.music_dir / LEGACY_ALBUMS).is_dir() else "Albums"

    @property
    def albums_dir(self) -> Path:
        return self.music_dir / self.albums_name

    @property
    def previews_dir(self) -> Path:
        return self.data_dir / "previews"

    @property
    def trash_dir(self) -> Path:
        """Hidden folder on the same mount (mv instead of copy); music servers skip dot folders (plus a .ndignore inside).
        ".trash" since 0.17; an existing ".papierkorb" from older installations stays in use."""
        legacy = self.playlists_dir / ".papierkorb"
        return legacy if legacy.is_dir() else self.playlists_dir / ".trash"

    @property
    def cookies_file(self) -> Path:
        return self.data_dir / "cookies.txt"

    @property
    def auth_enabled(self) -> bool:
        return not self.auth_disabled

    @property
    def auth_configured(self) -> bool:
        """Login is on but no password is set yet: every page shows the setup hint instead."""
        return bool(self.username and self.password_hash)

    @property
    def forward_auth(self) -> bool:
        """AUTH_HEADER only counts behind a trusted proxy; without TRUSTED_PROXIES anybody could send the header."""
        return bool(self.auth_header and self.trusted_proxies)

    @property
    def music_server(self) -> str:
        """navidrome | jellyfin | plex | "" (none)."""
        if self.music_server_env in ("navidrome", "jellyfin", "plex"):
            return self.music_server_env
        if self.music_server_env in ("none", "off", "false"):
            return ""
        if self.navidrome_user and self.navidrome_password:
            return "navidrome"
        if self.jellyfin_api_key:
            return "jellyfin"
        if self.plex_token:
            return "plex"
        return ""

    def connections(self) -> list[dict]:
        """Welche Anbindungen eingerichtet sind (fuer die Uebersicht; nur ob, nie Werte).
        Navidrome and Plex only show up when they are the music server (or, for Navidrome, when none is chosen yet)."""
        server = self.music_server
        return [
            {"name": "Prowlarr", "ok": bool(self.prowlarr_api_key), "need": "PROWLARR_API_KEY"},
            {"name": "SABnzbd", "ok": bool(self.sabnzbd_api_key), "need": "SABNZBD_API_KEY"},
            *([{"name": "Navidrome", "ok": bool(self.navidrome_user and self.navidrome_password), "need": "NAVIDROME_USER/NAVIDROME_PASSWORD"}]
              if server in ("navidrome", "") and self.music_server_env not in ("none", "off", "false") else []),
            *([{"name": "Plex", "ok": bool(self.plex_token), "need": "PLEX_TOKEN"}] if server == "plex" else []),
            {"name": "Radarr", "ok": bool(self.radarr_api_key), "need": "RADARR_API_KEY"},
            *([{"name": "Lidarr", "ok": True, "need": "LIDARR_API_KEY"}] if self.lidarr_api_key else []),
            {"name": "Sonarr", "ok": bool(self.sonarr_api_key), "need": "SONARR_API_KEY"},
            {"name": "Jellyfin", "ok": bool(self.jellyfin_api_key), "need": "JELLYFIN_API_KEY"},
            {"name": "TMDB", "ok": bool(self.tmdb_token), "need": "TMDB_TOKEN"},
            {"name": "Container-Logs", "ok": bool(self.watchdog_logs_token), "need": "WATCHDOG_LOGS_TOKEN"},
        ]


settings = Settings()
