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


def _parse_version(tag: str) -> tuple:
    """SemVer-ish key: 2.10.0 > 2.9.0, and 2.7.0-rc1 < 2.7.0."""
    core, _, pre = tag.strip().lstrip("vV").partition("-")
    parts = []
    for piece in core.split("."):
        digits = "".join(c for c in piece if c.isdigit())
        parts.append(int(digits) if digits else 0)
    while len(parts) < 3:
        parts.append(0)
    # Release (no prerelease) sorts after any prerelease of same core.
    pre_key = (1,) if not pre else (0, tuple(
        (0, int(x)) if x.isdigit() else (1, x) for x in pre.split(".")))
    return (*parts, pre_key)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow redirects: the token must only go to api.github.com."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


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
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"pulse/{__version__}",
    }
    # A private repo needs auth: unauthenticated, GitHub answers 404 for
    # both the repo and its releases. The token (fine-grained, read-only
    # Contents on this one repo) lives only in the server's .env and is
    # sent only to api.github.com, the hardcoded host above.
    token = (os.getenv("PULSE_GITHUB_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    try:
        opener = urllib.request.build_opener(_NoRedirect)
        with opener.open(request, timeout=6) as resp:
            data = json.loads(resp.read(1_000_000))  # 1 MB cap
    except urllib.error.HTTPError as exc:
        log.info("Update check failed: HTTP %s", exc.code)
        if exc.code == 404:
            detail = (
                "No release found — the repo is private without a "
                "PULSE_GITHUB_TOKEN, or it has no GitHub Release yet"
            )
        elif exc.code in (401, 403):
            detail = "GitHub rejected the update-check token (expired or no access to this repo)"
        else:
            detail = f"Update check unavailable: HTTP {exc.code}"
        return {**base, "detail": detail}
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
