#!/bin/bash
set -euo pipefail

DATA="${BOT_BASE_DIR:-/data}"
LIB="${LIBRARY_ROOT:-/library}"
ARIA2_PORT="${ARIA2_PORT:-6800}"
ARIA2_SECRET="${ARIA2_SECRET:-}"
LOG_DIR="${DATA}/logs"

# Prefer ARIA2_SECRET saved by the web panel in /data/.env so a
# panel update takes effect on container restart (compose env is
# only read at container creation).
if [[ -f "$DATA/.env" ]]; then
  ENV_SECRET="$(grep -E '^ARIA2_SECRET=' "$DATA/.env" | tail -1 | cut -d= -f2- | tr -d '\r' || true)"
  [[ -n "$ENV_SECRET" ]] && ARIA2_SECRET="$ENV_SECRET"
fi

mkdir -p "$DATA" "$LOG_DIR" \
  "$LIB/movies" "$LIB/series" "$LIB/anime" "$LIB/4k" "$LIB/songs"
# Rotate aria2 log past 10 MB so it cannot fill the disk.
if [[ -f "$LOG_DIR/aria2c.log" ]] && [[ $(stat -c%s "$LOG_DIR/aria2c.log" 2>/dev/null || echo 0) -gt 10485760 ]]; then
  mv -f "$LOG_DIR/aria2c.log" "$LOG_DIR/aria2c.log.1"
fi

# Secret-bearing files are owner-only, always.
for f in "$DATA/telegram.session" "$DATA/telegram.session-journal" \
         "$DATA/.env" "$DATA/web.json" "$DATA/smb.cred"; do
  [[ -f "$f" ]] && chmod 600 "$f" || true
done

# Warn (never block) on a weak/placeholder RPC secret.
if [[ -z "$ARIA2_SECRET" ]]; then
  echo "WARNING: ARIA2_SECRET is empty - aria2 RPC unauthenticated on localhost" >&2
elif [[ ${#ARIA2_SECRET} -lt 16 || "$ARIA2_SECRET" == change-me* ]]; then
  echo "WARNING: ARIA2_SECRET is short/placeholder - use a long random string" >&2
fi

# aria2 RPC listens on localhost inside the container only; it is never
# published to the host (see compose.yaml — no 6800 port mapping).
# A bare pgrep can match a wedged/shutting-down aria2c that is not
# answering RPC; probe the port and wait briefly before deciding.
aria2_rpc_up() {
  python3 -c "import socket,sys; s=socket.socket(); s.settimeout(1); sys.exit(0 if s.connect_ex(('127.0.0.1', int(sys.argv[1]))) == 0 else 1)" "$ARIA2_PORT" 2>/dev/null
}
ARIA2_RUNNING=0
if pgrep -x aria2c >/dev/null 2>&1; then
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    if aria2_rpc_up; then ARIA2_RUNNING=1; break; fi
    pgrep -x aria2c >/dev/null 2>&1 || break
    sleep 0.5
  done
  if [[ "$ARIA2_RUNNING" -eq 0 ]] && pgrep -x aria2c >/dev/null 2>&1; then
    echo "WARNING: aria2c process exists but RPC port $ARIA2_PORT not answering; not starting a second daemon (port conflict) - bot safety net will retry" >&2
    ARIA2_RUNNING=1
  fi
fi
if [[ "$ARIA2_RUNNING" -eq 0 ]]; then
  ARIA2_ARGS=(
    --enable-rpc
    --rpc-listen-port="${ARIA2_PORT}"
    --rpc-listen-all=false
    --daemon=true
    --log="${LOG_DIR}/aria2c.log"
    --log-level=notice
    --continue=true
    --auto-file-renaming=false
    --allow-overwrite=true
    --max-tries=0
    --retry-wait=10
    --max-concurrent-downloads=3
    --max-connection-per-server=16
    --split=16
    --min-split-size=1M
    --file-allocation=falloc
    --seed-time=0
    --seed-ratio=0.0
    --bt-save-metadata=false
    --enable-dht=true
    --enable-dht6=true
    --dht-listen-port=51413
    --listen-port=51413
    --enable-peer-exchange=true
    --bt-enable-lpd=true
    --bt-max-peers=200
    --bt-request-peer-speed-limit=100K
    --stream-piece-selector=geom
    --enable-mmap=true
    --bt-tracker-connect-timeout=10
    --bt-tracker-timeout=10
    --bt-detach-seed-only=true
    --bt-hash-check-seed=false
    --disk-cache=256M
    --async-dns=true
    --max-overall-download-limit=0
    --max-overall-upload-limit=1M
    --bt-tracker=udp://tracker.opentrackr.org:1337/announce,udp://open.stealth.si:80/announce,udp://tracker.torrent.eu.org:451/announce,udp://exodus.desync.com:6969/announce,udp://tracker.moeking.me:6969/announce,udp://tracker.tiny-vps.com:6969/announce,udp://open.demonii.com:1337/announce,udp://tracker.coppersurfer.tk:6969/announce,https://tracker.tamersunion.org:443/announce,udp://tracker.bittor.pw:1337/announce
    --save-session="${LOG_DIR}/aria2.session"
    --save-session-interval=30
  )
  if [[ -n "$ARIA2_SECRET" ]]; then
    ARIA2_ARGS+=(--rpc-secret="$ARIA2_SECRET")
  fi
  # No --input-file: Pulse's jobs DB owns recovery; restoring the
  # aria2 session too would duplicate downloads after a restart.
  aria2c "${ARIA2_ARGS[@]}"
fi

exec python3 -m pulse.web
