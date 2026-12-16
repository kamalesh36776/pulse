"""App-level network guard: panel only answers private/LAN clients.

Defence in depth on top of the compose port binding (LAN IPv4 only)
and the host firewall (scripts/lan-lock.sh). Public source IPs are
rejected with 403 unless PULSE_ALLOW_PUBLIC=true. Loopback and the
container healthcheck always pass. Tailscale CGNAT (100.64.0.0/10)
is allowed only when PULSE_ALLOW_TAILSCALE=true.
"""

from __future__ import annotations

import ipaddress
import logging
import os

log = logging.getLogger(__name__)

_PRIVATE_NETS = [
    ipaddress.ip_network(net) for net in (
        "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
        "::1/128", "fc00::/7", "fe80::/10",
    )
]
_TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")


def _env_flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes", "on")


def ip_allowed(raw_ip: str | None) -> bool:
    """True when a client IP may talk to the panel."""
    if _env_flag("PULSE_ALLOW_PUBLIC"):
        return True
    if not raw_ip:
        return False
    try:
        ip = ipaddress.ip_address(raw_ip)
    except ValueError:
        return False
    if any(ip in net for net in _PRIVATE_NETS if ip.version == net.version):
        return True
    if _env_flag("PULSE_ALLOW_TAILSCALE") and ip.version == 4 and ip in _TAILSCALE_NET:
        return True
    return False
