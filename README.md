# Pulse — Telegram → Jellyfin Library Downloader

Send a file, magnet, torrent, HTTP link or Google Drive link in your
Telegram chat; Pulse downloads it (qBittorrent or aria2 for torrents, Telethon / gdown), renames it
cleanly, drops it into the right Jellyfin library folder and triggers a
library refresh. A LAN-only web panel handles setup, live progress,
queue control and an optional SMB share of the library.

Version 2.0.0 is a modular rebuild of the original single-file stack.
It is **drop-in compatible**: same `data/` layout, `jobs.db` schema,
`web.json` format, `.env` keys, panel URLs and Telegram commands.

## Features

- **Telegram userbot** (Telethon) listening on one or more chats.
- **Download types:** Telegram documents (resume-safe `.part` files),
  magnets, `.torrent` files, direct HTTP(S), Google Drive
  (aria2+cookies when `data/gdrive_cookies.txt` exists, else gdown).
- **Smart rename:** strips release noise (`1080p`, `WEB-DL`, `x265`, …),
  formats `S02E03`, keeps `(Year)` — Jellyfin matches first time.
- **Queue:** 3 workers, priority jumps, duplicate detection, retries
  (3 attempts), disk-space guard, progress cards with speed/ETA/peers,
  flood-wait handling, job recovery after restart (aria2 GIDs and
  `.part` files resume instead of restarting).
- **Web panel** (FastAPI, port 8787): admin login, Telegram login flow
  (code + 2FA), chat picker, Jellyfin settings/test, aria2 secret,
  live transfers with pause/resume/cancel, job queue, bot start/stop,
  SMB share enable/disable, version + update check.
- **SMB share** of the library for other LAN devices (optional).

## Telegram commands

| Command | Effect |
|---|---|
| `/movies` `/series` `/anime` `/4k` `/songs` | alone: set default folder; before a link/file: use for that download only |
| `/p` or `/priority` | priority download (folder may follow: `/p /anime <link>`) |
| `status` | workers, queue, active aria2 transfers, completed count |
| `cancel <ID>` | cancel active or queued job (ID from the card/`status`) |
| `help` | command help |

Just send a file/link with no command to use the current default folder.

## Architecture

```
pulse/
  config.py       settings, /data/.env handling, library folders
  commands.py     Telegram message grammar (pure, unit-tested)
  rename.py       smart rename, torrent leftover purge, path safety
  jobs.py         SQLite job store (original schema, WAL)
  downloaders.py  file / magnet / torrent / http / gdrive implementations
  aria2_client.py aria2 RPC wrapper + daemon management
  qbittorrent.py  qBittorrent Web API client (category-isolated)
  jellyfin.py     library refresh + status (stdlib HTTP)
  bot.py          Telegram handler, queue, workers, recovery, shutdown
  web.py          FastAPI panel (all endpoints, bot subprocess control)
  auth.py         scrypt passwords, web.json, signed session cookies
  smb.py          Samba share management
  netguard.py     LAN-only source-IP guard for the panel
  updates.py      GitHub release update check (report-only)
static/           panel UI (self-contained, no CDNs)
scripts/          lan-lock.sh, update.sh, pulse-firewall.service
tests/            unit tests (core runs on stdlib only)
```

Efficiency notes: fully async bot; workers wait on an event instead of
busy-polling; aria2 progress polling backs off (2s while resolving
metadata → 5s while transferring); Telegram progress edits throttled
to one per 4s per message; panel polls `/api/state` every 2.5s.

## Data layout (unchanged from v1)

```
data/                 (BOT_BASE_DIR, mounted at /data)
  telegram.session    Telegram login (mode 600)
  jobs.db             SQLite job history (mode preserved)
  web.json            panel admin + SMB config (mode 600)
  .env                TG_*, JELLYFIN_*, ARIA2_SECRET (mode 600)
  logs/               bot.log, aria2c.log, aria2.session
  smb.cred            (legacy, kept 600)
library/              (LIBRARY_ROOT, mounted at /library)
  movies/ series/ anime/ 4k/ songs/
```

## Network model — read this

Pulse is designed so **nothing is reachable from the internet**, and
the panel is not reachable over IPv6 at all:

- **Outbound** IPv4/IPv6 is fine (Telegram, trackers, Drive, Jellyfin).
- **Panel inbound:** compose publishes 8787 on the **LAN IPv4 only**
  (`host_ip: ${PANEL_BIND_IP:-192.168.1.17}`). It is never bound to
  `0.0.0.0` or `[::]`.
- **Container network:** dedicated bridge `pulse-net` with IPv6 ULA
  subnet `fd42:7d3a:11ab:17::/64` (private, non-routable) + masquerade.
  Nothing outside can route inbound to a ULA address.
