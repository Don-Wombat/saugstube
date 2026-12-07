# Troubleshooting and FAQ

Start with **System › Setup**. It names the cause for most problems and shows the `.env` line to change; restart the container
after editing `.env`:

```bash
docker compose up -d
```

## The login page says no password is set
Set `SAUGSTUBE_PASSWORD` (12+ characters) or `SAUGSTUBE_PASSWORD_HASH` (`docker exec -it saugstube python -m saugstube.auth`)
and restart. Behind Authelia/Authentik use `AUTH_HEADER` instead, see [installation](installation.md#forward-auth-authelia-authentik).

## "Direct access blocked: please open through the reverse proxy"
`TRUSTED_PROXIES` is set, so only the proxy may connect. Open Saugstube through the proxy, or empty `TRUSTED_PROXIES` for
direct access on port 8080.

## A service is "not reachable" or "the name is unknown"
Saugstube is not in the service's Docker network. Add the network as `ARR_NETWORK` (`docker inspect prowlarr` shows it under
*Networks*), or use the host IP and published port in the URL.

## Usenet downloads finish but are never imported
SABnzbd reports a path Saugstube cannot see. The setup page shows SABnzbd's folder and suggests `SABNZBD_PATH_MAP`. Also check
that the container user (`PUID:PGID`) may write the download folder; Saugstube removes it after the import.

## Files belong to the wrong user / "not writable"
Saugstube runs as `PUID:PGID` and needs write access to `./data` and `MUSIC_DIR`:

```bash
sudo chown -R 1000:1000 data /path/to/media/music
```

## YouTube downloads fail with "Sign in to confirm you're not a bot"
YouTube limits downloads from server IPs. Export cookies of a logged-in browser in Netscape format and upload them under
*Music › Playlists* (cookies). yt-dlp updates itself daily; most other YouTube problems go away with the next update.

## A Spotify playlist stops at 100 tracks

Spotify shows only the first 100 tracks to visitors who are not signed in. Export the playlist as CSV (Exportify, TuneMyMusic,
Soundiiz) and import it under *Add › Import a track list*, into the same playlist or a new one.

## Tracks from Spotify, Deezer or a list are "not found on YouTube"

The search wants the same length (within 10 s or 5 %) and most words of the title, and skips other versions (live, remix,
sped up, ...) unless the original is one. They are searched again after `FALLBACK_RETRY_DAYS`; under *Songs › No source* you
can give a link of your own.

## The upgrade scan finds nothing
Check on the Upgrades page whether indexers hit their API limit, and on the setup page whether Prowlarr has active Usenet
indexers. Tracks already at MP3 320 or better are not searched. Never-searched tracks are listed; `UPGRADE_BATCH` limits how
many are searched per day.

## Where is my data?
`data/saugstube.db` (SQLite) holds playlists, tracks, upgrades and settings; music lives in `MUSIC_DIR`. Back up both. Deleted
files stay in `Playlists/.trash` for `TRASH_DAYS` days and can be restored under *System › Statistics*.

## Does Saugstube phone home?
Only to the services you configure, to TMDB/Deezer/YouTube Music/MusicBrainz for Discover and metadata, and once a day to the
GitHub API to look for a new release (`UPDATE_CHECK=false` turns that off).

## Is this legal?
Saugstube is a tool. Only download what you are allowed to download where you live.
