# Security policy

## Supported versions

Only the latest release (and `main`) gets fixes. There are no release branches; update with `docker compose pull`.

## Reporting a vulnerability

Please **do not open a public issue** for security problems. Use GitHub's private vulnerability reporting instead:
**Security → Report a vulnerability** on this repository. You will get an answer within a week. Please include the affected
file or endpoint, steps to reproduce and the impact you expect.

## Threat model in short

Saugstube is meant to run **inside a home network**, ideally behind a reverse proxy and reachable only from the LAN or a VPN.
It holds API keys for Prowlarr, SABnzbd, Radarr, Sonarr, Jellyfin, Plex and TMDB and a Navidrome admin account, downloads files
from the internet and writes into your media folder. Treat its `.env` (chmod 600) and `data` folder like a password store, and
do not expose it to the internet without an additional layer such as a VPN or an authenticating proxy.

What the code does to limit the damage if something goes wrong:

| Area | Measure |
|---|---|
| Login | username + password (scrypt hash, constant-time comparison), the UI stays locked until a password is set, throttling per client address plus a global brake after repeated failures |
| Sessions | HMAC-signed `HttpOnly`/`SameSite=Lax` cookies, `Secure` over HTTPS, bound to username and password hash (changing the password signs everyone out) |
| Requests | same-origin check for every state-changing request (CSRF), `X-Frame-Options: DENY`, CSP `frame-ancestors 'none'; base-uri 'none'; form-action 'self'`, `nosniff`, safe redirects only to local paths |
| Reverse proxy | only the proxy in `TRUSTED_PROXIES` may set `X-Forwarded-*`; with a proxy configured, direct requests from other containers get 403 except `/healthz` and the token API |
| Forward auth | the `AUTH_HEADER` (e.g. `Remote-User`) is only honoured on requests from `TRUSTED_PROXIES` and stripped from all others; without `TRUSTED_PROXIES` it is ignored |
| Demo mode | `DEMO=true` uses its own data under `/data/demo`, answers every service with a local fake and refuses all changes |
| API | read-only, off unless `SAUGSTUBE_API_TOKEN` is set, bearer token compared in constant time |
| Files | uploads limited in size and type (NZB, cookies.txt), target folders restricted to the media folder, names validated; files are written to a temporary name and moved into place |
| External tools | yt-dlp, FFmpeg and fpcalc are started with argument lists (no shell); titles and release names from the internet are treated as data |
| Images | the poster proxy only fetches over HTTPS from a fixed list of artwork hosts (TMDB, TheTVDB, fanart.tv, ...) |
| Container | runs as an unprivileged user (`PUID`, default 1000), `no-new-privileges`, all capabilities dropped; release images are scanned with Trivy and ship an SBOM and build provenance |

## Things you should do

- Set a long `SAUGSTUBE_PASSWORD` (12+ characters). Use `AUTH_DISABLED=true` only behind a proxy that authenticates for you.
- Put Saugstube behind a reverse proxy with HTTPS and set `TRUSTED_PROXIES`.
- Restrict the proxy host to your LAN/VPN (e.g. an access list in Nginx Proxy Manager).
- Give the Navidrome account a strong password; it needs admin rights for playlist and scan operations.
- A `cookies.txt` for yt-dlp contains a logged-in session: use a separate account if you can.
- Keep the image current (`docker compose pull && docker compose up -d`; System › Tasks shows when a release is out); yt-dlp
  updates itself daily.
