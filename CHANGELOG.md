# Changelog

All notable changes. Versions follow [semantic versioning](https://semver.org); until 1.0 settings and folder names may still
change between minor versions, and the release notes say how.

## [Unreleased]

### Added
- **Preview in the search** (Add › YouTube / SoundCloud): every result has a 30 s player, loaded only when you press play;
  one preview plays at a time. SoundCloud results link to the track page instead of the API address.

### Fixed
- "stream (AltMount)": the line under a new movie or show names the tag from `STREAM_TAG` instead of always "stream".
  `STREAM_TAG=` (empty) now hides the box instead of trying to create a tag without a name. The services guide explains
  the download client priorities Radarr/Sonarr need, so tagged downloads really go to AltMount.

### Changed
- The lines under the header and the sub navigation end flush with the content instead of running to the edges of the screen.
- README lists the AltMount streaming option under Movies and shows and in the requirements.
- Dependencies: httpx 0.29.0, mutagen 1.48.1, numpy 2.5.5.

## [0.18.0] - 2026-12-07

Updating needs no change. Lidarr is optional: set `LIDARR_URL` and `LIDARR_API_KEY` in `.env` (see `.env.example`).

### Added
- **Spotify and Deezer** playlists and albums as a source. The tracks are looked up on YouTube Music (official audio first)
  and loaded like substitutes; removed tracks go to the trash as with SoundCloud and YouTube. Spotify without sign-in lists
  the first 100 tracks; longer lists can be imported as CSV.
- **Import a track list** (Add): one "Artist - Title" per line or a CSV export from Exportify, TuneMyMusic, Soundiiz and
  similar tools, into an existing playlist or a new one without a source.
- **Lidarr**: *Add › Lidarr* hands whole albums to Lidarr (artist added if new, without monitoring their other albums),
  *Album to Lidarr* from a song, and the upgrade scan skips songs Lidarr already has a file of.
- **Settings page** (System › Settings): sync interval, limits, upgrade scan, language, music server, trash, Discover country
  and Lidarr profiles without editing `.env` or restarting. Paths, addresses and secrets stay in `.env`.

### Fixed
- Playlists page: adding, renaming or pausing a playlist no longer rearranges the cards into a different number of columns;
  a long link without a break point (Spotify) no longer makes the page wider than a phone screen.
- Lidarr search: album covers show again (Lidarr now serves them from `images.lidarr.audio`), as small thumbnails.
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
