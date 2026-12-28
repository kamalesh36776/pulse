# Changelog

All notable changes to Pulse are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
versions follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [2.8.4] - 2026-12-29

### Fixed
- Reviewer pass on 2.8.3: cancel cleanup validates the staging
  path resolves inside a real .pulse-staging tree before deleting
  (".." segments and symlinks refused, partial deletion under a
  bogus staging root blocked too). Collision naming is a shared
  capped helper (finalize/rename/gdown): the (2)/(3) counter can
  no longer be truncated away into an infinite loop on near-limit
  filenames, and same-second fallback names are unique.
  entrypoint probes the aria2 RPC port instead of trusting pgrep
  alone and warns on short/placeholder ARIA2_SECRET (bot safety
  net warns too). Telegram login connect failures disconnect the
  half-open client and return an error instead of leaking/500.
  finalize_cancel_requests SELECT-gates its UPDATE so the worker
  loop stops writing to the WAL every second. Unknown-size
  Telegram downloads never write a resume sidecar (sequential
  fallback restarts from zero, documented). Panel card transient
  edit failures retry once instead of leaving a stale card.
  scrypt verify floor raised to the issued n=2**14 (legacy hashes
  were always 2**14, so no real login breaks). smb.py docstring
  corrected (host Samba, no privileged container).

## [2.8.3] - 2026-12-29

### Fixed
- Cancelling a queued job via Telegram now forgets its ID in
  the bot's known-pending set, so a later panel Retry
  (cancelled -> pending) is picked up by the running bot
  instead of being skipped until restart.

## [2.8.2] - 2026-12-29

### Fixed
- Reviewer pass on 2.8.1: bare-filename videos (no year/episode
  folder) no longer lose their renamed companion subtitles in
  staging finalization. Telegram duplicate skip now patches final
  progress metadata, removes the per-job staging folder, and
  detects TV episodes already in Show/Season XX/. Hybrid v1+v2
  qBittorrent torrents are de-duplicated in /api/state speed and
  the panel UI (all hash forms exposed); qBittorrent rows in
  Overview/Downloads get Pause/Resume/Cancel buttons matched to
  their Pulse job by hash or pulse-job tag. Library Browser
  rejects direct dot-path browsing (.pulse-staging) and library
  folder listing hides dot entries. Test app.js path is
  CWD-independent; README no longer claims a privileged container.

## [2.8.1] - 2026-12-29

### Fixed
- Reviewer pass on 2.8.0 (6 bugs + polish): Telegram file stranded
  in staging after a crash now finalizes into the library instead
  of being marked done and abandoned; duplicate-in-library skip
  checks dest again. Finalize collisions increment (2) -> (3)
  with truncation instead of overwriting; qBittorrent temp-path
  Subs/ subfolders are preserved so subtitle rescue finds them,
  and same-language Subs get an index fallback instead of being
  left behind. STALL_TIMEOUT_MINS/QBIT_UID/QBIT_GID are honoured
  from compose/host env. Bot log handle no longer leaks an FD per
  watchdog restart. Panel renders live qBittorrent transfers
  (Overview + Downloads, de-duplicated against jobs); Library
  Browser hides .pulse-staging. Secret inputs clear after save,
  remaining sync refresh/cleanup moved off the event loop.

## [2.8.0] - 2026-12-29

### Added
- Resilience: bot auto-restart watchdog in the panel (backoff,
  max 5 consecutive crashes, never fights a deliberate panel /
  Telegram-login stop, shutdown is not treated as a crash);
  zero-restart config reload — panel Jellyfin/qBittorrent saves
  SIGHUP the bot to reload .env and every job re-reads .env, so
  engine/Jellyfin changes apply from the next job.
- Size-aware disk guard (file size + reserve) in Telegram,
  aria2 and qBittorrent watchers; zero-progress stall watchdog
  (STALL_TIMEOUT_MINS, default 30, 0 disables, paused exempt —
  slow-but-moving torrents never trip it).
- Rename polish: sample extras (<100 MB, only when a feature is
  present) skipped; Subs/Subtitles subfolder subtitles rescued
  beside single-video features.
