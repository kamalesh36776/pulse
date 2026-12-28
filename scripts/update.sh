#!/usr/bin/env bash
# update.sh — GitHub-style upgrade for the Pulse stack.
#
#   scripts/update.sh --check   report current vs latest, change nothing
#   scripts/update.sh --yes     upgrade without prompting
#   scripts/update.sh           upgrade, asking first
#
# Flow: read current VERSION -> query GitHub releases (PULSE_GITHUB_REPO)
# -> back up stack code + data config -> fetch new version (git checkout
# if this is a git repo, else release tarball) -> docker compose build
# + up -d -> wait for healthcheck -> roll back automatically on failure.
# data/ and library/ are never touched by the upgrade itself.
set -euo pipefail

cd "$(dirname "$0")/.."
STACK_DIR="$(pwd)"
REPO="${PULSE_GITHUB_REPO:-}"
CHECK_ONLY=0
ASSUME_YES=0
for arg in "$@"; do
  case "$arg" in
    --check) CHECK_ONLY=1 ;;
    --yes|-y) ASSUME_YES=1 ;;
    *) echo "Unknown argument: $arg" >&2; exit 2 ;;
  esac
done

# Pick up PULSE_GITHUB_REPO from .env if not in the environment.
if [[ -z "$REPO" && -f .env ]]; then
  REPO="$(grep -E '^PULSE_GITHUB_REPO=' .env | tail -1 | cut -d= -f2- || true)"
fi
# A private repo also needs a read-only token, or GitHub answers 404.
TOKEN="${PULSE_GITHUB_TOKEN:-}"
if [[ -z "$TOKEN" && -f .env ]]; then
  TOKEN="$(grep -E '^PULSE_GITHUB_TOKEN=' .env | tail -1 | cut -d= -f2- || true)"
fi

gh_curl() { # curl to GitHub, token via config on stdin (not in argv)
  if [[ -n "$TOKEN" ]]; then
    printf 'header = "Authorization: Bearer %s"\n' "$TOKEN" | curl -K - "$@"
  else
    curl "$@"
  fi
}

current_version() {
  if [[ -f VERSION ]]; then tr -d '[:space:]' < VERSION;
  else echo "unknown"; fi
}

latest_release() { # prints "tag<TAB>tarball_url" or fails
  [[ -n "$REPO" ]] || return 1
  gh_curl -fsSL --max-time 15 \
    -H "Accept: application/vnd.github+json" \
    "https://api.github.com/repos/${REPO}/releases/latest" 2>/dev/null \
    | python3 -c '
import json, sys
data = json.load(sys.stdin)
print("{}\t{}".format(data.get("tag_name", ""), data.get("tarball_url", "")))'
}

version_gt() { # true if $1 > $2 (SemVer-ish, prerelease-aware)
  python3 -c '
import sys
def parse(v):
    core, _, pre = v.strip().lstrip("vV").partition("-")
    parts = [int("".join(c for c in p if c.isdigit()) or 0) for p in core.split(".")]
    while len(parts) < 3:
        parts.append(0)
    pre_key = (1,) if not pre else (0, tuple(
        (0, int(x)) if x.isdigit() else (1, x) for x in pre.split(".")))
    return (*parts, pre_key)
sys.exit(0 if parse(sys.argv[1]) > parse(sys.argv[2]) else 1)' "$1" "$2"
}

CURRENT="$(current_version)"
echo "Pulse current version: $CURRENT"

if [[ -z "$REPO" ]]; then
  echo "PULSE_GITHUB_REPO is not set (env or .env) — cannot check for updates."
  echo "Set it to owner/repo once the project is on GitHub."
  [[ "$CHECK_ONLY" == "1" ]] && exit 0 || exit 1
fi

if ! RELEASE="$(latest_release)"; then
  echo "No GitHub release found for $REPO — private repo without PULSE_GITHUB_TOKEN, no Release published yet, or offline. Nothing changed."
  [[ "$CHECK_ONLY" == "1" ]] && exit 0 || exit 1
fi
TAG="${RELEASE%%$'\t'*}"
TARBALL="${RELEASE##*$'\t'}"
LATEST="${TAG#v}"
echo "Latest release:        $LATEST ($TAG)"

if ! version_gt "$LATEST" "$CURRENT"; then
  echo "Already up to date."
  exit 0
fi
echo "Update available: $CURRENT -> $LATEST"
[[ "$CHECK_ONLY" == "1" ]] && exit 0

if [[ "$ASSUME_YES" != "1" ]]; then
  read -r -p "Upgrade now? [y/N] " answer
  [[ "$answer" =~ ^[Yy]$ ]] || { echo "Aborted."; exit 0; }
fi

command -v docker >/dev/null || { echo "docker not found" >&2; exit 1; }

STAMP="$(date +%Y%m%d-%H%M%S)"
BACKUP_DIR="$STACK_DIR/backups/pre-update-$CURRENT-$STAMP"
mkdir -p "$BACKUP_DIR"
echo "Backing up stack + data config to $BACKUP_DIR"
# Code and config only — library media is huge and untouched by upgrades.
tar --exclude='./data/logs' --exclude='./library' --exclude='./backups' \
    -czf "$BACKUP_DIR/stack.tar.gz" . 2>/dev/null || true
for f in data/.env data/web.json data/jobs.db .env compose.yaml; do
  [[ -f "$f" ]] && cp -a "$f" "$BACKUP_DIR/" || true
done
chmod -R go-rwx "$BACKUP_DIR" || true

rollback() {
  echo "Rolling back to $CURRENT ..."
  if [[ -d .git ]]; then
    git checkout --quiet "v$CURRENT" 2>/dev/null || git checkout --quiet "$CURRENT" || true
  else
    tar -xzf "$BACKUP_DIR/stack.tar.gz" -C "$STACK_DIR" || true
  fi
  docker compose build && docker compose up -d
  echo "Rollback complete. Backup kept at $BACKUP_DIR"
}

echo "Fetching $TAG ..."
if [[ -d .git ]]; then
  git fetch --tags --quiet origin
  git checkout --quiet "$TAG"
else
  TMP="$(mktemp -d)"
  trap 'rm -rf "$TMP"' EXIT
  gh_curl -fsSL --max-time 120 -H "Accept: application/vnd.github+json" \
    "$TARBALL" -o "$TMP/release.tar.gz"
  tar -xzf "$TMP/release.tar.gz" -C "$TMP"
  SRC="$(find "$TMP" -mindepth 1 -maxdepth 1 -type d | head -1)"
  # Sync code over the stack, preserving data/, library/, .env, backups/.
  rsync -a --delete \
    --exclude 'data/' --exclude 'library/' --exclude '.env' \
    --exclude 'backups/' --exclude '.git/' \
    "$SRC"/ "$STACK_DIR"/
fi

echo "Building and starting $LATEST ..."
if ! docker compose build || ! docker compose up -d; then
  echo "Build/start failed."
  rollback
  exit 1
fi

echo "Waiting for healthcheck ..."
HEALTHY=0
for _ in $(seq 1 30); do
  STATUS="$(docker inspect --format '{{.State.Health.Status}}' tg-jellyfin-bot 2>/dev/null || echo unknown)"
  if [[ "$STATUS" == "healthy" ]]; then HEALTHY=1; break; fi
  sleep 2
done

if [[ "$HEALTHY" != "1" ]]; then
  echo "Container did not become healthy."
  docker compose logs --tail 50 || true
  rollback
  exit 1
fi

echo "Upgraded: $CURRENT -> $(current_version)"
echo "Backup:   $BACKUP_DIR"
echo "Verify:   curl -s http://192.168.1.17:8787/healthz"
