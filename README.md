# nook

A cozy, pastel, single-page dashboard for a homelab. One small Python process polls
the things you run (servers, media apps, downloads, backups, containers, uptime
checks), keeps a little history, and streams every change to the page live. The page
is plain HTML/CSS/JS with hand-drawn SVG mascots that breathe, blink and doze, tuned
so it can stay open all day on a wall tablet or a phone without warming it up.

Every integration is optional and off until you configure it: cards for things you
don't run never appear, and nothing is polled for them.

## Features

- **Servers** – one card per host from [Glances](https://github.com/nicolargo/glances):
  CPU (per core), memory, temperature, network chart, uptime, busiest containers and
  processes with sparklines, Intel iGPU engines (optional sidecar), self-hosted GitHub
  Actions runners, monthly egress for a cloud VM.
- **Storage** – every filesystem on every host as a drive mascot (asleep when the disk
  is spun down), growth over 24 h / 7 d and a "full in ~N days" estimate, plus a pooled
  media array (mergerfs/snapraid) with SMART health, if you have the exporters.
- **Media** – Jellyfin now playing (direct / remux / transcode, hardware or CPU), fresh
  on the shelf, library counts, recently watched by everyone (or everyone but you);
  Jellyseerr requests.
- **Downloads** – download client status (qBittorrent: speeds and active transfers),
  Sonarr/Radarr queues and calendars, Prowlarr indexer status, VPN status (Gluetun; exit
  IP shown to signed-in users only).
- **Upkeep** – Backrest (restic) plans, Docker containers on several hosts with a
  restart button (through a socket proxy that allows nothing else), Tailscale devices
  and key expiry, a log of recent phone alerts.
- **Uptime** – HTTP/TCP checks every minute with 24 h and 7 d bar history.
- **Home** – weather (Open-Meteo, no key), "this week" (new episodes + movie releases),
  a [Baby Buddy](https://github.com/babybuddy/babybuddy) card with a 24 h
  feed/diaper/sleep timeline, and "who's online" for a game server.
- **Alerts** – debounced rules (service down, host unreachable, disk nearly full,
  running hot, backup failed, container crashed, import stuck, download client offline, ...) shown on the page and
  pushed to your phone through [Apprise](https://github.com/caronc/apprise) (ntfy,
  Pushover, Telegram, email, ...), with quiet hours, reminders for critical alerts,
  recovery notices and a morning summary.
- **Profiles** – per-person layout (hide/reorder sections and cards), weather city,
  Jellyfin user and nav-bar shortcuts; picked from a menu, or created automatically for
  users behind an SSO proxy.
- **PWA** – installable, works offline with the last shell, phone layout with foldable
  cards, `Ctrl+K` palette to jump to any service or search Jellyfin/Jellyseerr.

## Architecture

```
 Glances, Jellyfin, *arr, qBittorrent, Backrest, Docker API, ...      (your services)
        │  HTTP polls, each on its own schedule; failures are isolated
        ▼
 app/collectors.py   one async function per source → a small JSON dict
 app/uptime.py       HTTP/TCP checks, 5-minute buckets, 8 days on disk
        │
        ▼
 app/hub.py          latest value per key + short histories; drops unchanged updates
 app/alerts.py       rules → debounced alerts/events → Apprise
        │
        ▼
 app/server.py       aiohttp: /api/events (Server-Sent Events), /api/state, profiles,
        │            image proxy, static files
        │            (app/guest.py: the allowlisted view for guests, i.e. non-members)
        ▼
 app/static/         index.html + app.js + style.css: one page, cards re-rendered by
                     morphing the DOM so CSS animations never restart
```

A collector that fails keeps its last good data on the page and the card shows
"can't reach it". Collectors poll slower while nobody has the page open. State that
should survive a restart (uptime history, alert state, profiles, disk growth) lives in
small JSON files under `data/`.

## Quick start (Docker Compose)

1. `cp .env.example .env && chmod 600 .env`, then fill in the keys for the apps you use.
2. `mkdir -p config data && cp config.example.yaml config/config.yaml`, then edit
   `config/config.yaml`: delete the blocks you don't need and point the rest at your
   services (see [Configuration](#configuration)). nook runs as UID 1000, so `data/`
   must be writable by it (`sudo chown 1000:1000 data` if your user has another UID).
3. Optional phone alerts: `cp apprise.example.txt config/apprise.txt` and add a destination.
4. `docker compose up -d --build`, then open `http://127.0.0.1:8088` (or your `NOOK_PORT`; set
   `NOOK_BIND` in `.env` to your LAN address to reach it from other devices, and list the names you open
   it by under `profiles.member_hosts`: any other host name gets the read-only guest view).

Optional sidecars are Compose profiles:

```sh
docker compose --profile docker --profile igpu up -d --build
```

- `docker` – a [docker-socket-proxy](https://github.com/Tecnativa/docker-socket-proxy)
  for this host's containers card (`docker.hosts` → `http://dockerproxy:2375`).
- `igpu` – Intel iGPU usage via `intel_gpu_top` (`gpu: http://igpu:8089` on a host).

Glances on each server: `glances -w` (or its Docker image) listens on `:61208`. For the
extras (every filesystem without waking sleeping disks, busiest processes, CI runners)
run `tools/glances-shim.py` next to it (port 61209; it listens on 127.0.0.1 unless you set
`SHIM_BIND` to an address nook can reach) and set that host's `procs:` URL. For CI runner
cards it reads runner folders matching `SHIM_CI_DIRS` (default `~/actions-runner*`); runners in
containers are matched to their cgroup by a bind-mounted home under a folder named
`SHIM_CI_HOMES` (default `runner-homes`, i.e. `<anywhere>/runner-homes/<runner name>`), and
runners inside VM-isolated containers by the cgroup dirs in `SHIM_VM_CGROUPS` (see the
script's docstring). Services on the Docker host itself are reachable from nook as
`host.docker.internal`.

**Containers on other hosts.** To show another machine's containers, run a read-only
[docker-socket-proxy](https://github.com/Tecnativa/docker-socket-proxy) on it (the same
image and `dockerproxy/haproxy.cfg.template` as the `docker` profile, without
`ALLOW_RESTARTS` unless you want restart buttons for it), publish its port only to the
network nook runs on, and add it under `docker.hosts` as `{name: <host>, url:
http://<that host>:<port>}`. Never point nook at a Docker daemon's own TCP API.

## Configuration

Two files: `config/config.yaml` (what to watch; reloaded on restart) and `.env`
(secrets). `config.example.yaml` documents every key inline.

### config.yaml

| Key | Purpose |
|---|---|
| `greeting_name` | Name in the greeting ("good morning, …"); profiles can override it |
| `nook_url` | Where nook is reachable; the link attached to phone alerts |
| `link_hosts` | `{fetch host: browser host}` – rewrite hosts in every link (e.g. LAN name → VPN name) |
| `public_links` | `{"<host label>:<port>": public URL}` – send links for an app to its public URL |
| `hosts[]` | Servers: `id`, `glances` (required); `name`, `role`, `href`, `nic`, `color`, `procs`, `fs_skip`, `gpu`, `gpu_name`, `egress`, `ci`, `quiet_alerts` |
| `storage` | Pooled array exporters: `host`, `name`, `disks`, `pool`, `health`, `mounts` |
| `apps.<name>` | `url` (API base nook fetches) and optional `href` (what the browser opens) for `jellyfin`, `jellyseerr`, `qbittorrent`, `sonarr`, `radarr`, `prowlarr`, `gluetun`, `backrest`, `babybuddy` |
| `apps.jellyfin.me` / `.hidden_users` | Your Jellyfin user (for "everyone but me"); users never shown as viewers |
| `apps.backrest.ignore_plans` | Backrest plan ids to leave out |
| `apps.babybuddy.ios_app` / `.bridge_container` | `false` = plain web links on iOS; a sync container to alert on (e.g. `owlet-babybuddy-bridge`) |
| `apps.babybuddy.feed_gap_min` | Feedings closer together than this many minutes count as one session (default `15`) |
| `docker.hosts[]` | `{name, url, restart}` Docker API endpoints (socket proxies); `docker.ui` = `{name, url}` "open" link |
| `uptime.<group>[]` | `{name, url, href?, public?}` checks; `url` is `http(s)://…` or `tcp://host:port`; `public: true` shows the row to guests |
| `weather` | `{name, lat, lon, unit: celsius\|fahrenheit, href?}` |
| `public_ip` | `true` to show the public IP (api.ipify.org) and alert when it changes |
| `tailscale` | `{socket, servers: [device names to alert on]}` (mount the socket, see compose.yaml) |
| `game_server` | `{name, host, url, public_players?}` of a status sidecar (format below); `public_players: true` shows players' names to guests |
| `alerts` | `quiet_hours: "23:00-06:30"`, `morning_summary: "07:30"` |
| `profiles` | `member_hosts`, `public_hosts`, `public_profiles` (default `false`), `guest_media` (default `false`), `home_emails`, `new_profile_hidden` (see Security) |

### Environment (.env)

| Variable | Default | Purpose |
|---|---|---|
| `NOOK_BIND` | `127.0.0.1` | Host address Compose publishes nook on (also a member host while `profiles.member_hosts` is empty) |
| `NOOK_PORT` | `8088` | Port nook listens on inside the container; Compose publishes the same port on the host and both healthchecks follow it |
| `TZ` | `UTC` | Time zone for quiet hours and the morning summary |
| `NOOK_JELLYFIN_KEY` | – | Jellyfin API key |
| `NOOK_JELLYSEERR_KEY` | – | Jellyseerr API key |
| `NOOK_QBIT_USER` / `NOOK_QBIT_PASS` | – | qBittorrent Web UI login |
| `NOOK_SONARR_KEY` / `NOOK_RADARR_KEY` / `NOOK_PROWLARR_KEY` | – | *arr API keys |
| `NOOK_BACKREST_USER` / `NOOK_BACKREST_PASS` | – | Backrest login |
| `NOOK_BABYBUDDY_TOKEN` | – | Baby Buddy API token |
| `NOOK_GITHUB_TOKEN` | – | Optional fine-grained read-only token for CI runner cards |
| `NOOK_APPRISE_CONFIG` | `/config/apprise.txt` | Alert destinations file |
| `NOOK_CONFIG` | `/config/config.yaml` | Config file path |
| `NOOK_DATA` | `/data` | State directory |

## Common changes

**Add a server.** Run Glances on it (`glances -w`), optionally `tools/glances-shim.py`,
and add an entry under `hosts:` with at least `id` and `glances`. Restart nook
(`docker compose restart nook`); the card, its storage group and its alert rules
(unreachable, hot, disk/memory/CPU) appear on their own.

**Add an uptime check.** Add `{name: X, url: http://host:port/path}` (or
`tcp://host:port`) under a group in `uptime:` and restart. A check is up when it
answers with any status below 500; failures are retried once before counting, and an
outage longer than 3 minutes raises a critical alert.

**Add an alert rule.** Add a line to `Alerts.conditions()` in `app/alerts.py`:

```python
yield (id, severity, title, detail, for_seconds, link)
```

`severity` is `critical` (high-priority push, re-sent every 12 h while active) or
`warning`; the condition must hold for `for_seconds` before it fires, and recoveries go
out as low-priority `info`. Conditions read the latest collector data through
`self.hub.last_ok`. One-off events (no recovery) go in `Alerts.events()`.

**Add a tile.**
1. `app/collectors.py`: an `@collector("mykey", every=60, needs="mything.url")` async
   function returning a small dict (raise on failure; the card keeps its last data).
2. `app/static/index.html`: `<div class="card c-mint s4" data-card="mycard"></div>` in a section.
3. `app/static/app.js`: `CARDS.mycard = { deps: ["mykey"], render() { const d = D("mykey"); … } }`.
   For phones, add `PEEK.mycard` (the one-line folded header) and optionally `MINI.mycard`.
4. Rebuild. Bump `?v=` in `index.html` and `sw.js` when `app.js`/`style.css` change so
   installed copies refresh.

### Exporter formats

nook reads a few small JSON endpoints that aren't part of any standard tool; anything
that serves these shapes works.

- `storage.disks` → `{"sda": {"used", "free", "total", "percent", "state": "idle"|"active", "idle_for": "1h 2m"}, …}`
- `storage.pool` → `{"used", "free", "total", "percent"}` (optional; summed from the disks otherwise)
- `storage.health` → `{"sda": {"power": "active"|"idle"|"idle_c"|"standby", "power_raw", "temp", "temp_age", "model", "hours", "smart_ok"}, …}`
- host `egress` → `{"tx", "rx", "tx_pct", "limit", "usage"}` (bytes; `limit`/`usage` are display text)
- `game_server.url` + `/status` →
  `{"server": {"state": "up"|"down", "status", "world", "version", "build", "build_updated", "started", "last_save", "cpu_pct", "mem"}, "players": [{"name", "online", "since", "last_seen", "sessions", "total_s", "week_s"}], "online_now", "capacity", "today": {"play_s", "players"}, "peak": {"n"}}`
  (times are Unix seconds)

## Security

- **Keep it on your LAN or VPN.** nook has no login of its own. Members can see internal
  hostnames and IPs, restart containers on hosts marked `restart: true`, send a test alert,
  and make nook fetch a public web page (the shortcut icon lookup). `NOOK_BIND` defaults to
  `127.0.0.1`; set it to a LAN or VPN address, or put nook behind a reverse proxy with
  authentication.
- **Members are an allowlist.** A request is a member only when its `Host`, and every
  `X-Forwarded-Host` / `Forwarded: host=` hop it carries, is listed in
  `profiles.member_hosts` (host names or IPs, optionally `host:port`; a name without a port
  matches any port). Everything else is the shared, read-only **guest**: an unlisted name
  (DNS rebinding, a reverse proxy that rewrites `Host` without `X-Forwarded-Host`), a malformed
  `Host`, an unlisted forwarded hop. With `member_hosts` empty only `localhost`, `127.0.0.1`,
  `[::1]` and `NOOK_BIND` count, and nook logs a warning at start-up. If a reverse proxy reaches
  nook by one of those names and rewrites `Host` to it, list your real names instead. Entries
  in `member_hosts` / `public_hosts` are normalised at start-up (scheme, path and trailing dot
  dropped, lower-cased, IDNs converted to punycode); an entry that still isn't a host stops nook
  with an error naming it.
- **Public hosts.** List any hostname reachable from the internet in `profiles.public_hosts`.
  A request that names one (by `Host`, `X-Forwarded-Host` or `Forwarded`) is always the guest,
  whatever cookie or identity header it carries.
- **What a guest gets** is an allowlist per data key (`app/guest.py`): uptime as up/down
  counts (plus rows marked `public: true`), weather without the place or coordinates, the game
  server's state and online count (players' names only with `game_server.public_players`),
  alerts with a generic title per kind ("A server is offline", "Storage is nearly full"), and a
  greeting without a name. With `profiles.guest_media: true` it also gets media titles
  (Jellyfin, Jellyseerr, Sonarr/Radarr) without viewer, requester or device names. Anything not
  listed, including any field added later, is never sent to a guest. Links survive only if they
  point at a `public_links` URL; error messages are replaced by a generic one. A guest can't
  pick, create or edit profiles, list profiles or Jellyfin users, load Jellyfin posters, fetch
  links, restart containers or send a test alert.
- **Behind an SSO proxy** (Authelia, Authentik, oauth2-proxy, …) nook can read the
  `Remote-Email` / `Remote-User` / `Remote-Name` headers to give each person a profile
  (at most 20 profiles). On a public host that only happens with
  `profiles.public_profiles: true`; set it only if an auth proxy in front of the public host
  authenticates every request and strips client-sent `Remote-*` headers. Profiles are
  preferences, not access control. Make sure your proxy strips any client-supplied `Remote-*`
  headers before forwarding.
- **Cross-site requests.** Every `POST` / `PUT` / `DELETE` must be `Content-Type:
  application/json` and carry an `Origin` naming the host it was sent to (or `Sec-Fetch-Site:
  same-origin`); anything else gets a 403, so another site can't drive a member's browser.
- **Headers.** Every response carries a `Content-Security-Policy` (scripts from nook only, no
  inline scripts, no framing), `X-Content-Type-Options: nosniff` and `Referrer-Policy:
  same-origin`. Shortcuts accept only http(s) links and `data:image/…` icons (at most 50).
- **Limits.** At most 10 live streams (`/api/events`) per client address and 200 in total.
- **Link lookups** (the shortcut icon fetch) only reach public internet addresses: nook
  resolves the name first and refuses loopback, private, link-local, IPv4-compatible and
  site-local IPv6 and other special ranges, on every redirect too. Poster thumbnails are
  decoded only as PNG/JPEG/GIF/WebP/ICO and refused above 40 megapixels.
- **Docker access goes through a socket proxy**, never the raw socket.
  `dockerproxy/haproxy.cfg.template` (adapted from docker-socket-proxy) allows exactly the
  two calls nook makes, `GET /containers/json` and `POST /containers/<name>/restart`, and
  denies everything else (no inspect, logs, archive, export, attach or events); drop
  `ALLOW_RESTARTS` for a strictly read-only proxy. Proxies on other hosts should be read-only.
- **Secrets** live only in `.env` and `config/apprise.txt` (both git-ignored). Use
  read-only API users/tokens where the app supports them.
- The container runs as UID 1000 with a read-only root filesystem, no capabilities and
  `no-new-privileges`; only `data/` is writable. The `igpu` sidecar keeps only `PERFMON`
  (as UID 0 in its container: an added capability doesn't reach a non-root user under
  `no-new-privileges`), with a read-only root filesystem and `no-new-privileges`.

## Keeping it cheap to leave open

Loop animations stay on the compositor: they animate only `transform`/`opacity` with
literal keyframe values, never layout properties. Animated SVG parts are promoted to
their own layers (`liftSvgs` in `app.js`) to keep Safari/WebKit repaint cost low. Sections scrolled off screen pause their loops, data updates morph the
DOM instead of replacing it, remote posters are served as small copies, and
`prefers-reduced-motion` turns animation off. `tools/perf.py` and `tools/mem.py`
measure CPU/style/layout cost and memory of an open tab in headless Chromium.

## Development

```sh
python -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt
NOOK_CONFIG=config/config.yaml NOOK_DATA=./data python app/server.py
python -m unittest discover -s tests
```

Or with Docker only:

```sh
docker build -t nook:local .
docker run --rm -v "$PWD:/src:ro" nook:local python -m unittest discover -s /src/tests
```

`tools/shot.py` takes desktop and phone screenshots and reports JS errors and
horizontal overflow (see its docstring for the Playwright command).

## Credits

Fonts: [Fredoka](https://fonts.google.com/specimen/Fredoka) and
[Nunito](https://github.com/googlefonts/nunito), SIL Open Font License
(`app/static/fonts/OFL.txt`). `dockerproxy/haproxy.cfg.template` is adapted from
[Tecnativa/docker-socket-proxy](https://github.com/Tecnativa/docker-socket-proxy)
(Apache-2.0). Weather by [Open-Meteo](https://open-meteo.com/).

## License

MIT, see [LICENSE](LICENSE).