- qBittorrent staging permissions honour QBIT_UID/QBIT_GID
  (chown + 775) instead of always 777.
- Panel: Retry button for failed/cancelled jobs and Clear
  finished (routes + job-store retry/clear/prune, prune to 500
  finished rows at bot startup; retry clears paused/progress and
  is picked up by the running bot); live qBittorrent transfers
  in /api/state (2 s cache, speed de-duplicated); CSRF header
  guard on mutating API calls; background tabs pause polling.
- Modular refactor blueprint (downloaders/ + web/ packages)
  noted as future work, not done in this release.

## [2.7.3] - 2026-12-29

### Fixed
- External review (Gemini) verified point by point; real findings
  fixed: panel no longer echoes TG_API_HASH / JELLYFIN_KEY in
  /api/state (blank field on save keeps the saved secret, inputs are
  password fields), "cancel foo" typo no longer cancels the latest
  job, already-clean filenames count as renamed (qBittorrent
  completion), MKV audio/subtitle numbering uses separate counters,
  add_torrent_file adopts on HTTP 409 like magnets, expired torrent
  GID re-downloads the attachment instead of crashing, gdown honours
  panel pause (SIGSTOP), Telegram/GDrive completions patch final
  progress metadata, panel card renders are serialised with a lock,
  adopt the tapped card after restart, resend if deleted, and are
  never auto-deleted; dead Telethon callback handler removed,
  Bot API poll task cancelled on shutdown.
- Blocking work (rename, Jellyfin refresh, cancel cleanup, pause
  nudges) moved off the event loop with asyncio.to_thread; one
  shared thread-safe JobStore in the panel; Jellyfin/SMB status
  probes cached 20 s; aria2 speed no longer double-counted in
  /api/state or Overview; Overview live list includes non-aria2
  jobs; chat-picker checkbox double-toggle fixed; panel /api/add
  queues Drive links as gdrive; qBittorrent v2 (64-hex) hashes
  accepted for panel pause/resume.
- Ops: entrypoint reads panel-saved ARIA2_SECRET from /data/.env,
  lan-lock.sh inserts the panel DROP before Docker's RETURN (LAN
  ACCEPTs above it), update.sh version compare is prerelease-aware,
  compose JELLYFIN_URL is env-overridable, unused cifs-utils /
  python-dotenv / tgcrypto dropped, pyproject version synced,
  QBIT_DOWNLOADS_ROOT added to panel env keys, test __main__ blocks
  moved to file end.
- Downloads land in per-job staging
  (library/.pulse-staging/<folder>/job-<id>, same filesystem,
  outside every Jellyfin-scanned folder) and only the renamed,
  MKV-cleaned folder is moved into the library on completion, so a
  Jellyfin refresh can never scan another job's ugly partial into
  Recently Added. Legacy in-flight jobs (partials in dest) are
  migrated/handled on completion and cancel. 140 tests pass; ruff
  findings unchanged from the pre-existing baseline.

## [2.7.2] - 2026-12-28

### Fixed
- External design review (DeepSeek) verified point by point; real
  findings fixed: scrypt parameters now stored with the hash
  (legacy hashes still verify), torrent-leftover purge never follows
  symlinks out of the destination, update checker never follows
  redirects (token stays on api.github.com), caps response at 1 MB,
  and compares SemVer properly including prereleases
  (2.7.0-rc1 < 2.7.0 < 2.10.0), bot/aria2 logs rotate past 10 MB.
- Command-grammar edge cases pinned by tests (/p /anime /movies
  link, link-then-/p, /p alone, unknown /foo).
- Already handled / not applicable, verified in code: root shims are
  one-liners, no privileged container (host Samba, no-new-privileges),
  netguard uses socket peer only (no X-Forwarded-For), cookie secret
  persisted with server-side 14-day expiry, SQLite WAL + 30 s busy
  timeout + BEGIN IMMEDIATE claims, Telegram resume keyed by document
  identity with size validation, aria2 RPC unpublished on localhost,
  gdrive cookie failure falls back to gdown, entrypoint execs the
  panel as PID 1 and shutdown stops the bot gracefully.

