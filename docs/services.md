# Connecting your services

**System › Setup** checks each of these live. Everything is optional; the part of the UI that needs a missing service says so.

## Network

Saugstube talks to the services by URL. In Docker that is usually the container name inside a shared network
(`http://prowlarr:9696`), so put Saugstube into that network (`ARR_NETWORK`). Ports are the container ports, not the
published ones. If the setup page says *"The name … is unknown here"*, Saugstube is in a different network; use the host IP
and the published port instead (`http://192.168.1.10:9696`). Services behind a URL base need it in the URL
(`http://radarr:7878/radarr`).

## Prowlarr

`PROWLARR_URL`, `PROWLARR_API_KEY` (Settings › General). Used for the Usenet search, the daily upgrade scan and the search
under *Music › Add*. Only Usenet indexers count. Every search asks all indexers: keep `UPGRADE_BATCH` within their API
limits; Saugstube shows when an indexer has hit its limit.

## SABnzbd

`SABNZBD_URL`, `SABNZBD_API_KEY` (Config › General), `SABNZBD_CATEGORY` (default `saugstube`).

1. In SABnzbd create the category under *Config › Categories*. Its folder must be inside the media folder Saugstube sees.
2. Saugstube reads the finished download from the path SABnzbd reports. If both containers mount the media folder at the same
   path (`/media`), nothing else is needed.
3. If not, map the paths like "Remote Path Mappings" in Radarr:

   ```bash
   SABNZBD_PATH_MAP=/downloads:/media
   ```

   SABnzbd's path on the left, the same folder inside Saugstube on the right; several pairs comma separated. The setup page
   compares SABnzbd's folder with the folders it can see and suggests the line.

Saugstube moves whole releases into `MUSIC_DIR/Albums`. Keep `MUSIC_DIR` inside the media folder so this is a move, not a copy.

## Music server

`MUSIC_SERVER` picks who gets a library scan after downloads, upgrades and deletions. Empty = the first one configured.

| | Scan | Playlists | Stars and ratings kept on upgrade |
|---|---|---|---|
| **Navidrome** (`NAVIDROME_URL`, `NAVIDROME_USER`, `NAVIDROME_PASSWORD`, an admin) | yes | `.m3u` read automatically, stale ones removed | yes |
| **Jellyfin** (`JELLYFIN_URL`, `JELLYFIN_API_KEY`) | music libraries only | `.m3u` in the library folder | – |
| **Plex** (`PLEX_URL`, `PLEX_TOKEN`) | music libraries only | import the `.m3u` once | – |
| **none** (`MUSIC_SERVER=none`) | – | `.m3u` files next to the music | – |

The music server's library folder must be `MUSIC_DIR` (the `.m3u` files use paths relative to it). Plex token: open any item,
*Get Info › View XML*, the address contains `X-Plex-Token=…`.

## Radarr and Sonarr

`RADARR_URL`/`RADARR_API_KEY`, `SONARR_URL`/`SONARR_API_KEY` (Settings › General). Needed for *Movies & Shows* and for adding
from *Discover*. Each needs at least one root folder and a quality profile.

The **stream (AltMount)** box when adding a movie or show puts the tag `STREAM_TAG` (default `stream`, created if missing) on
it. Radarr/Sonarr decide where the download goes, so set them up once: give the streaming client (AltMount) the tag `stream`
and *Client Priority* 1, and leave SABnzbd without a tag at a higher number such as 50 (*Show Advanced*). A client without a
tag is used for everything, tagged items included, so without the priorities a tagged movie may still go to SABnzbd. Set
`STREAM_TAG=` (empty) to hide the box if you don't stream.

## Lidarr

`LIDARR_URL`, `LIDARR_API_KEY` (Settings › General). Optional. With it:

- *Add › Lidarr* searches whole albums (Lidarr's own MusicBrainz search) and hands them to Lidarr, which downloads them with
  its own indexers and quality profile. A new artist is added without monitoring their other albums. *Album to Lidarr* in
  a song's edit row searches that song's album.
- The upgrade scan leaves out songs Lidarr already has a file of (the song keeps the note "already in Lidarr").

Quality profile, metadata profile and root folder for new artists: *System › Settings › Lidarr* (default: the first one).
Lidarr's root folder does not have to be inside `MUSIC_DIR`, but if your music server should show both, put it there.

## Spotify and Deezer

Nothing to configure. Add a public playlist or album link under *Playlists*; every track is looked up on YouTube Music
(official audio first) and loaded like a substitute. The upgrade scan later looks for better versions on Usenet.

- **Deezer**: whole playlists and albums through the public API.
- **Spotify**: without signing in, Spotify only shows the **first 100 tracks** of a list (the Web API no longer returns other
  people's playlists to new apps). For longer lists export them as CSV, e.g. with [Exportify](https://exportify.app), and
  import the file under *Add › Import a track list*; the sync then searches every row.

## Jellyfin

`JELLYFIN_URL`, `JELLYFIN_API_KEY` (Dashboard › API Keys). Gives the "Because you watched …" shelf and the library scan button
on *Movies & Shows*; as music server see above.

## TMDB

`TMDB_TOKEN`: the *API Read Access Token* from themoviedb.org › Settings › API (free account). Needed for *Discover* movies and
shows. `TMDB_REGION` sets the country for streaming providers and charts (default from `LANGUAGE`: US or DE).

## Optional

- `SAUGSTUBE_API_TOKEN`: read-only JSON API (`/api/status`, `/api/downloads`, `/api/upgrades`) for monitoring tools.
- `WATCHDOG_URL`, `WATCHDOG_LOGS_TOKEN`: raw container logs on the Logs page via
  [homelab-watchdog](https://github.com/Don-Wombat/homelab-watchdog).
