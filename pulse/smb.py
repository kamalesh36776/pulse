"""Samba share management for the library (panel-controlled).

Pulse uses the host's existing Samba server and never spawns a
competing smbd (the image ships no samba package and the container
is not privileged); a managed in-container smbd only runs when
PULSE_SMB_MANAGED=true on a custom image that provides it.
Share/user names are sanitised; all subprocess calls use
argument lists.
"""

from __future__ import annotations

import logging
import os
import socket
import re
import subprocess
import time
from pathlib import Path

log = logging.getLogger(__name__)
_SAFE_NAME = re.compile(r"[^A-Za-z0-9_-]")


def sanitise_name(value: str, fallback: str) -> str:
    return _SAFE_NAME.sub("", value or "") or fallback


class SmbManager:
    def __init__(self, data_dir: Path, library_root: Path) -> None:
        self.data_dir = data_dir
        self.library_root = library_root
        self.conf_path = data_dir / "smb.conf"

    def existing_host_smb(self, host: str | None = None) -> bool:
        """True when a Samba server already answers on the LAN host.

        Kamalesh's debian-server already runs Samba for its shares;
        Pulse must use that, never spawn a competing smbd.
        """
        target = host or os.getenv("PANEL_LAN_HOST", "192.168.1.17")
        try:
            with socket.create_connection((target, 445), timeout=1.5):
                return True
        except OSError:
            return False

    def running(self) -> bool:
        if self.existing_host_smb():
            return True
        try:
            for proc in Path("/proc").iterdir():
                if not proc.name.isdigit():
                    continue
                try:
                    if (proc / "comm").read_text().strip() == "smbd":
                        return True
                except OSError:
                    continue
        except OSError as exc:
            log.debug("Could not scan /proc for smbd: %s", exc)
        return False

    def _write_conf(self, share: str) -> None:
        self.conf_path.write_text(f"""[global]
workgroup = WORKGROUP
server string = Pulse Library
security = user
map to guest = never
disable netbios = yes
smb ports = 445
min protocol = SMB2
unix charset = UTF-8
bind interfaces only = yes
interfaces = 0.0.0.0
logging = file
log file = {self.data_dir}/logs/smbd.log
max log size = 500
load printers = no
printing = bsd
printcap name = /dev/null
disable spoolss = yes
pid directory = {self.data_dir}

[{share}]
path = {self.library_root}
browseable = yes
read only = no
writable = yes
guest ok = no
force user = root
create mask = 0664
directory mask = 0775
""")

    def _ensure_user(self, user: str, password: str) -> tuple[bool, str]:
        if not password:
            return False, "Set an SMB password before enabling"
        try:
            if subprocess.run(["id", user], check=False, capture_output=True,
                              timeout=10).returncode != 0:
                subprocess.run(
                    ["useradd", "-M", "-s", "/usr/sbin/nologin", user],
                    check=False, capture_output=True, timeout=10,
                )
            result = subprocess.run(
                ["smbpasswd", "-a", "-s", user],
                check=False, input=f"{password}\n{password}\n", text=True,
                capture_output=True, timeout=15,
            )
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "smbpasswd failed").strip()
                log.warning("smbpasswd failed for user %s: %s", user, detail)
                return False, detail
            subprocess.run(["smbpasswd", "-e", user], check=False, capture_output=True, timeout=10)
        except FileNotFoundError as exc:
            return False, f"Samba tools missing in image ({exc.filename}); rebuild the image"
        except subprocess.TimeoutExpired:
            return False, "Samba user setup timed out"
        return True, user

    def start(self, smb_cfg: dict, host_hint: str = "192.168.1.17") -> tuple[bool, str]:
        if self.existing_host_smb(host_hint):
            return True, (f"Using existing Samba on {host_hint} — "
                          "no new SMB server created.")
        if os.getenv("PULSE_SMB_MANAGED", "false").lower() != "true":
            return False, ("No existing Samba found on the host and "
                           "managed SMB is off (PULSE_SMB_MANAGED).")
        share = sanitise_name((smb_cfg.get("share") or "library").strip(), "library")
        user = sanitise_name((smb_cfg.get("username") or "pulse").strip(), "pulse")
        ok, detail = self._ensure_user(user, smb_cfg.get("password") or "")
        if not ok:
            return False, detail
        self._write_conf(share)
        self.library_root.mkdir(parents=True, exist_ok=True)
        self.stop()
        try:
            result = subprocess.run(
                ["smbd", "-D", "-s", str(self.conf_path)],
                check=False, capture_output=True, text=True, timeout=15,
            )
        except FileNotFoundError:
            return False, "smbd missing in image; rebuild the image"
        time.sleep(0.4)
        if not self.running():
            detail = (result.stderr or result.stdout or "smbd did not start").strip()
            log.warning("smbd failed to start: %s", detail)
            return False, detail
        return True, rf"Sharing \\{host_hint}\{share}  user={user}"

    def stop(self) -> tuple[bool, str]:
        if self.existing_host_smb():
            return True, "Existing host Samba left running (not ours to stop)."
        for args in (["pkill", "-x", "smbd"], ["pkill", "-9", "-x", "smbd"]):
            try:
                subprocess.run(args, check=False, capture_output=True, timeout=10)
            except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
                log.debug("pkill smbd: %s", exc)
            time.sleep(0.2)
        return True, "SMB server stopped"
