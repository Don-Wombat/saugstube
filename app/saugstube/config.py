"""Einstellungen aus der Umgebung (.env im Stack-Ordner, per env_file).

Alles Fachliche (Playlists, Grenzen) kommt spaeter in die Datenbank und wird in der Oberflaeche gepflegt;
hier stehen nur Pfade, Adressen und Geheimnisse.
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
    albums_name: str = field(default_factory=lambda: _env("ALBUMS_DIR_NAME", "Saugstube-Alben"))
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
    navidrome_url: str = field(default_factory=lambda: _env("NAVIDROME_URL", "http://navidrome:4533"))
    navidrome_user: str = field(default_factory=lambda: _env("NAVIDROME_USER"))
    navidrome_password: str = field(default_factory=lambda: _env("NAVIDROME_PASSWORD"))
    # Movies and shows
    radarr_url: str = field(default_factory=lambda: _env("RADARR_URL", "http://radarr:7878"))
    radarr_api_key: str = field(default_factory=lambda: _env("RADARR_API_KEY"))
    sonarr_url: str = field(default_factory=lambda: _env("SONARR_URL", "http://sonarr:8989"))
    sonarr_api_key: str = field(default_factory=lambda: _env("SONARR_API_KEY"))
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
    # Tests: keine Hintergrundaufgaben (yt-dlp-Installation, Scheduler) beim Start der App
    background: bool = field(default_factory=lambda: _env("SAUGSTUBE_BACKGROUND", "1") != "0")

    @property
    def playlists_dir(self) -> Path:
        return self.music_dir / self.playlists_name

    @property
    def albums_dir(self) -> Path:
        return self.music_dir / self.albums_name

    @property
    def previews_dir(self) -> Path:
        return self.data_dir / "previews"

    @property
    def trash_dir(self) -> Path:
        """Versteckter Ordner im selben Mount (mv statt Kopie); Navidrome uebergeht Ordner mit Punkt (2026-11-07 mit 0.64.2 geprueft)."""
        return self.playlists_dir / ".papierkorb"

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

    def connections(self) -> list[dict]:
        """Welche Anbindungen eingerichtet sind (fuer die Uebersicht; nur ob, nie Werte)."""
        return [
            {"name": "Prowlarr", "ok": bool(self.prowlarr_api_key), "need": "PROWLARR_API_KEY"},
            {"name": "SABnzbd", "ok": bool(self.sabnzbd_api_key), "need": "SABNZBD_API_KEY"},
            {"name": "Navidrome", "ok": bool(self.navidrome_user and self.navidrome_password), "need": "NAVIDROME_USER/NAVIDROME_PASSWORD"},
            {"name": "Radarr", "ok": bool(self.radarr_api_key), "need": "RADARR_API_KEY"},
            {"name": "Sonarr", "ok": bool(self.sonarr_api_key), "need": "SONARR_API_KEY"},
            {"name": "Jellyfin", "ok": bool(self.jellyfin_api_key), "need": "JELLYFIN_API_KEY"},
            {"name": "TMDB", "ok": bool(self.tmdb_token), "need": "TMDB_TOKEN"},
            {"name": "Container-Logs", "ok": bool(self.watchdog_logs_token), "need": "WATCHDOG_LOGS_TOKEN"},
        ]


settings = Settings()
