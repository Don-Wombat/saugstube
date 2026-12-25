# Changelog

All notable changes. Versions follow [semantic versioning](https://semver.org); until 1.0 settings and folder names may still
change between minor versions, and the release notes say how.

## [Unreleased]

### Changed
- Discover: the tip at the top of Movies and Shows always comes from "Popular on streaming services" (all providers);
  the other shelves only when nothing without a status and with a picture is left there.

## [0.19.0] - 2026-12-25

Updating needs no change. No database migration.

### Added
- **Preview in the search** (Add › YouTube / SoundCloud): every result has a 30 s player, loaded only when you press play;
  one preview plays at a time. SoundCloud results link to the track page instead of the API address.
- **AltMount check**: System › Connections and the overview warn when the AltMount download client in Radarr/Sonarr is not
  limited to the `STREAM_TAG` tag (it would then load everything), carries other tags too, or an indexer is pinned to it.
- **Shrink guard you can release**: if a source suddenly returns far fewer entries (account or fetch problem), the sync keeps
  holding back the cleanup over several runs, and the playlist card offers "Accept shorter list" for when the tracks were
  really removed. A list yt-dlp could fetch only partly no longer sends anything to the trash.

### Fixed
- Upgrades: a release of the same album in better quality now replaces the existing album file instead of silently keeping
  the old one; undo brings the old file back. WAV, AIFF, WavPack and APE count as lossless.
- Upgrades: several race conditions between scan, album take-along, replace, undo and removing a track (no second
  suggestion or download for the same track, staging is never deleted under a running check, a closed suggestion stays
  closed). A track named like its artist ("Black Sabbath") keeps its search title; artist names are only removed as whole words.
- Downloads: a cancelled download is no longer revived by the status poll, cancelling during post-processing also clears
  SABnzbd's history and files, and the same release is not started twice.
- Sync: a hanging or failing yt-dlp only fails that track, not the whole sync; `:` and `%` in playlist names work; missing
  files are only reloaded for tracks with a source, and not at all if every file is gone (missing mount).
- Moving or renaming: open upgrades, running downloads, stars and ratings follow the track; renaming never overwrites a
  foreign `.m3u`; removing a playlist closes its open upgrades.
- Trash: restoring while a sync runs says so in the row instead of waiting minutes; errors show as a short state over the
  button with the details in the tooltip.
- Login: the attempt limit also holds for parallel attempts. API token comparison no longer fails on non-ASCII headers.
  SABnzbd/Navidrome errors no longer contain the URL with the API key.
- Radarr/Sonarr: queues with up to 2000 entries (Sonarr lists every episode); a failed row action keeps the row with a
  warning; a non-JSON answer gives a clear error.
- Database: a migration step and its version number are written together, so an interrupted start cannot block later ones.
- "stream (AltMount)": the line under a new movie or show names the tag from `STREAM_TAG` instead of always "stream".
  `STREAM_TAG=` (empty) now hides the box and the AltMount check instead of trying to create a tag without a name. The
  services guide explains the download client priorities Radarr/Sonarr need, so tagged downloads really go to AltMount.
- Calm page: buttons no longer move after a click ("Sync now" on Discover, "Replace all N without deviations"), automatic
  refreshes wait while a click is still answered, the search card on Add and Movies spans the full width again, opening
  the same Discover tile twice no longer hangs on "loading", and network errors mark the button as failed.

### Changed
- The lines under the header and the sub navigation end flush with the content instead of running to the edges of the screen.
- Phone: the movie and show search shows its progress under poster and title, its selects fit the row.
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
