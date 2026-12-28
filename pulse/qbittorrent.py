"""qBittorrent Web API client (stdlib only).

Pulse uses the user's existing headless qBittorrent as its torrent
engine (libtorrent peer discovery beats aria2's). Isolation rule:
Pulse only ever lists/controls/deletes torrents in category
``pulse`` — every control method verifies the category first and
refuses to touch anything else, so the user's own torrents (e.g.
the gdrive flow) can never be paused, resumed or deleted by Pulse.
"""

from __future__ import annotations

import hashlib
import http.cookiejar
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

CATEGORY = "pulse"


class QBittorrentError(RuntimeError):
    pass


def magnet_infohash(url: str) -> str | None:
    """Infohash (lowercase hex) from a magnet URI, or None."""
    match = re.search(r"xt=urn:btih:([A-Za-z0-9]+)", url or "")
    if not match:
        return None
    value = match.group(1)
    if re.fullmatch(r"[0-9a-fA-F]{40}", value):
        return value.lower()
    if re.fullmatch(r"[A-Za-z2-7]{32}", value):  # base32 form
        import base64
        try:
            return base64.b32decode(value.upper()).hex()
        except Exception:
            return None
    return None


def torrent_infohash(data: bytes) -> str | None:
    """SHA1 of the bencoded ``info`` dict of a .torrent file."""
    # Minimal bencode walk: find top-level "info" value span.
    def parse(buf: bytes, i: int) -> tuple[Any, int]:
        token = buf[i:i + 1]
        if token == b"i":
            end = buf.index(b"e", i)
            return int(buf[i + 1:end]), end + 1
        if token == b"l":
            items, i = [], i + 1
            while buf[i:i + 1] != b"e":
                item, i = parse(buf, i)
                items.append(item)
            return items, i + 1
        if token == b"d":
            out, i = {}, i + 1
            while buf[i:i + 1] != b"e":
                key, i = parse(buf, i)
                start = i
                value, i = parse(buf, i)
                out[key] = (value, start, i)
            return out, i + 1
        colon = buf.index(b":", i)
        length = int(buf[i:colon])
        start = colon + 1
        return buf[start:start + length], start + length

    try:
        top, _ = parse(data, 0)
        _value, start, end = top[b"info"]
        return hashlib.sha1(data[start:end]).hexdigest()
    except Exception:
        return None