## [Unreleased]

## [2.7.1] - 2026-12-28

### Fixed
- Real qBittorrent 5.x API differences the fake-API tests missed
  (live, jobs 32-34): pause/resume endpoints were removed in
  qBittorrent 5.x — Pulse now uses stop/start with 4.x fallback,
  and sends stopped=false on add. Library destination dirs are
  created/chmodded writable for qBittorrent's uid before adding
  (root-owned 755 dirs put every torrent into state=error once
  useDownloadPath=false). Error/missingFiles state now triggers
  one recheck+start recovery per watch instead of a bare retry
  loop, and surfaces save_path on failure. Telegram panel card
  sends plain text via Bot API (legacy Markdown 400'd on release
  names; null reply_markup omitted) and Bot API error
  descriptions are no longer swallowed. Tests now model the
  qBittorrent 5.3.2 API shapes (stop/start, old endpoints 404,
  stoppedDL, recheck recovery).

## [2.7.0] - 2026-12-28

### Added
- Single Telegram panel card: one persistent message edited in
  place listing all active downloads (name, %, speed, ETA, peers,
  retry attempt + error inside the card — no individual
  retry/error messages). Tap a download by name for
  Pause/Resume, Cancel, Back (owner-only). Completed/failed
  summary stays in the card; Complete/Failed cards no longer
  auto-delete. Edit coalescing for Telegram rate limits, capped
  job list, text fallback if companion buttons unavailable.

### Fixed
- qBittorrent completion with TempPathEnabled: completed files sat
  in qBittorrent's incomplete folder while Pulse renamed from the
  save path, found nothing, and still marked the job done (live,
  jobs 29-31). Completion now resolves actual paths from
  content_path/download_path/save_path, maps qBittorrent container
  paths (/pulse-library, /downloads) into Pulse, stages temp-path
  files into the destination, waits out moving/checking states,
  and never marks done when files are missing or rename finds no
  media (torrent kept, job retries). New Pulse torrents are added
  with useDownloadPath=false so they download straight to the
  library save path.
- Complete and Failed Telegram cards are now persistent (no
  auto-delete) so completed vs incomplete is visible in the
  channel. Transient progress/error/retry cleanup unchanged.

## [2.6.1] - 2026-12-28

### Fixed
- Cancelling a download now refreshes the Jellyfin library after
  partial files are deleted. Pre-allocated partials sit in the
  library folder while downloading and Jellyfin may scan them in;
  deleting them without a rescan left ghost entries in Recently
  Added. Covers aria2, qBittorrent, Telegram, Drive and HTTP jobs
  from Telegram and panel cancel paths, coalesced so multiple
  cleanups of the same job trigger one refresh. Shutdown/restart
  (partials kept for resume) does not refresh, and a refresh
  failure never breaks the cancel. Failed jobs keep their
  partials for retry, so no refresh is needed there.

- Hybrid v1+v2 magnet re-attach: qBittorrent's hash is the
  truncated v2 hash while the magnet carries the v1 infohash, so
  restart re-attach missed and re-add returned HTTP 409 (live,
  jobs 29-31). Lookup now matches hash/infohash_v1/infohash_v2 and
  control calls use qBittorrent's resolved hash; a 409 on add is
  treated as already-present.

112 tests pass (6 new: cancel refresh debounced to once, no-env /
refresh-failure safety, shutdown does not refresh, hybrid hash).

## [2.6.0] - 2026-12-28

### Added
- qBittorrent torrent engine: magnet and .torrent jobs can run in
  an existing headless qBittorrent (libtorrent peer discovery)
  instead of aria2. HTTP/Drive/Telegram unchanged.
- Panel Setup card: engine toggle (aria2/qBittorrent), qBittorrent
  URL/username/password (stored in data .env, never echoed),
  save-and-test login.
- Isolation: Pulse torrents live in category `pulse` with a
  `pulse-job-<id>` tag and library save path; the client refuses
  to pause/resume/delete any torrent outside that category, so
  the user's own qBittorrent torrents are never touched.
