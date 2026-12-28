"""Jellyfin library refresh + status (stdlib HTTP, no requests needed)."""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger(__name__)


def _headers(api_key: str) -> dict[str, str]:
    return {"Authorization": f'MediaBrowser Token="{api_key.strip()}"'}


class _NoAuthRedirect(urllib.request.HTTPRedirectHandler):
    """Follow redirects, but never forward the API key cross-host.

    urllib otherwise re-sends the Authorization header to whatever
    host a redirect points at, leaking the Jellyfin key if the
    configured URL ever redirects elsewhere (proxy misconfig,
    compromised server). Same-host redirects (http->https upgrade)
    keep the header.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and (
                urllib.parse.urlparse(newurl).netloc
                != urllib.parse.urlparse(req.full_url).netloc):
            new.remove_header("Authorization")
        return new


_OPENER = urllib.request.build_opener(_NoAuthRedirect())


def _open(req: urllib.request.Request, timeout: float):
    return _OPENER.open(req, timeout=timeout)


def _request(url: str, api_key: str = "", method: str = "GET",
             timeout: float = 4) -> tuple[int, dict]:
    req = urllib.request.Request(
        url, method=method, headers=_headers(api_key) if api_key else {}
    )
    try:
        with _open(req, timeout=timeout) as resp:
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


# -- lite-Jellyseerr home (2.5.0): own library only --------------------
# Everything below talks only to the configured Jellyfin base URL with
# the stored API key. Item ids are validated before they reach a URL,
# and no caller-supplied host/path is ever fetched (no SSRF surface).

import re as _re
import urllib.parse as _parse

_ITEM_ID = _re.compile(r"^[0-9a-fA-F]{32}$")
IMAGE_TYPES = ("Primary", "Backdrop", "Thumb")
_MAX_POSTER_BYTES = 4 * 1024 * 1024
# Raster only: image/svg+xml is scriptable, and posters are served
# same-origin with the panel, so an SVG "poster" opened directly
# would run script in the panel origin. Jellyfin artwork transcodes
# to jpeg/png/webp; anything else is refused.
_POSTER_CONTENT_TYPES = frozenset({
    "image/jpeg", "image/png", "image/webp", "image/gif",
    "image/avif", "image/bmp",
})


def valid_item_id(item_id: str) -> bool:
    return bool(_ITEM_ID.fullmatch(item_id or ""))


def _clean_item(raw: dict) -> dict | None:
    """Shape one Jellyfin item for the panel; None for non-media rows.

    BoxSets/collections leak into /Items despite IncludeItemTypes, so
    only Movie/Series survive. Titles pass through as data — the
    frontend escapes them (never innerHTML with raw titles).
    """
    if not isinstance(raw, dict):
        return None
    if raw.get("Type") not in ("Movie", "Series"):
        return None
    item_id = raw.get("Id") or ""
    if not valid_item_id(item_id):
        return None
    tags = raw.get("ImageTags")
    if not isinstance(tags, dict):
        tags = {}
    return {
        "id": item_id,
        "name": str(raw.get("Name") or "Untitled"),
        "type": raw.get("Type"),
        "year": raw.get("ProductionYear"),
        "added": raw.get("DateCreated") or "",
        "has_poster": bool(tags.get("Primary")),
        "has_backdrop": bool(raw.get("BackdropImageTags")),
        "overview": str(raw.get("Overview") or "")[:400],
        "rating": raw.get("CommunityRating"),
    }


def library_items(base_url: str | None, api_key: str | None,
                  query: str = "", limit: int = 48) -> dict:
    """Recently added (or search results) from the user's own Jellyfin.

    Never raises: unconfigured/unreachable returns ok=False with a
    setup hint so the panel home degrades gracefully.
    """
    if not base_url or not api_key:
        return {"ok": False, "configured": False, "items": [],
                "detail": "Jellyfin not configured — add its URL and API "
                          "key under Setup to see your poster wall."}
    limit = max(1, min(120, int(limit or 48)))
    params = {
        "Recursive": "true",
        "IncludeItemTypes": "Movie,Series",
        "SortBy": "DateCreated",
        "SortOrder": "Descending",
        # Over-fetch: BoxSets are filtered out client-side below.
        "Limit": str(limit * 2),
        "Fields": "ProductionYear,DateCreated,Overview,CommunityRating",
        "ImageTypeLimit": "1",
        "EnableImageTypes": "Primary,Backdrop",
        "CollapseBoxSetItems": "false",
    }
    if query:
        params["SearchTerm"] = query[:120]
    url = base_url.rstrip("/") + "/Items?" + _parse.urlencode(params)
    try:
        code, data = _request(url, api_key, timeout=6)
    except Exception as exc:
        return {"ok": False, "configured": True, "items": [],
                "detail": f"Jellyfin unreachable: {str(exc)[:80]}"}
    if code != 200:
        return {"ok": False, "configured": True, "items": [],
                "detail": f"Jellyfin returned HTTP {code} — check the "
                          "URL/API key under Setup."}
    items = [c for c in (_clean_item(i) for i in data.get("Items") or [])
             if c][:limit]
    return {"ok": True, "configured": True, "items": items,
            "detail": f"{len(items)} titles"}


def fetch_poster(base_url: str | None, api_key: str | None,
                 item_id: str, image_type: str = "Primary",
                 max_width: int = 400) -> tuple[bytes, str] | None:
    """Fetch one poster image server-side (key never reaches browser).

    Returns (bytes, content_type) or None. Only image content types
    and bounded sizes are accepted, whatever Jellyfin returns.
    """
    if not base_url or not api_key or not valid_item_id(item_id):
        return None
    if image_type not in IMAGE_TYPES:
        return None
    max_width = max(80, min(800, int(max_width or 400)))
    url = (base_url.rstrip("/")
           + f"/Items/{item_id}/Images/{image_type}"
           + f"?maxWidth={max_width}&quality=80")
    req = urllib.request.Request(url, headers=_headers(api_key))
    try:
        with _open(req, timeout=8) as resp:
            ctype = resp.headers.get_content_type() or ""
            if ctype not in _POSTER_CONTENT_TYPES:
                return None
            body = resp.read(_MAX_POSTER_BYTES + 1)
            if not body or len(body) > _MAX_POSTER_BYTES:
                return None
            return body, ctype
    except Exception as exc:
        log.debug("poster fetch failed for %s: %s", item_id, exc)
        return None
