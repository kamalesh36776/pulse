"""Jellyfin library refresh + status (stdlib HTTP, no requests needed)."""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request

log = logging.getLogger(__name__)


def _headers(api_key: str) -> dict[str, str]:
    return {"Authorization": f'MediaBrowser Token="{api_key.strip()}"'}


def _request(url: str, api_key: str = "", method: str = "GET",
             timeout: float = 4) -> tuple[int, dict]:
    req = urllib.request.Request(
        url, method=method, headers=_headers(api_key) if api_key else {}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            try:
                data = json.loads(body) if body else {}
            except json.JSONDecodeError:
                data = {}
            return resp.status, data if isinstance(data, dict) else {}
    except urllib.error.HTTPError as exc:
        return exc.code, {}


def refresh_library(base_url: str | None, api_key: str | None) -> bool:
    """Ask Jellyfin to rescan its libraries. Never raises."""
    if not base_url or not api_key:
        return False
    try:
        status, _ = _request(
            base_url.rstrip("/") + "/Library/Refresh", api_key,
            method="POST", timeout=3,
        )
        log.info("Jellyfin refresh -> HTTP %s", status)
        return status < 400
    except Exception as exc:  # network errors are expected when JF is down
        log.warning("Jellyfin refresh failed: %s", exc)
        return False


def status(base_url: str | None, api_key: str | None) -> dict:
    """Panel-friendly Jellyfin reachability/key check."""
    if not base_url:
        return {"ok": False, "detail": "Missing URL"}
    base = base_url.rstrip("/")
    try:
        code, data = _request(base + "/System/Info/Public")
        name = data.get("ServerName") or "Jellyfin" if code == 200 else ""
        if not api_key:
            if name:
                return {"ok": False, "detail": f"{name} reachable — API key missing"}
            return {"ok": False, "detail": "Missing API key"}
        code, data = _request(base + "/System/Info", api_key)
        if code != 200:  # older Jellyfin accepts the key as a query param
            code, data = _request(base + f"/System/Info?ApiKey={api_key}")
        if code == 200:
            return {"ok": True, "detail": data.get("ServerName") or name or "Jellyfin"}
        if name and code == 401:
            return {"ok": False, "detail": f"{name} reachable — API key rejected"}
        return {"ok": False, "detail": f"HTTP {code}"}
    except Exception as exc:
        return {"ok": False, "detail": str(exc)[:80]}
