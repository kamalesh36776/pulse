"""Telegram command / message parsing (stdlib only, unit-tested).

Preserves the original grammar:

- ``help`` / ``/help``, ``status``, ``cancel <id>``
- ``/movies`` … ``/songs`` alone: set the default folder
- ``/anime <link>``: one-off folder for that download
- ``/p`` / ``!p`` / ``/priority`` prefix, optionally followed by a folder
- a document (optionally captioned with a folder/priority command)
- magnet / Google Drive / http(s) links
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .config import FOLDER_COMMANDS

PRIORITY_COMMANDS = ("/p", "!p", "/priority")
_URL_RE = re.compile(r"(magnet:\?\S+|https?://\S+)", re.IGNORECASE)

HELP_TEXT = (
    "📥 **Jellyfin Media Downloader**\n\n"
    "Send a Telegram file, magnet link, direct HTTP(S) link, or Google Drive link here.\n\n"
    "**Choose a library folder**\n"
    "Send one command by itself to set the default folder for future downloads:\n"
    "`/movies` · `/series` · `/anime` · `/4k` · `/songs`\n\n"
    "**Choose a folder for one download**\n"
    "Put the folder command before the link; this does not change your default.\n"
    "Example: `/anime https://example.com/episode.mkv`\n\n"
    "**Set priority**\n"
    "Add `/p` or `/priority` before a link. A folder can follow it.\n"
    "Examples: `/p magnet:?xt=...` · `/p /anime https://example.com/episode.mkv`\n\n"
    "**Manage downloads** (no ID needed)\n"
    "`menu` — dashboard + controls\n"
    "`pause` / `resume` / `cancel` — act on the latest active job\n"
    "Reply `pause`/`resume`/`cancel` to any progress card to control that job\n"
    "`pause all` / `resume all` / `cancel all` — everything\n"
    "`status` — active and queued jobs · `help` — this message"
)


@dataclass
class ParsedCommand:
    """Result of parsing one incoming message."""

    kind: str  # help|menu|status|control|set_folder|download|ignore
    action: str | None = None        # pause | resume | cancel (control)
    target: str | None = None        # latest | all | job id as str
    folder: str | None = None        # library folder name, if specified
    priority: bool = False
    url: str | None = None
    job_id: int | None = None


def classify_url(url: str) -> str | None:
    """Classify a link as magnet / gdrive / http, or None if unsupported."""
    lowered = url.lower()
    if lowered.startswith("magnet:"):
        return "magnet"
    if "drive.google.com" in lowered and lowered.startswith(("http://", "https://")):
        return "gdrive"
    if lowered.startswith(("http://", "https://")):
        return "http"
    return None


def extract_url(text: str) -> str | None:
    """Pull the first magnet/http(s) URL out of free text."""
    match = _URL_RE.search(text or "")
    return match.group(1) if match else None


def parse_message(text: str | None, has_document: bool = False) -> ParsedCommand:
    """Parse one message into a command. Pure function — no I/O."""
    text = (text or "").strip()
    low = text.lower()

    if not has_document:
        if low in ("help", "/help"):
            return ParsedCommand("help")
        if low in ("menu", "/menu", "/start", "start"):
            return ParsedCommand("menu")
        if low in ("status", "/status"):
            return ParsedCommand("status")
        parts = low.split()
        if parts and parts[0] in ("cancel", "pause", "resume",
                                  "/cancel", "/pause", "/resume"):
            action = parts[0].lstrip("/")
            if len(parts) == 1:
                return ParsedCommand("control", action=action, target="latest")
            if len(parts) == 2 and parts[1] == "all":
                return ParsedCommand("control", action=action, target="all")
            if len(parts) == 2 and parts[1].lstrip("-").isdigit():
                return ParsedCommand("control", action=action,
                                     target=parts[1], job_id=int(parts[1]))
            # "cancel foo" is a typo, not an instruction: never
            # cancel the latest job on an unrecognised target.
            return ParsedCommand("ignore")
        # Folder command alone sets the default — but a document captioned
        # "/movies" must still be downloaded into movies.
        if low in FOLDER_COMMANDS:
            return ParsedCommand("set_folder", folder=FOLDER_COMMANDS[low])

    priority = False
    rest = text
    parts = rest.split(maxsplit=1)
    if parts and parts[0].lower() in PRIORITY_COMMANDS:
        priority = True
        rest = parts[1] if len(parts) > 1 else ""
        parts = rest.split(maxsplit=1)

    folder = None
    if parts and parts[0].lower() in FOLDER_COMMANDS:
        folder = FOLDER_COMMANDS[parts[0].lower()]
        rest = parts[1] if len(parts) > 1 else ""

    if has_document:
        return ParsedCommand("download", folder=folder, priority=priority)

    url = extract_url(rest)
    if url and classify_url(url):
        return ParsedCommand("download", folder=folder, priority=priority, url=url)
    return ParsedCommand("ignore")