- **aria2 RPC (6800)** listens on container localhost and is **never
  published**.
- **SMB (445)** is published on the same LAN IPv4 only, and only does
  anything when you enable the share in the panel.
- **Host firewall:** `scripts/lan-lock.sh` adds DOCKER-USER rules —
  IPv4 allow 8787 from RFC1918, DROP otherwise; IPv6 DROP 8787 in
  DOCKER-USER + INPUT; UFW rules too if UFW is active. Idempotent,
  `--check` verifies rules + listeners, `--allow-tailscale` also
  allows Tailscale CGNAT `100.64.0.0/10` (off by default).
- **App guard:** the panel itself rejects non-private source IPs
  (`PULSE_ALLOW_PUBLIC=false` default; `PULSE_ALLOW_TAILSCALE=true`
  opts Tailscale in) and logs rejections.

Install the firewall rules + boot persistence:

```bash
sudo scripts/lan-lock.sh
scripts/lan-lock.sh --check
sudo cp scripts/pulse-firewall.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now pulse-firewall
```

## Setup (fresh install)

```bash
cp .env.example .env        # set ARIA2_SECRET at minimum
docker compose build
docker compose up -d
sudo scripts/lan-lock.sh
```

Open `http://192.168.1.17:8787` from the LAN, create the panel admin,
then Setup → enter Telegram API ID/hash + phone → send code → verify →
Load my chats → tick the download chat(s) → Save. Set Jellyfin URL/key
and test. Send a magnet in the chat to confirm end-to-end.

## Upgrading an existing v1 stack

Your `data/` and `library/` carry over untouched. See the deploy steps
in the release notes; in short: back up the stack, replace code files
(keep `data/`, `library/`, `.env`), `docker compose build && docker
compose up -d`, verify `/healthz`, panel login (one fresh login is
expected — session cookies are now timed), bot status and a test
download. Rollback = restore the backed-up code files and rebuild;
data formats did not change, so no data rollback is needed.

## Updates & releases

- Versioning: SemVer. `VERSION` file + `pulse.__version__` must match
  the git tag (`vX.Y.Z`); CI enforces it on release.
- The panel shows the current version and checks GitHub releases
  (`PULSE_GITHUB_REPO=owner/repo`) — it **reports** updates only.
  Upgrading from a web panel would be remote code execution, so it is
  deliberately not a button.
- Upgrade on the server:

```bash
scripts/update.sh --check   # current vs latest
scripts/update.sh           # backup -> fetch -> build -> healthcheck
                            # -> automatic rollback on failure
```

- Release process: update `CHANGELOG.md` + `VERSION` +
  `pulse/__init__.py`, commit, `git tag vX.Y.Z && git push --tags`.
  The release workflow runs tests, builds the image and publishes a
  GitHub release with the changelog section as notes.

## Configuration reference

| Variable | Default | Meaning |
|---|---|---|
| `BOT_BASE_DIR` | `/data` | session, jobs.db, web.json, .env, logs |
| `LIBRARY_ROOT` | `/library` | library root |
| `LIB_DEFAULT` | `movies` | default folder (name or path) |
| `TG_API_ID` / `TG_API_HASH` / `TG_PHONE` / `TG_CHANNEL_ID` | — | Telegram (panel can set) |
| `JELLYFIN_URL` / `JELLYFIN_KEY` | `http://192.168.1.38:8096` / — | Jellyfin |
| `ARIA2_SECRET` | — | aria2 RPC secret (set one!) |
| `PANEL_BIND_IP` | `192.168.1.17` | LAN IPv4 the panel/SMB publish on |
| `PULSE_ALLOW_PUBLIC` | `false` | allow non-private panel clients (don't) |
| `PULSE_ALLOW_TAILSCALE` | `false` | allow 100.64.0.0/10 panel clients |
| `PULSE_GITHUB_REPO` | — | `owner/repo` for update checks |
| `MAX_WORKERS` / `MAX_RETRIES` / `MIN_FREE_GB` / `UI_SECS` | 3 / 3 / 5 / 4 | queue tuning |

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt pytest httpx
.venv/bin/python -m pytest tests -q     # full suite
python3 -m unittest discover -s tests   # core suite, stdlib only
```

## Security notes

- Secrets are never logged; secret files are forced to mode 600.
- All mutating panel endpoints require the admin session; login is
  throttled; passwords are scrypt-hashed; cookies are signed, timed,
  HttpOnly, SameSite=Lax.
- Filenames are sanitised and destinations whitelisted (no path
  traversal); subprocess calls use argument lists (no shell injection).
- The container runs privileged for the in-container SMB server. If
  you don't use SMB, you can drop `privileged`/`SYS_ADMIN` in compose.