class QBittorrent:
    """Thin client over /api/v2. One login session, cookie jar."""

    def __init__(self, base_url: str, username: str = "",
                 password: str = "", timeout: float = 15.0) -> None:
        self.base = (base_url or "").rstrip("/")
        self.username = username or ""
        self._password = password or ""
        self.timeout = timeout
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self._logged_in = False

    # -- transport ------------------------------------------------------
    def _request(self, path: str, data: dict | None = None,
                 files: dict[str, tuple[str, bytes]] | None = None) -> bytes:
        url = f"{self.base}/api/v2{path}"
        headers = {"Referer": self.base + "/"}
        body = None
        if files:
            boundary = uuid.uuid4().hex
            chunks = []
            for key, value in (data or {}).items():
                chunks.append(
                    f"--{boundary}\r\nContent-Disposition: form-data; "
                    f'name="{key}"\r\n\r\n{value}\r\n'.encode())
            for key, (filename, content) in files.items():
                chunks.append(
                    f"--{boundary}\r\nContent-Disposition: form-data; "
                    f'name="{key}"; filename="{filename}"\r\n'
                    "Content-Type: application/x-bittorrent\r\n\r\n".encode()
                    + content + b"\r\n")
            chunks.append(f"--{boundary}--\r\n".encode())
            body = b"".join(chunks)
            headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        elif data is not None:
            body = urllib.parse.urlencode(data).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        req = urllib.request.Request(url, data=body, headers=headers)
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace").strip()[:200]
            raise QBittorrentError(
                f"qBittorrent HTTP {exc.code} on {path}: {detail}") from exc
        except OSError as exc:
            raise QBittorrentError(
                f"qBittorrent unreachable at {self.base}: {exc}") from exc

    def login(self) -> None:
        if self._logged_in:
            return
        if self.username or self._password:
            out = self._request("/auth/login", {
                "username": self.username, "password": self._password})
            if out.strip() not in (b"Ok.", b""):
                raise QBittorrentError("qBittorrent login rejected")
        self._logged_in = True

    def _call(self, path: str, data: dict | None = None,
              files: dict | None = None) -> bytes:
        self.login()
        try:
            return self._request(path, data, files)
        except QBittorrentError as exc:
            if "HTTP 403" in str(exc):  # session expired: re-login once
                self._logged_in = False
                self.login()
                return self._request(path, data, files)
            raise

    # -- queries ----------------------------------------------------------
    def version(self) -> str:
        return self._call("/app/version").decode(errors="replace").strip()

    def categories(self) -> dict:
        try:
            return json.loads(self._call("/torrents/categories") or b"{}")
        except (ValueError, QBittorrentError):
            return {}

    def ensure_category(self, save_path: str = "") -> None:
        if CATEGORY in self.categories():
            return
        self._call("/torrents/createCategory",
                   {"category": CATEGORY, "savePath": save_path})

    def list_pulse(self) -> list[dict]:
        """Only Pulse's own torrents — never the user's."""
        out = self._call(f"/torrents/info?category={CATEGORY}")
        try:
            return json.loads(out or b"[]")
        except ValueError:
            return []

    def get(self, infohash: str) -> dict | None:
        """The Pulse torrent with this hash, or None (also None when a
        torrent with that hash exists but is NOT Pulse's)."""
        if not infohash:
            return None
        want = infohash.lower()
        for torrent in self.list_pulse():
            # Hybrid v1+v2 torrents: qBittorrent's "hash" is the
            # truncated v2 hash, while the magnet carries the v1
            # infohash. Match any of the three forms or restart
            # re-attach misses and re-add 409s (live, jobs 29-31).
            forms = [str(torrent.get(k, "")).lower()
                     for k in ("hash", "infohash_v1", "infohash_v2")]
            if want in forms or any(
                    f and (f.startswith(want) or want.startswith(f))
                    for f in forms):
                return torrent
        return None

    def _resolved(self, infohash: str) -> str:
        """qBittorrent's own hash for API calls (may differ from the
        magnet's v1 infohash on hybrid torrents)."""
        torrent = self._guarded(infohash)
        return str(torrent.get("hash") or infohash)

    def files(self, infohash: str) -> list[dict]:
        torrent = self.get(infohash)
        if torrent is None:
            return []
        resolved = str(torrent.get("hash") or infohash)
        out = self._call(f"/torrents/files?hash={resolved}")
        try:
            return json.loads(out or b"[]")
        except ValueError:
            return []

    # -- mutations (category-guarded) -------------------------------------
    def _guarded(self, infohash: str) -> dict:
        torrent = self.get(infohash)
        if torrent is None:
            raise QBittorrentError(
                f"refusing to touch non-Pulse torrent {infohash[:8]}…")
        return torrent

    def add_magnet(self, url: str, save_path: str, job_id: int) -> str:
        self.ensure_category()
        try:
            self._add_magnet(url, save_path, job_id)
        except QBittorrentError as exc:
            if "HTTP 409" not in str(exc):
                raise
            # Already in qBittorrent (restart re-attach race).
        return magnet_infohash(url) or ""

    def _add_magnet(self, url: str, save_path: str, job_id: int) -> None:
        self._call("/torrents/add", {
            "urls": url, "category": CATEGORY, "savepath": save_path,
            "tags": f"pulse-job-{job_id}", "paused": "false", "stopped": "false",
            "autoTMM": "false", "useDownloadPath": "false",
        })

    def add_torrent_file(self, path: str | Path, save_path: str,
                         job_id: int) -> str:
        data = Path(path).read_bytes()
        self.ensure_category()
        try:
            self._call("/torrents/add", {
                "category": CATEGORY, "savepath": save_path,
                "tags": f"pulse-job-{job_id}", "paused": "false",
                "stopped": "false", "autoTMM": "false",
                "useDownloadPath": "false",
            }, files={"torrents": (Path(path).name, data)})
        except QBittorrentError as exc:
            # 409 = already present (restart race): adopt it, same
            # as add_magnet; the watcher's category check still
            # refuses a non-pulse torrent with this hash.
            if "HTTP 409" not in str(exc):
                raise
        return torrent_infohash(data) or ""

    def _control(self, new: str, old: str, infohash: str) -> None:
        """qBittorrent 5.x renamed pause/resume -> stop/start and
        REMOVED the old endpoints (404 live on 5.3.2, jobs 32-34).
        Try the 5.x name first, fall back for 4.x servers."""
        hashes = self._resolved(infohash)
        try:
            self._call(new, {"hashes": hashes})
        except QBittorrentError as exc:
            if "HTTP 404" not in str(exc):
                raise
            self._call(old, {"hashes": hashes})

    def pause(self, infohash: str) -> None:
        self._control("/torrents/stop", "/torrents/pause", infohash)

    def resume(self, infohash: str) -> None:
        self._control("/torrents/start", "/torrents/resume", infohash)

    def recheck(self, infohash: str) -> None:
        self._call("/torrents/recheck",
                   {"hashes": self._resolved(infohash)})

    def delete(self, infohash: str, delete_files: bool = False) -> None:
        self._call("/torrents/delete", {
            "hashes": self._resolved(infohash),
            "deleteFiles": "true" if delete_files else "false",
        })


def client_from_env(env: dict[str, str]) -> QBittorrent | None:
    """Configured client, or None when no URL is set."""
    url = (env.get("QBIT_URL") or "").strip()
    if not url:
        return None
    return QBittorrent(url, env.get("QBIT_USERNAME", ""),
                       env.get("QBIT_PASSWORD", ""))


def engine_from_env(env: dict[str, str]) -> str:
    """'qbittorrent' only when chosen AND configured; else 'aria2'."""
    if (env.get("TORRENT_ENGINE") or "").strip().lower() == "qbittorrent" \
            and (env.get("QBIT_URL") or "").strip():
        return "qbittorrent"
    return "aria2"
