# Saugstube

[![tests](https://github.com/Don-Wombat/saugstube/actions/workflows/tests.yml/badge.svg)](https://github.com/Don-Wombat/saugstube/actions/workflows/tests.yml)
[![release](https://img.shields.io/github/v/release/Don-Wombat/saugstube)](https://github.com/Don-Wombat/saugstube/releases)
[![image](https://img.shields.io/badge/image-ghcr.io-blue)](https://github.com/Don-Wombat/saugstube/pkgs/container/saugstube)
[![license](https://img.shields.io/github/license/Don-Wombat/saugstube)](LICENSE)

A self-hosted music and media companion for homelabs that already run the *arr stack. Saugstube keeps your SoundCloud,
YouTube, Spotify and Deezer playlists in sync with a local music library, finds better versions of those tracks on Usenet and
replaces them only after you have listened and approved, and gives you one place to discover and add movies and shows for
Radarr and Sonarr.

![Discover: shelves of movies with posters, one picked out large](docs/screenshots/discover.png)

English and German interface · works on phones as a web app · image for amd64 and arm64

## Try it

The demo runs without any other service, with made-up music, movies and shows. Nothing is downloaded or changed.

```bash
docker run --rm -p 8080:8080 -e DEMO=true ghcr.io/don-wombat/saugstube
```

Then open <http://localhost:8080>.

## Quick start

```bash
curl -fsSLO https://raw.githubusercontent.com/Don-Wombat/saugstube/main/compose.yaml
```

```bash
curl -fsSL -o .env https://raw.githubusercontent.com/Don-Wombat/saugstube/main/.env.example
```

Fill in `.env` (media folder, password, the services you use), then:

```bash
docker compose up -d
```

Sign in at `http://<host>:8080` and open **System › Setup**: it checks every service and folder and tells you which `.env`
line to change. Step by step, plus Unraid, TrueNAS and Portainer: [docs/installation.md](docs/installation.md).

## How it works

```mermaid
flowchart LR
  A[SoundCloud / YouTube playlist] -->|yt-dlp| B[(Music library<br>+ .m3u)]
  B --> C[Daily upgrade scan]
  C -->|search| D[Prowlarr]
  D -->|whole release| E[SABnzbd]
  E --> F{Check: fingerprint,<br>spectrum, length}
  F -->|suggestion with previews| G[You decide]
  G -->|replace| B
  B -->|scan| H[Navidrome / Jellyfin / Plex]
```

## Features

**Music**
- **Playlist sync** from SoundCloud (likes, sets), YouTube, Spotify and Deezer playlists. New tracks are downloaded, removed
  ones go to a trash folder, every playlist becomes a folder plus an `.m3u` for your music server.
- **Substitutes**: if a track cannot be downloaded (DRM, geo-block, deleted), Saugstube looks for the same song on YouTube and
  tries again later.
- **Upgrades from Usenet**: a daily scan searches your indexers for better versions of low-quality tracks, downloads the whole
  release through SABnzbd, finds the track in it and checks it (Chromaprint fingerprint, spectrum, length). You get a
  suggestion with previews of both versions and decide: replace, reject or never search again. Replacements can be undone.
- **Quality strand** for every track: Opus · AAC 160 · MP3 320 · FLAC (FLAC is stored as Opus 256).
- **Spotify and Deezer** playlists and albums as a source: every track is found on YouTube Music and later upgraded from
  Usenet like any other.
- **Add songs** by search or link (YouTube, SoundCloud, anything yt-dlp knows) or from Usenet, or **import a track list**
  (one "Artist - Title" per line, or a CSV from Exportify, TuneMyMusic, Soundiiz).
- **Lidarr**: hand whole albums to Lidarr; songs Lidarr already has are left out of the upgrade scan.
- **Duplicates** by fingerprint, Navidrome **stars and ratings** carried over when a file is replaced, a **trash** with restore.

**Movies and shows**
- **Discover**: shelves from TMDB (trending, top rated, new on digital and Blu-ray, popular on streaming services in your
  country, "because you watched" from Jellyfin, new seasons of your Sonarr shows). Add to Radarr or Sonarr with profile,
  folder and seasons in two clicks.
- **Library** of Radarr and Sonarr with monitoring, search, removal and a live download queue.
- **Stream instead of download**: tick *stream (AltMount)* when adding a movie or show, and Radarr/Sonarr hand it to
  [AltMount](https://github.com/kipsilabs/altmount), which streams the release straight from Usenet instead of storing it
  ([setup](docs/services.md#radarr-and-sonarr)).

**Usenet**
- Search all indexers through Prowlarr, upload NZB files, schedule downloads, move finished ones into a target folder.

**Around it**
- **Setup page** that checks every service live and names the cause of a problem: wrong key, other Docker network, wrong port,
  URL base, SABnzbd folder not visible (with the `SABNZBD_PATH_MAP` that fixes it).
- Live updates, and a calm page: nothing moves under your mouse pointer while parts of it reload.
- **Settings page** for intervals and limits, no restart; secrets stay in `.env`.
- Login with username and password, or forward auth behind Authelia/Authentik.
- Logs of Saugstube, Radarr, Sonarr, Prowlarr and SABnzbd in one place; read-only JSON API for monitoring.

## Screenshots

| Upgrade suggestions | Songs with their quality |
|---|---|
| ![Upgrade suggestions with fingerprint, spectrum and previews of both versions](docs/screenshots/upgrades.png) | ![Song list with source, quality strand and filters](docs/screenshots/songs.png) |
| **Movies and shows** | **Setup** |
| ![Radarr library with download queue](docs/screenshots/movies.png) | ![Setup page checking every service](docs/screenshots/setup.png) |

<p>
  <img src="docs/screenshots/mobile-discover.png" width="260" alt="Discover on a phone">
  <img src="docs/screenshots/mobile-upgrades.png" width="260" alt="Upgrades on a phone">
</p>

Screenshots come from the demo mode (`DEMO=true`), the Discover shelves from TMDB.

## Requirements

Saugstube is the glue between services you already run. Only the music folder is required; every service is optional and the
matching part of the UI tells you what is missing.

| Service | Used for |
|---|---|
| Docker (amd64 or arm64) | running Saugstube |
| A music folder | the library (playlists and albums) |
| Navidrome, Jellyfin or Plex | playing the music; library scan after changes (Navidrome also: playlists, stars) |
| Prowlarr + SABnzbd | Usenet search, upgrades, NZB downloads |
| Radarr + Sonarr | movies and shows |
| AltMount | streaming movies and shows from Usenet instead of downloading them |
| Lidarr | whole albums; its songs are skipped by the upgrade scan |
| TMDB API token (free) | Discover for movies and shows |
| Jellyfin | "because you watched" shelf |

How to connect each one: [docs/services.md](docs/services.md).

## How is it different from …

- **Lidarr** manages artists and whole albums from indexers. Saugstube starts from playlists you already curate on
  SoundCloud, YouTube, Spotify or Deezer, works per track and asks before it replaces anything. Both work together: albums go
  to Lidarr from Saugstube, and Saugstube leaves Lidarr's songs alone.
- **spotDL** and similar tools download a Spotify playlist once from YouTube. Saugstube keeps syncing, and then looks for better
  sources on Usenet instead of staying at YouTube quality.
- **Soularr** feeds Lidarr's wanted list from Soulseek. Saugstube uses your existing Prowlarr and SABnzbd.

## Configuration

Everything lives in `.env`; [`.env.example`](.env.example) explains every variable. The most important ones:

| Variable | Default | Meaning |
|---|---|---|
| `SAUGSTUBE_USERNAME` / `SAUGSTUBE_PASSWORD` | `admin` / – | web login; without a password the UI stays locked |
| `MEDIA_PATH` / `MUSIC_DIR` | – / `/media/music` | media folder on the host, music library inside it |
| `SABNZBD_PATH_MAP` | – | only if SABnzbd sees the media folder under another path |
| `MUSIC_SERVER` | first configured | `navidrome`, `jellyfin`, `plex` or `none` |
| `TRUSTED_PROXIES` / `AUTH_HEADER` | – | reverse proxy, forward auth |
| `LANGUAGE` | `en` | UI language without browser preference, language of background messages (`en`, `de`) |
| `SYNC_INTERVAL` / `UPGRADE_BATCH` | `21600` / `100` | seconds between syncs, tracks per daily upgrade scan |

Problems: [docs/troubleshooting.md](docs/troubleshooting.md). Changes per version: [CHANGELOG.md](CHANGELOG.md).

## Development

```bash
./test.sh
```

creates a virtual environment and runs the test suite. FastAPI + Jinja + htmx with SQLite, no build step. See
[CONTRIBUTING.md](CONTRIBUTING.md).

## Security

See [SECURITY.md](SECURITY.md). Please report vulnerabilities privately via *Security › Report a vulnerability*.

## Third-party components

- [htmx](https://htmx.org) (0BSD) and [idiomorph](https://github.com/bigskysoftware/idiomorph) (0BSD), bundled in
  `app/saugstube/static`.
- [IBM Plex](https://github.com/IBM/plex) fonts (SIL Open Font License 1.1).
- [yt-dlp](https://github.com/yt-dlp/yt-dlp), [ytmusicapi](https://github.com/sigma67/ytmusicapi), FFmpeg and Chromaprint at
  runtime.
- Movie and show data from [TMDB](https://www.themoviedb.org). This product uses the TMDB API but is not endorsed or certified
  by TMDB. Charts from Deezer, music metadata from MusicBrainz.

Only download content you are allowed to download in your country.

## License

[MIT](LICENSE)