- Pause/resume/cancel from Telegram and panel map to the
  qBittorrent API; progress cards show real peers/speed/ETA;
  restart re-attaches by stored infohash (no duplicate add);
  completion renames/MKV-cleans/Jellyfin-refreshes and deletes
  the torrent (no seeding).

106 tests pass (8 new: fake qBittorrent API add/pause/resume/
cancel/complete, isolation, restart re-attach, engine fallback,
panel settings auth + password non-leak).

## [2.5.3] - 2026-12-28

### Fixed
- Magnet/torrent jobs no longer crash on the first progress
  update with "Object of type PosixPath is not JSON
  serializable": aria2 file paths are converted to strings at
  collection, and the job store stringifies path-like meta
  values as defense in depth (other types still raise).

98 tests pass (2 new regression tests).

## [2.5.2] - 2026-12-28

### Fixed
- Pausing or resuming a queued upload from the Home card now
  sticks: the bot worker no longer overwrites the panel's
  persisted pause state with its stale snapshot when it picks
  the job up, and a bot progress update can no longer revert
  a panel pause in a cross-process race.
- Poster proxy hardening: scriptable SVG responses from
  Jellyfin are rejected instead of being served same-origin,
  and the Jellyfin API key is no longer forwarded if Jellyfin
  redirects the poster request to another host.
- Overview speed chart no longer resets on every poll at
  fractional display scaling (125%/150%).
- Library search: a slow earlier search can no longer
  overwrite newer results.

96 tests pass (5 new regression tests covering the fixes
above).

## [2.5.1] - 2026-12-20

### Changed
- Overview redesign to match the lite-Jellyseerr home: status
  hero banner with live health pulse, polished stat cards
  (icons, status dots, subtext), gradient live-speed chart
  with now/peak legend and HiDPI rendering, transfers/log in
  a responsive two-column grid with terminal-styled log.
  Same data and actions, nothing removed.

## [2.5.0] - 2026-12-20

### Added
- Lite-Jellyseerr home (own files only): the panel now opens on a
  Home view with a poster wall + recently added from your own
  Jellyfin, library search, and live upload cards (%, speed, ETA,
  pause/resume/cancel). Posters are proxied through the panel
  (login required, cached, Jellyfin API key never reaches the
  browser). No indexers, no Radarr/Sonarr, no TMDB, no new
  container or port — files still come from you. If Jellyfin is
  unconfigured or unreachable the home shows a setup hint and the
  rest of the panel keeps working.
- Panel pause/resume for jobs (`/api/job/<id>/pause|resume`):
  writes the persisted paused flag the bot honours, so pausing
  from the panel or Telegram stays in sync either way.

## [2.4.4] - 2026-12-19

### Changed
- aria2 torrent tuning: `bt-request-peer-speed-limit` 0 -> 100K
  (0 disabled slow-torrent peer expansion), geom piece selector,
  mmap, 256M disk cache, falloc file allocation, overall upload
  capped at 1M so torrent upload cannot saturate the uplink and
  choke downloads, and five more public trackers.

## [2.4.3] - 2026-12-19

### Added
- MKV container/track title cleanup on completion
  (`pulse/mkvmeta.py`, mkvtoolnix in the image): segment title
  and video track name become the clean library name, audio and
  subtitle track names become the clean language name (channel
  layout added only to tell same-language audio tracks apart),
  and all tags are deleted. No more encoder/site names in
  Jellyfin's audio picker. Metadata only, no re-encode; a
  failure here never fails the download.

### Fixed
- Renaming: a movie release name ending in a bare number
  ("Ramayana.2026.Tamil.HQ.WEB-DL.DD+5.1.-.192") was read as an
  anime episode and landed as "... - S01E192.mkv". A release year
  plus movie-release tags (language/audio/source) now makes it a
  movie again ("Ramayana (2026).mkv"); fansub names and explicit
  SxxExxx markers still read as episodes. DD+/DDP/AAC 5.1 audio
  tags are stripped as noise, and three-digit episodes
  (S01E192) now get the Show/Season folder layout too.
- Telegram downloads: a flood wait longer than Telethon's
  auto-sleep threshold (120s) no longer fails the job — the
  segment backs off for the wait and resumes from the bitmap
  (up to 10 waits per segment), so trying more parallel
  streams is safe.

