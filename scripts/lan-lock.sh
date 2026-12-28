#!/usr/bin/env bash
# lan-lock.sh — keep the Pulse panel reachable from the LAN only.
#
# Model:
#   * Panel port (8787) published on the LAN IPv4 only (compose.yaml).
#   * This script adds host-firewall rules as a second layer:
#       - IPv4: allow 8787 from RFC1918 (+ optional Tailscale CGNAT),
#         DROP from everything else (DOCKER-USER chain).
#       - IPv6: DROP 8787 in DOCKER-USER and INPUT — no IPv6 inbound
#         to the panel at all, public or otherwise.
#   * Outbound traffic (Telegram, trackers, Jellyfin) is untouched.
#
# Idempotent: safe to re-run; existing identical rules are not duplicated.
# Usage:
#   sudo scripts/lan-lock.sh [--check] [--allow-tailscale] [--port 8787]
#   ALLOW_TAILSCALE=1 sudo scripts/lan-lock.sh
set -euo pipefail

PORT="${PULSE_PANEL_PORT:-8787}"
TORRENT_PORT="${PULSE_TORRENT_PORT:-51413}"
ALLOW_TAILSCALE="${ALLOW_TAILSCALE:-0}"
CHECK_ONLY=0

for arg in "$@"; do
  case "$arg" in
    --check) CHECK_ONLY=1 ;;
    --allow-tailscale) ALLOW_TAILSCALE=1 ;;
    --port) echo "--port needs a value (use PULSE_PANEL_PORT)" >&2; exit 2 ;;
    *) echo "Unknown argument: $arg" >&2; exit 2 ;;
  esac
done

LAN_NETS=(192.168.0.0/16 10.0.0.0/8 172.16.0.0/12)
[[ "$ALLOW_TAILSCALE" == "1" ]] && LAN_NETS+=(100.64.0.0/10)

have() { command -v "$1" >/dev/null 2>&1; }

rule_exists() { # table-tool chain args...
  local tool="$1"; shift
  "$tool" -C "$@" >/dev/null 2>&1
}

ensure_rule() { # tool chain position args...  (position: I=insert-top A=append)
  local tool="$1" chain="$2" pos="$3"; shift 3
  if rule_exists "$tool" "$chain" "$@"; then
    echo "  ok (exists): $tool $chain $*"
  elif [[ "$CHECK_ONLY" == "1" ]]; then
    echo "  MISSING: $tool $chain $*"
    CHECK_FAILED=1
  else
    if [[ "$pos" == "I" ]]; then
      "$tool" -I "$chain" 1 "$@"
    else
      "$tool" -A "$chain" "$@"
    fi
    echo "  added: $tool $chain $*"
  fi
}

CHECK_FAILED=0

if [[ "$CHECK_ONLY" == "0" && $EUID -ne 0 ]]; then
  echo "Run with sudo (firewall rules need root), or use --check." >&2
  exit 1
fi

echo "Pulse LAN lock — port $PORT (tailscale allowed: $ALLOW_TAILSCALE)"

if have iptables; then
  # DOCKER-USER exists when Docker is running; create if absent.
  iptables -N DOCKER-USER 2>/dev/null || true
  echo "IPv4 DOCKER-USER:"
  # Insert DROP at the top first (before Docker's RETURN, which an
  # appended DROP would sit behind and never reach), then insert
  # the LAN ACCEPT rules above it so LAN still gets in.
  ensure_rule iptables DOCKER-USER I -p tcp --dport "$PORT" -j DROP
  for net in "${LAN_NETS[@]}"; do
    ensure_rule iptables DOCKER-USER I -p tcp --dport "$PORT" -s "$net" -j ACCEPT
  done
  # Torrent peer port: inbound IPv4 allowed (router forwards 51413 to
  # this host for faster peer connections). This is the ONLY port
  # opened beyond the LAN, and only to the torrent client.
  echo "IPv4 torrent port $TORRENT_PORT (tcp+udp):"
  ensure_rule iptables DOCKER-USER I -p tcp --dport "$TORRENT_PORT" -j ACCEPT
  ensure_rule iptables DOCKER-USER I -p udp --dport "$TORRENT_PORT" -j ACCEPT
else
  echo "WARNING: iptables not found; skipping IPv4 rules" >&2
  CHECK_FAILED=1
fi

if have ip6tables; then
  ip6tables -N DOCKER-USER 2>/dev/null || true
  echo "IPv6 (panel must never be reachable over IPv6):"
  ensure_rule ip6tables DOCKER-USER I -p tcp --dport "$PORT" -j DROP
  ensure_rule ip6tables INPUT I -p tcp --dport "$PORT" -j DROP
  # IPv6 inbound to the torrent port is dropped too — peers reach us
  # over IPv4 (forwarded) or we dial out; nothing inbound over IPv6.
  ensure_rule ip6tables DOCKER-USER I -p tcp --dport "$TORRENT_PORT" -j DROP
  ensure_rule ip6tables DOCKER-USER I -p udp --dport "$TORRENT_PORT" -j DROP
else
  echo "WARNING: ip6tables not found; skipping IPv6 rules" >&2
  CHECK_FAILED=1
fi

# Optional second layer: UFW, only if it is already active.
if have ufw && ufw status 2>/dev/null | grep -q "Status: active"; then
  echo "UFW is active — adding LAN allow rules:"
  if [[ "$CHECK_ONLY" == "1" ]]; then
    ufw status | grep -E "(^| )$PORT" || { echo "  MISSING ufw rule for $PORT"; CHECK_FAILED=1; }
  else
    for net in "${LAN_NETS[@]}"; do
      ufw allow from "$net" to any port "$PORT" proto tcp >/dev/null
    done
    ufw deny "$PORT"/tcp >/dev/null || true
    echo "  ufw rules applied"
  fi
fi

if [[ "$CHECK_ONLY" == "1" ]]; then
  echo "Listeners on port $PORT:"
  if have ss; then
    ss -tlnp 2>/dev/null | grep -E ":$PORT( |$)" || echo "  (nothing listening)"
    if ss -tln 2>/dev/null | grep -qE "(\[::\]|0\.0\.0\.0):$PORT( |$)"; then
      echo "  WARNING: panel appears bound to all interfaces — check compose host_ip!"
      CHECK_FAILED=1
    fi
  fi
  if [[ "$CHECK_FAILED" == "1" ]]; then
    echo "CHECK FAILED — run: sudo scripts/lan-lock.sh"
    exit 1
  fi
  echo "CHECK OK — panel is LAN-only."
  exit 0
fi

# Persist rules across reboot when the tooling is present.
if have netfilter-persistent; then
  netfilter-persistent save >/dev/null && echo "Rules persisted (netfilter-persistent)."
elif have iptables-save; then
  mkdir -p /etc/iptables
  iptables-save > /etc/iptables/rules.v4 2>/dev/null || true
  ip6tables-save > /etc/iptables/rules.v6 2>/dev/null || true
  echo "Rules saved to /etc/iptables/ (install iptables-persistent or use"
  echo "scripts/pulse-firewall.service to re-apply them at boot)."
fi

echo "Done. Verify with: scripts/lan-lock.sh --check"
