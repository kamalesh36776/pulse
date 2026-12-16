"""GitHub release update checks (stdlib HTTP, cached, offline-safe).

The panel only *reports* updates; upgrading is done on the server with
``scripts/update.sh``. Executing upgrades from a web panel would be a
remote-code-execution feature, so it is deliberately not implemented.
"""

from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.request

from . import __version__

log = logging.getLogger(__name__)

_CACHE: dict = {"at": 0.0, "repo": None, "result": None}
CACHE_TTL = 3600  # 1 hour


def _parse_version(tag: str) -> tuple[int, ...]:
    parts = []
    for piece in tag.lstrip("vV").split("."):
        digits = "".join(c for c in piece if c.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts) or (0,)


def check_for_update(repo: str | None = None, force: bool = False) -> dict:
    """Compare __version__ with the latest GitHub release of ``repo``.

    ``repo`` is ``owner/name`` (env PULSE_GITHUB_REPO). Always returns a
    dict; network/config problems are reported, never raised.
    """
    repo = (repo or os.getenv("PULSE_GITHUB_REPO") or "").strip()
    base = {
        "current": __version__, "latest": None,
        "update_available": False, "release_url": None, "repo": repo or None,
    }
    if not repo or "/" not in repo:
        return {**base, "detail": "PULSE_GITHUB_REPO not configured"}
    now = time.time()
    if (not force and _CACHE["result"] is not None
            and _CACHE["repo"] == repo and now - _CACHE["at"] < CACHE_TTL):
        return _CACHE["result"]
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    request = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": f"pulse/{__version__}",
    })
    try:
        with urllib.request.urlopen(request, timeout=6) as resp:
            data = json.loads(resp.read())
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        log.info("Update check failed (offline?): %s", exc)
        return {**base, "detail": f"Update check unavailable: {exc}"}
    latest = str(data.get("tag_name") or "").lstrip("vV")
    result = {
        **base,
        "latest": latest or None,
        "update_available": bool(latest)
        and _parse_version(latest) > _parse_version(__version__),
        "release_url": data.get("html_url"),
        "detail": "Update available — run scripts/update.sh on the server"
        if latest and _parse_version(latest) > _parse_version(__version__)
        else "Up to date",
    }
    _CACHE.update(at=now, repo=repo, result=result)
    return result
