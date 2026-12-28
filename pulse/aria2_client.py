"""aria2 RPC client wrapper + daemon management.

aria2p is imported lazily so core modules (and their tests) work
without heavy dependencies installed.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)


class Aria2:
    """Reconnecting wrapper around the aria2p API."""

    def __init__(self, host: str, port: int, secret: str = "") -> None:
        self.host = host
        self.port = port
        self.secret = secret
        self._api: Any = None

    def _connect(self) -> Any:
        from aria2p import API as Aria2API
        from aria2p import Client as Aria2Client

        api = Aria2API(Aria2Client(
            host=f"http://{self.host}", port=self.port, secret=self.secret
        ))
        api.get_stats()  # fail fast if the daemon is not reachable
        return api

    @property
    def api(self) -> Any:
        if self._api is None:
            self._api = self._connect()
        return self._api

    def _retry(self, fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except Exception:
            self._api = self._connect()
            return fn()

    def is_running(self) -> bool:
        try:
            self._connect()
            return True
        except Exception:
            return False

    # Per-type connection tuning: torrents want many peers + DHT/PEX;
    # HTTP wants many parallel connections to the one server.
    TORRENT_OPTIONS = {
        "bt-max-peers": "200",
        # 0 disables aria2's slow-torrent peer expansion; 100K makes it
        # hunt for more peers whenever a torrent crawls below 100 KB/s.
        "bt-request-peer-speed-limit": "100K",
        "stream-piece-selector": "geom",
        "enable-dht": "true", "enable-dht6": "true",
        "enable-peer-exchange": "true", "bt-enable-lpd": "true",
        "seed-time": "0", "seed-ratio": "0.0",
        "bt-detach-seed-only": "true", "allow-overwrite": "true",
    }
    HTTP_OPTIONS = {
        "split": "16", "max-connection-per-server": "16",
        "min-split-size": "1M", "piece-length": "1M",
        "max-tries": "0", "retry-wait": "10",
        "connect-timeout": "30", "timeout": "60",
    }

    def add_magnet(self, url: str, dest: str) -> Any:
        return self._retry(lambda: self.api.add_magnet(
            url, options={"dir": dest, **self.TORRENT_OPTIONS}))

    def add_torrent(self, torrent_path: str, dest: str) -> Any:
        return self._retry(lambda: self.api.add_torrent(
            torrent_path, options={"dir": dest, **self.TORRENT_OPTIONS}))

    @staticmethod
    def http_options_for_size(size_bytes: int | None) -> dict[str, str]:
        """Scale connections/split to file size (unknown = large)."""
        opts = dict(Aria2.HTTP_OPTIONS)
        if size_bytes is not None and size_bytes < 10 * 1024**2:
            opts.update(split="4", **{"max-connection-per-server": "4",
                                      "min-split-size": "256K"})
        elif size_bytes is not None and size_bytes < 200 * 1024**2:
            opts.update(split="8", **{"max-connection-per-server": "8",
                                      "min-split-size": "512K"})
        return opts

    def set_speed_limit_kbps(self, kbps: int) -> None:
        # aria2p's Client.call takes the JSON-RPC params list; passing
        # the options dict bare made aria2 reject the call.
        options = {"max-overall-download-limit": f"{max(0, kbps)}K"}
        self._retry(lambda: self.api.client.call(
            "aria2.changeGlobalOption", [options]))

    def add_uris(self, urls: list[str], dest: str, out: str | None = None,
                 extra_options: dict | None = None,
                 size_bytes: int | None = None) -> Any:
        options: dict[str, str] = {"dir": dest,
                                   **self.http_options_for_size(size_bytes)}
        if out:
            options["out"] = out
        if extra_options:
            options.update(extra_options)
        return self._retry(lambda: self.api.add_uris(urls, options=options))

    def get(self, gid: str) -> Any:
        return self._retry(lambda: self.api.get_download(gid))

    def get_all(self) -> list:
        return self._retry(lambda: self.api.get_downloads())

    def remove(self, gid: str, files: bool = False) -> None:
        try:
            download = self.api.get_download(gid)
            self.api.remove([download], force=True, files=files, clean=True)
        except Exception as exc:
            log.debug("aria2 remove %s failed: %s", gid, exc)

    def pause(self, gid: str) -> None:
        download = self.api.get_download(gid)
        self.api.pause([download])

    def resume(self, gid: str) -> None:
        download = self.api.get_download(gid)
        self.api.resume([download])


def ensure_aria2_daemon(settings, secret: str) -> bool:
    """Start aria2c if it is not already answering RPC.

    The entrypoint normally starts it; this is the safety net for
    running the bot standalone. No sudo/apt tricks — if the binary is
    missing we say so plainly.
    """
    client = Aria2(settings.aria2_host, settings.aria2_port, secret)
    if client.is_running():
        log.info("aria2c already running")
        return True
    if not shutil.which("aria2c"):
        log.error("aria2c not found in PATH — install aria2 or rebuild the image")
        return False
    if not secret:
        log.warning("ARIA2_SECRET is empty — aria2 RPC is unauthenticated on localhost")
    elif len(secret) < 16 or secret.startswith("change-me"):
        log.warning("ARIA2_SECRET is short/placeholder — use a long "
                    "random string (RPC is localhost-only, but still)")

    log_dir: Path = settings.log_dir
    log_dir.mkdir(parents=True, exist_ok=True)
    session = log_dir / "aria2.session"
    cmd = [
        "aria2c", "--enable-rpc",
        f"--rpc-listen-port={settings.aria2_port}",
        "--rpc-listen-all=false", "--daemon=true",
        f"--log={log_dir / 'aria2c.log'}", "--log-level=notice",
        "--continue=true", "--auto-file-renaming=false",
        "--allow-overwrite=true",
        "--max-tries=0", "--retry-wait=10",
        "--max-concurrent-downloads=3",
        "--max-connection-per-server=16", "--split=16",
        "--min-split-size=1M", "--file-allocation=falloc",
        # seed-time=0: magnets become "complete" instead of seeding forever,
        # so the watcher can finish the job.
        "--seed-time=0", "--seed-ratio=0.0",
        "--bt-save-metadata=false",
        # Torrent speed: DHT + peer exchange + LPD for peer discovery,
        # fixed listen port (51413, published LAN-IPv4 only in compose;
        # forward it on the router for inbound peers), many peers,
        # extra public trackers for magnets with dead trackers.
        "--enable-dht=true", "--enable-dht6=true",
        "--dht-listen-port=51413", "--listen-port=51413",
        "--enable-peer-exchange=true", "--bt-enable-lpd=true",
        "--bt-max-peers=200", "--bt-request-peer-speed-limit=100K",
        "--stream-piece-selector=geom", "--enable-mmap=true",
        "--bt-tracker-connect-timeout=10", "--bt-tracker-timeout=10",
        "--bt-detach-seed-only=true", "--bt-hash-check-seed=false",
        "--disk-cache=256M", "--async-dns=true",
        "--max-overall-download-limit=0",
        "--max-overall-upload-limit=1M",
        "--bt-tracker=udp://tracker.opentrackr.org:1337/announce,udp://open.stealth.si:80/announce,udp://tracker.torrent.eu.org:451/announce,udp://exodus.desync.com:6969/announce,udp://tracker.moeking.me:6969/announce,udp://tracker.tiny-vps.com:6969/announce,udp://open.demonii.com:1337/announce,udp://tracker.coppersurfer.tk:6969/announce,https://tracker.tamersunion.org:443/announce,udp://tracker.bittor.pw:1337/announce",
        f"--save-session={session}", "--save-session-interval=30",
    ]
    if secret:
        cmd.append(f"--rpc-secret={secret}")
    # No --input-file: jobs DB owns recovery (see entrypoint.sh).
    subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(10):
        time.sleep(0.5)
        if client.is_running():
            log.info("aria2c started")
            return True
    log.error("aria2c did not become reachable on RPC — downloads will retry")
    return False
