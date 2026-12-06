# Installation

Saugstube needs one folder for its data and your media folder (the one SABnzbd downloads into). Every service is optional;
**System › Setup** shows what is missing after the first start.

- [Docker Compose](#docker-compose) · [Unraid](#unraid) · [TrueNAS SCALE](#truenas-scale) · [Portainer](#portainer)
- [Reverse proxy](#reverse-proxy) · [Forward auth](#forward-auth-authelia-authentik) · [Updating](#updating) · [Try the demo](#demo)

## Docker Compose

```bash
mkdir saugstube && cd saugstube
```

```bash
curl -fsSLO https://raw.githubusercontent.com/Don-Wombat/saugstube/main/compose.yaml
```

```bash
curl -fsSL -o .env https://raw.githubusercontent.com/Don-Wombat/saugstube/main/.env.example
```

```bash
chmod 600 .env
```

Edit `.env`: at least `PUID`/`PGID` (owner of your media folder), `MEDIA_PATH`, `SAUGSTUBE_PASSWORD` and the services you use.
Saugstube reaches the services by container name, so it joins their Docker network `ARR_NETWORK` (default `arr`). If you
don't have a shared network yet:

```bash
docker network create arr
```

and attach your containers to it (`docker network connect arr prowlarr` and so on), or use IP addresses in the URLs instead.

```bash
mkdir -p data && sudo chown 1000:1000 data
```

(use your `PUID:PGID`), then start it:

```bash
docker compose up -d
```

Open `http://<host>:8080`, sign in and go to **System › Setup**.

## Unraid

The template is in [`deploy/unraid/saugstube.xml`](../deploy/unraid/saugstube.xml). Until it is listed in Community Apps,
copy it to `/boot/config/plugins/dockerMan/templates-user/my-saugstube.xml` on your server and pick **saugstube** under
*Docker › Add Container › Template*. It runs as `nobody:users` (99:100). In bridge mode use
`http://<server-ip>:<port>` for the service URLs.

## TrueNAS SCALE

Apps › Discover Apps › ⋮ › **Install via YAML**, paste [`deploy/truenas/saugstube.yaml`](../deploy/truenas/saugstube.yaml)
and adjust the values marked with `<-`. Create a dataset for `/data` owned by `apps` (568:568) first.

## Portainer

Stacks › Add stack › **Web editor**: paste [`compose.yaml`](../compose.yaml) and change `env_file: .env` to
`env_file: stack.env`. Under *Environment variables › Advanced mode* paste your filled-in [`.env.example`](../.env.example);
Portainer stores it as `stack.env`.

## Reverse proxy

Remove `ports:` from `compose.yaml`, attach Saugstube to the proxy's network, point the proxy host to
`http://saugstube:8080` and set

```bash
TRUSTED_PROXIES=nginx-proxy-manager
```

(container name, IP or network of the proxy, comma separated). From then on only the proxy may connect, and the login
lockout counts the real client address from `X-Forwarded-For`. Live updates use server-sent events; Saugstube sends
`X-Accel-Buffering: no`, so nginx needs no extra setting.

## Forward auth (Authelia, Authentik)

If your proxy already asks for a login, let it pass the user on and skip the second login:

```bash
AUTH_HEADER=Remote-User
```

The header is only trusted on requests from `TRUSTED_PROXIES` and removed from all others. Keep `SAUGSTUBE_PASSWORD` set as a
fallback for direct access, or set `AUTH_DISABLED=true` if nothing but the proxy can reach the container.

## Updating

```bash
docker compose pull && docker compose up -d
```

System › Tasks shows a hint when a new release is out. yt-dlp is not part of the image: it lives in `data/venv` and updates
itself at start and once a day. To stay on a version, set `SAUGSTUBE_VERSION=0.17.0` in `.env`.

## Demo

```bash
curl -fsSLO https://raw.githubusercontent.com/Don-Wombat/saugstube/main/compose.demo.yaml
```

```bash
docker compose -f compose.demo.yaml up -d
```

Made-up music, upgrades, movies and shows; nothing is downloaded or changed, data lives in memory only. With
`TMDB_TOKEN=<token> docker compose -f compose.demo.yaml up -d` the Discover shelves show real TMDB data.

## Building from source

```bash
git clone https://github.com/Don-Wombat/saugstube.git && cd saugstube
```

```bash
docker compose -f compose.yaml -f compose.build.yaml up -d --build
```
