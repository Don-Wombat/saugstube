# Changelog

All notable changes. Versions follow [semantic versioning](https://semver.org); until 1.0 settings and folder names may still
change between minor versions, and the release notes say how.

## [Unreleased]

### Fixed
- Demo mode with a real `TMDB_TOKEN`: no shelves built from made-up shows ("Because you watched", new seasons), only real TMDB
  shelves.

## [0.17.0] - 2026-12-06

First public release, as a ready-made image for linux/amd64 and linux/arm64 (`ghcr.io/don-wombat/saugstube`).

### Added
- **Setup page** (System › Setup): checks every service, folder and the login live and names the cause of a problem (wrong
  key, name not resolvable = different Docker network, wrong port, URL base, SABnzbd folder not visible) with the `.env` line
  that fixes it.
- **SABnzbd path mapping** `SABNZBD_PATH_MAP`, like "Remote Path Mappings" in Radarr, for setups where SABnzbd sees the media
  folder under another path. The setup page suggests the value.
- **Music server of your choice**: `MUSIC_SERVER=navidrome|jellyfin|plex|none`. Jellyfin and Plex get a scan of their music
  libraries after changes; Navidrome additionally gets playlists cleaned up and stars/ratings carried over. Without any music
  server the `.m3u` playlists still work.
- **Demo mode** `DEMO=true`: made-up library, upgrades, downloads, movies and shows, fake services, nothing is downloaded or
  changed (`compose.demo.yaml`). With a real `TMDB_TOKEN` the Discover shelves come from TMDB.
- **Forward auth** `AUTH_HEADER` (Authelia, Authentik, oauth2-proxy), only honoured from `TRUSTED_PROXIES`.
- **Update hint** on the System page when a newer release exists (daily GitHub check, `UPDATE_CHECK=false` turns it off).
- Language switch English/German, username + password login, direct mode without reverse proxy.
- Templates for Unraid (`deploy/unraid`) and TrueNAS SCALE "Install via YAML" (`deploy/truenas`).

### Changed
- New installations use English folder names: `Albums` for whole releases and `Playlists/.trash` for the trash. Existing
  `Saugstube-Alben` and `.papierkorb` folders are found and kept.
- `compose.yaml` pulls the published image; `compose.build.yaml` builds from source.

### Security
- FastAPI 0.165, Jinja2 3.1.6 and python-multipart 0.0.34 (fixes for several known vulnerabilities in the versions before).
- yt-dlp solves YouTube's JavaScript challenges with Node.js instead of deno: every deno build bundles a library with a
  critical vulnerability. System packages are upgraded at build time; the release image passes the Trivy scan.
