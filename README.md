# Saugstube

A self-hosted music and media companion for homelabs that already run the *arr stack. Saugstube keeps your SoundCloud and
YouTube playlists in sync with a local music library, finds better versions of those tracks on Usenet and only replaces them
after you approved, and gives you one place to discover and add movies and shows for Radarr and Sonarr.

The interface is available in **English and German** (switch in the header) and works on phones as a web app.

## Features

**Music**
- **Playlist sync** from SoundCloud (likes, sets) and YouTube playlists via yt-dlp. New tracks are downloaded, removed ones go
  to a trash folder, every playlist becomes a folder plus an `.m3u` for Navidrome.
- **Substitutes**: if a track cannot be downloaded (DRM, geo-block, deleted), Saugstube looks for the same song on YouTube and
  retries later.
- **Upgrades from Usenet**: a daily scan searches your indexers (Prowlarr) for better versions of low-quality tracks, downloads
  whole releases through SABnzbd, finds the track inside and checks it (Chromaprint fingerprint, spectrum, length). You get a
  suggestion with previews of both versions and decide: replace, reject or never search again. Replaced files can be undone.
- **Quality strand** for every track: Opus · AAC 160 · MP3 320 · FLAC (FLAC is stored as Opus 256).
- **Add songs** by search or link (YouTube, SoundCloud, anything yt-dlp knows) or from Usenet.
- **Duplicates** by fingerprint, Navidrome **stars and ratings** carried over when a file is replaced, a **trash** with restore.

**Movies and shows**
- **Discover**: shelves from TMDB (trending, top rated, new on digital/Blu-ray, popular on streaming services in your country,
  "because you watched" from Jellyfin, new seasons of your Sonarr shows). Add to Radarr/Sonarr with profile, folder and season
  selection in two clicks.
- **Library view** of Radarr and Sonarr with monitoring, search, removal and a live download queue.

**Usenet**
- Search all indexers through Prowlarr, upload NZB files, schedule downloads and move finished ones into a target folder.

**Around it**
- Live updates over server-sent events, a calm page that never moves under your mouse pointer.
- Logs page with Saugstube's own log, Radarr/Sonarr/Prowlarr logs and SABnzbd warnings.
- Read-only JSON API with a bearer token for monitoring tools.

## Requirements

Saugstube is the glue between services you already run. Only the music folder is required; every service is optional and the
matching part of the UI tells you what is missing.

| Service | Used for |
|---|---|
| Docker + Compose | running Saugstube |
| A music folder | the library (playlists and albums) |
| Navidrome | playing the music; playlists, library scan, stars/ratings |
| Prowlarr + SABnzbd | Usenet search, upgrades, NZB downloads |
| Radarr + Sonarr | movies and shows |
| TMDB API token (free) | Discover for movies and shows |
| Jellyfin | "because you watched" shelf, library scan |

## Installation

1. **Get the code** on your Docker host:

   ```bash
   git clone https://github.com/Don-Wombat/saugstube.git
   ```

   ```bash
   cd saugstube
   ```

2. **Create the configuration** and protect it:

   ```bash
   cp .env.example .env
   ```

   ```bash
   chmod 600 .env
   ```

   Open `.env` and set at least:
   - `PUID`/`PGID`: the user that owns your media folder,
   - `MEDIA_PATH`: your media folder on the host (the same one SABnzbd downloads into), mounted as `/media`,
   - `MUSIC_DIR`: the music folder inside it (default `/media/music`, which Navidrome should use as its library),
   - `SAUGSTUBE_PASSWORD`: a long password for the web login,
   - the URLs and API keys of the services you use (API keys are under *Settings › General* in Prowlarr, Radarr and Sonarr,
     under *Config › General* in SABnzbd).

3. **Network**: Saugstube reaches your services by container name. Put the name of the Docker network they share into
   `ARR_NETWORK`, or create one and attach your containers to it:

   ```bash
   docker network create arr
   ```

4. **Folders**: create the data folder and make sure the container user can write it and the music folder:

   ```bash
   mkdir -p data
   ```

   ```bash
   sudo chown -R 1000:1000 data
   ```

   (Use your `PUID:PGID` instead of `1000:1000`.)

5. **SABnzbd**: create a category named like `SABNZBD_CATEGORY` (default `saugstube`) whose folder is inside the media folder.
   SABnzbd and Saugstube must see the media folder under the same path (`/media`), so download paths match.

6. **Start**:

   ```bash
   docker compose up -d --build
   ```

   Open `http://<your-host>:8080` and sign in with `SAUGSTUBE_USERNAME` (default `admin`) and your password. Add a playlist
   under *Music › Playlists*; the first sync starts right away.

### Behind a reverse proxy

Recommended for anything beyond your LAN. In `compose.yaml` remove the `ports:` section and attach the container to your
proxy's network, then point the proxy host to `http://saugstube:8080` and set:

```bash
TRUSTED_PROXIES=nginx-proxy-manager
```

(the container name, IP or network of your proxy). From then on only the proxy may connect, and the login lockout uses the real
client address from `X-Forwarded-For`. Server-sent events need no extra proxy settings; Saugstube sends
`X-Accel-Buffering: no` itself.

### Password hash instead of a plain password

```bash
docker exec -it saugstube python -m saugstube.auth
```

Put the printed value into `SAUGSTUBE_PASSWORD_HASH` and remove `SAUGSTUBE_PASSWORD`.

### Updating

```bash
git pull
```

```bash
docker compose up -d --build
```

yt-dlp is not part of the image: it lives in `data/venv` and updates itself at start and once a day.

## Configuration

All settings live in `.env`; [`.env.example`](.env.example) lists and explains every variable. The most important ones:

| Variable | Default | Meaning |
|---|---|---|
| `LANGUAGE` | `en` | UI language without browser preference, language of background messages (`en`, `de`) |
| `SAUGSTUBE_USERNAME` / `SAUGSTUBE_PASSWORD` | `admin` / – | web login; without a password the UI stays locked |
| `TRUSTED_PROXIES` | – | reverse proxy allowed to set `X-Forwarded-*` |
| `MUSIC_DIR` | `/media/music` | music library inside the container |
| `SYNC_INTERVAL` | `21600` | seconds between playlist syncs |
| `UPGRADE_BATCH` | `100` | tracks per daily upgrade scan (mind your indexers' API limits) |
| `TMDB_REGION` | from `LANGUAGE` | country for streaming providers and charts |
| `TRASH_DAYS` | `14` | days before deleted files are gone for good |

## Development

```bash
./test.sh
```

creates a virtual environment in `.venv-test` and runs the test suite (Python 3.11+). The app is FastAPI + Jinja + htmx with
SQLite, no build step. Texts are written in German in the source and translated in
[`app/saugstube/translations/en.json`](app/saugstube/translations/en.json); `tests/test_i18n.py` fails when a text has no
translation.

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