## [2.4.2] - 2026-12-19

### Fixed
- Silent corruption: a kill between ftruncate(total) and the first
  sidecar write left a full-size zero-filled .part with no bitmap,
  which resume honoured as a complete legacy prefix and renamed to
  "Complete". The sidecar is now written before ftruncate, and a
  legacy prefix is only honoured when the .part is shorter than
  the file.
- gdown downloads run in a per-job temp subfolder and move out on
  success; cancel/success no longer deletes or renames other
  concurrent jobs' new files in the same destination.
- Cancelling an aria2 job (bot or panel) captures file paths
  before removing the GID and deletes partials + .aria2 controls;
  removal-first left the watcher unable to learn the paths, so
  partials survived. Panel raw-GID cancel cleans up the same way.
- Pause pressed before the aria2 GID exists, or during magnet
  metadata, is now enforced by the watcher on the current GID
  (including after the metadata follow). GID updates use
  patch_meta instead of a stale full-meta write that clobbered the
  persisted paused flag.
- Cancel during the 15s retry sleep (bot or panel) deletes the
  job's partial files instead of leaving them behind.
- Cancel/pause during worker message recovery is no longer
  "not found" with the job running anyway: the job is registered
  active before the recovery await.
- Sidecar bitmap saves are throttled (every 2s / 64 chunks, forced
  on pause/cancel/error) instead of a full rewrite after every
  512 KiB chunk.
- Renaming: a year in the title no longer wins over the release
  year ("1917.2019" -> "1917 (2019)", "1917" stays "1917");
  language words are only stripped trailing, so "The English
  Patient" keeps its title; subtitle matching escapes glob
  metacharacters ("Show [1080p]..." no longer orphans subtitles);
  filenames are capped at 245 bytes (UTF-8 safe, suffix/extension
  kept) so .part/.part.json always fit the 255-byte limit.

## [2.4.1] - 2026-12-17

### Fixed
- Segmented Telegram download: a failing/cancelled segment no
  longer orphans its siblings — all segment tasks are cancelled and
  awaited before the .part fd is closed or the sidecar saved.
- Sidecar bitmap is only trusted when the .part exists with exactly
  the expected size (and, for new sidecars, the same document
  id/access hash); otherwise it is discarded instead of producing a
  zero-holed file that passed the size check. Legacy sidecars
  without document identity still resume. Sidecar writes are atomic
  (tmp + replace).
- Short Telegram chunks and short pwrites now raise instead of
  being marked done in the bitmap.
- Inline Pause button flips to Resume (and back) immediately via a
  markup-only card edit on pause/resume, including after a restart.
- Panel speed limit: aria2 RPC params are now passed as a list, so
  `aria2.changeGlobalOption` actually applies; the saved limit is
  reapplied at panel startup, and failures surface the real error
  instead of "applies when aria2 is up".
- Panel speed chart no longer polls while logged out, which was
  re-rendering (and wiping) the login form every 2.5s.

## [2.4.0] - 2026-12-17

### Added
- Telegram files download in parallel segments (default 4 streams,
  chunk-aligned, bitmap sidecar resume, legacy .part honoured).
- aria2 HTTP tuning scaled by file size.
- Panel: live speed chart (canvas, /api/history), library browser
  (/api/library, traversal-safe), settings page/API (workers,
  speed limit, cleanup timings, parallel streams) persisted in
  web.json; speed limit applies immediately via aria2 RPC.
- Update remains check + banner + scripts/update.sh (no unsafe
  in-panel shell execution).

## [2.3.3] - 2026-12-17

### Fixed
- Copilot PR #2: queue cancellation and deduplication races —
  atomic job claim/dedupe, cancel requests finalised reliably.

## [2.3.2] - 2026-12-17

### Fixed
- Copilot review fixes (PR #1): cancel requests preserved across
  shutdown/restart, panel downloads routed through the job queue,
  username validation and locked initial admin setup, with tests.

## [2.3.1] - 2026-12-17

### Fixed
- Critical: 2.3.0 passed `delete_later=` into `JobContext`, which had
  no such field, so every job died with `TypeError` before starting.
  Field added (no-op default) with regression tests.
- Remaining transient messages now auto-delete too: aria2
  torrent/HTTP user-cancelled cards, recovery-failed cards, and
  pause/resume/cancel/folder confirmations. Only active cards stay.

## [2.3.0] - 2026-12-17

### Changed
- Channel stays clean: only active download cards remain.
  Complete cards auto-delete after 30s, cancelled/failed/skipped
  after 10s, queued confirmations after 15s, help/menu after 60s,
  status after 30s.

## [2.2.9] - 2026-12-17

### Fixed
- Update checker works against kamalesh36776/pulse (now public with
  releases): default repo wired in compose, optional
  PULSE_GITHUB_TOKEN for private repos, clear 404 message.

## [2.2.8] - 2026-12-17

### Fixed
- Torrent restart-from-zero root cause: completing/cancelling one
  job purged every .aria2 control file in the destination folder,
  breaking resume for other active torrents. Cleanup is now scoped
  to the finishing job's own files only.

## [2.2.7] - 2026-12-17

### Changed
- Transient error/retry/failed/duplicate messages auto-delete after
  10 seconds; only the active download card stays in the channel.

## [2.2.6] - 2026-12-17

### Fixed
- Torrents never seed (seed-time/ratio 0, detach-seed-only) and are
  removed from aria2 on completion with leftovers purged.
- Restart recovery: aria2 session restore disabled (jobs DB owns
  recovery, duplicates caused control-file errors) and
  --allow-overwrite=true so partial torrents resume cleanly.

## [2.2.5] - 2026-12-17

### Fixed
- Torrent renaming: multi-label site prefixes (www.1TamilMV.de -)
  stripped, stray parentheses removed (Spectre (2015), not
  "www 1TamilMV de - Spectre ( (2015)"), progress cards show the
  clean name during download, release junk (txt/jpg/nfo) and the
  empty release folder are pruned on completion.

## [2.2.4] - 2026-12-17

### Fixed
- Restart no longer deletes partial downloads: cancel-cleanup now
  runs only on explicit user cancel, shutdown keeps .part/aria2
  partials and resumes from the saved offset.
- Pause state persists in job meta and is restored after restart.

## [2.2.3] - 2026-12-17

### Fixed
- Bot companion now uses the Telegram Bot API directly
  (sendMessage/editMessageText/getUpdates) instead of a Telethon
  bot client, which could not resolve/post to the channel.

## [2.2.2] - 2026-12-17

### Fixed
- Bot companion startup: bots cannot call GetDialogs, which killed
  the companion. Channel peer is now resolved via the user client
  (InputPeerChannel with access hash).

## [2.2.1] - 2026-12-17

### Fixed
- If the BotFather companion cannot post (not added as channel
  admin yet), cards fall back to the user account instead of
  silently disappearing; companion caches channel entity on start.

## [2.2.0] - 2026-12-17

### Added
- Optional BotFather companion for real inline buttons: set
  TG_BOT_TOKEN in the panel (Telegram section), add the bot as
  channel admin, restart the bot. Progress cards then carry
  ⏸ Pause / ▶️ Resume / ❌ Cancel buttons (owner-only taps);
  menu card gets Pause/Resume/Cancel-all. Without a token,
  text controls keep working exactly as before.

## [2.1.0] - 2026-12-17

### Added
- Telegram menu (`menu`) and ID-free controls: `pause`/`resume`/
  `cancel` act on the latest job, replying to a progress card
  controls that job, `pause all`/`resume all`/`cancel all` for
  everything. Pause/resume works for aria2, Telegram-file and
  gdown downloads. (Inline buttons need a BotFather bot account;
  user accounts cannot send them.)

## [2.0.6] - 2026-12-17

### Changed
- Cancelling any download (magnet, torrent, HTTP, Drive incl. gdown,
  Telegram file) now clears its partial files, .aria2 controls and
  empty torrent folders. Previously partials were kept.

## [2.0.5] - 2026-12-17

### Fixed
- Telethon pinned to 1.46.0: 1.38.1 could not read the existing
  session file (newer schema with tmp_auth_key), bot crashed on start.

## [2.0.4] - 2026-12-17

### Fixed
- Torrent peer port moved 6881 -> 51413 (6881 already used by the
  qBittorrent container on debian-server).

## [2.0.3] - 2026-12-17

### Changed
- Samba: Pulse detects and uses the host's existing Samba server; it
  never creates a second SMB server (managed smbd only with
  PULSE_SMB_MANAGED=true and no existing server). Image drops the
  samba package; container no longer privileged.
- Web UI polish: self-contained fonts (no external requests), view
  transitions, hover/focus states, live-dot pulse, mobile layout with
  sticky nav and 44px touch targets, reduced-motion support.

## [2.0.2] - 2026-12-17

### Changed
- Renaming + Jellyfin organisation now applies to every download type
  (magnet, torrent, HTTP, Google Drive incl. gdown fallback, Telegram
  file), not just torrents.
- Per-type aria2 connection tuning: torrents get DHT/PEX/LPD + 200
  peers; HTTP/Drive get 16 parallel connections, 1M pieces, retries.

## [2.0.1] - 2026-12-17

### Added
- Torrent speed tuning: DHT/DHT6, peer exchange, LPD, fixed peer port
  51413 (TCP+UDP, LAN-IPv4 bound; router-forward for inbound peers),
  200 max peers, extra public trackers, disk cache, async DNS.
- Firewall rules for the torrent port: IPv4 inbound allowed, IPv6
  inbound dropped (panel rules unchanged).
- Smarter torrent renaming: release-group/site prefixes, bracket tags,
  multi-episode (S01E01-E02), anime numbering, language tags; files
  organised into Jellyfin layout (Show/Season 01/, Movie (Year)/)
  with subtitle companions renamed to match.

## [2.0.0] - 2026-12-17

Complete modular rebuild of the original single-file bot + panel.
Drop-in compatible: same `data/` layout, `jobs.db` schema, `web.json`
format, `.env` keys, panel endpoint paths and Telegram commands.

### Added
- `pulse/` package split by concern (config, jobs, rename, commands,
  downloaders, aria2 client, jellyfin, bot, web, auth, smb, netguard,
  updates) — no more 1,200-line monolith.
- Unit tests (rename, command parsing, auth, job DB, netguard, panel).
- `/healthz`, `/api/version`, `/api/update/check` endpoints; version and
  update banner in the panel UI.
- App-level LAN guard: panel rejects non-private source IPs
  (`PULSE_ALLOW_PUBLIC`, opt-in `PULSE_ALLOW_TAILSCALE`).
- `scripts/lan-lock.sh` (idempotent, `--check`) + systemd unit so the
  LAN-only firewall rules survive reboot.
- `scripts/update.sh`: GitHub-release upgrade with backup, health
  check and automatic rollback (`--check`, `--yes`).
- CI + release GitHub workflows, Dependabot config.
- Docker healthcheck; `samba`/`passwd`/`procps` in the image so the
  SMB feature can actually start (missing in the old image).
- aria2 secret can be set from the panel (Setup page).

### Changed
- Session cookies are now timed (14-day server-side expiry); upgrading
  asks for one fresh panel login. Existing `web.json` keeps working.
- aria2 progress polling backs off (2s resolving → 5s transferring);
  progress edits remain throttled.
- Panel "add link" folder is whitelisted to the five library folders.
- Cancelling a finished/missing job from the panel returns 404.
- Graceful bot shutdown: running jobs return to `pending` and resume
  on next start instead of being marked cancelled.
- Jellyfin calls use stdlib HTTP (dropped the `requests` dependency).

### Fixed
- Web UI now HTML-escapes file/job/chat names (stored-XSS via a
  crafted filename was possible before).
- Login throttling (10 failures / 5 min per IP).
- Secret files (`telegram.session`, `.env`, `web.json`, `smb.cred`)
  are forced to mode 600 on startup.

## [1.x] - pre-2026-12-17

Original `bot.py` + `web.py` stack (Telegram downloader, aria2,
smart rename, FastAPI panel, SMB share).
