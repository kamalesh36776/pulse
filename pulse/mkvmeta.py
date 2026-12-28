"""Clean MKV container/track titles (no encoder or site names).

Release MKVs routinely carry the release group's site in every
track title ("www.5MovieRulz.company" on video, audio and
subtitles alike), which is what Jellyfin then shows in its audio
picker. On completion Pulse rewrites, in place and without
re-encoding (mkvpropedit only touches headers):

- segment (container) title and video track name -> the clean
  library name, e.g. ``Ramayana (2026)``
- audio track name -> the clean language name from the track's
  own language tag, e.g. ``Tamil``; when two audio tracks share
  a language the channel layout disambiguates (``Tamil 5.1`` /
  ``Tamil 2.0``)
- subtitle track name -> the clean language name
- all tags (encoder, statistics, ...) are deleted

Anything unexpected (no mkvtoolnix, unreadable file) logs a
warning and leaves the file alone; a metadata failure must never
fail a finished download.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from collections import Counter
from pathlib import Path

log = logging.getLogger(__name__)

# ISO 639-1/2 code -> clean English language name. Indian
# languages first (the common case in this library), then the
# usual world languages.
LANGUAGE_NAMES = {
    "tam": "Tamil", "ta": "Tamil",
    "tel": "Telugu", "te": "Telugu",
    "hin": "Hindi", "hi": "Hindi",
    "mal": "Malayalam", "ml": "Malayalam",
    "kan": "Kannada", "kn": "Kannada",
    "ben": "Bengali", "bn": "Bengali",
    "mar": "Marathi", "mr": "Marathi",
    "pan": "Punjabi", "pa": "Punjabi",
    "guj": "Gujarati", "gu": "Gujarati",
    "ori": "Odia", "or": "Odia",
    "asm": "Assamese", "as": "Assamese",
    "urd": "Urdu", "ur": "Urdu",
    "sin": "Sinhala", "si": "Sinhala",
    "eng": "English", "en": "English",
    "jpn": "Japanese", "ja": "Japanese",
    "kor": "Korean", "ko": "Korean",
    "chi": "Chinese", "zho": "Chinese", "zh": "Chinese",
    "spa": "Spanish", "es": "Spanish",
    "fra": "French", "fre": "French", "fr": "French",
    "deu": "German", "ger": "German", "de": "German",
    "ita": "Italian", "it": "Italian",
    "por": "Portuguese", "pt": "Portuguese",
    "rus": "Russian", "ru": "Russian",
    "ara": "Arabic", "ar": "Arabic",
    "tha": "Thai", "th": "Thai",
    "ind": "Indonesian", "id": "Indonesian",
    "vie": "Vietnamese", "vi": "Vietnamese",
}

_CHANNEL_LABELS = {1: "1.0", 2: "2.0", 3: "2.1", 6: "5.1", 7: "6.1", 8: "7.1"}


def language_name(code: str | None) -> str | None:
    """Clean language name for an ISO code, None when unknown/und."""
    if not code:
        return None
    code = str(code).strip().lower().split("-")[0]
    if code in ("", "und", "zxx", "mis"):
        return None
    return LANGUAGE_NAMES.get(code)


def channel_label(channels: int | None) -> str | None:
    if not channels:
        return None
    return _CHANNEL_LABELS.get(int(channels), f"{int(channels)}ch")


def plan_track_titles(tracks: list[dict], clean_title: str) -> dict[int, str]:
    """Map mkvmerge track id -> clean title to write.

    ``tracks`` is the ``tracks`` list from ``mkvmerge -J``.
    """
    audio_langs = Counter(
        language_name((t.get("properties") or {}).get("language"))
        for t in tracks if t.get("type") == "audio"
    )
    sub_langs = Counter(
        language_name((t.get("properties") or {}).get("language"))
        for t in tracks if t.get("type") == "subtitles"
    )
    plan: dict[int, str] = {}
    # Separate counters: an audio title must not number a
    # same-language subtitle (or vice versa).
    seen_audio: Counter = Counter()
    seen_sub: Counter = Counter()
    for track in tracks:
        props = track.get("properties") or {}
        lang = language_name(props.get("language"))
        kind = track.get("type")
        if kind == "video":
            title = clean_title
        elif kind == "audio":
            title = lang or "Audio"
            if audio_langs[lang] > 1:
                label = channel_label(props.get("audio_channels"))
                if label:
                    title = f"{title} {label}"
            seen_audio[title] += 1
            if seen_audio[title] > 1 and track.get("codec"):
                # Same language and layout twice: codec is the
                # last clean distinguisher left.
                title = f"{title} ({track['codec']})"
        elif kind == "subtitles":
            title = lang or "Subtitles"
            if props.get("forced_track"):
                title = f"{title} (Forced)"
            elif sub_langs[lang] > 1:
                seen_sub[title] += 1
                if seen_sub[title] > 1:
                    title = f"{title} {seen_sub[title]}"
        else:
            # Buttons and anything else: no title at all.
            title = ""
        plan[int(track["id"])] = title
    return plan


def build_mkvpropedit_args(path: str | Path, info: dict,
                           clean_title: str) -> list[str]:
    """mkvpropedit argv that applies the clean titles to ``path``."""
    args = ["mkvpropedit", str(path),
            "--edit", "info", "--set", f"title={clean_title}",
            "--tags", "all:"]
    tracks = info.get("tracks") or []
    plan = plan_track_titles(tracks, clean_title)
    for track in tracks:
        number = (track.get("properties") or {}).get("number")
        selector = f"track:@{number}" if number else f"track:{int(track['id']) + 1}"
        title = plan[int(track["id"])]
        args += ["--edit", selector]
        if title:
            args += ["--set", f"name={title}"]
        else:
            args += ["--delete", "name"]
    return args


def clean_title_for(name: str) -> str:
    """Library stem -> container/video title.

    A collision suffix from renaming ("Movie (2024) (2)") is a
    filesystem detail, not part of the clean name. The year
    itself ("Ramayana (2026)") is part of the name and stays.
    """
    title = name
    if title.endswith(")") and " (" in title:
        head, _, tail = title.rpartition(" (")
        if tail[:-1].isdigit() and (
                head.endswith(")") or " - S" in head):
            title = head
    return title


def clean_mkv_titles(path: str | Path, clean_title: str | None = None) -> bool:
    """Rewrite an MKV's container/track titles in place.

    Returns True when the titles were written. Never raises.
    """
    path = Path(path)
    if path.suffix.lower() != ".mkv" or not path.is_file():
        return False
    if not (shutil.which("mkvmerge") and shutil.which("mkvpropedit")):
        log.warning("mkvtoolnix not installed; leaving MKV titles in %s",
                    path.name)
        return False
    title = clean_title_for(clean_title or path.stem)
    env = {**os.environ, "LC_ALL": "C", "LANG": "C"}
    try:
        identified = subprocess.run(
            ["mkvmerge", "-J", str(path)],
            capture_output=True, text=True, timeout=120, env=env)
        info = json.loads(identified.stdout)
        if not info.get("tracks"):
            log.warning("No tracks identified in %s; titles left alone",
                        path.name)
            return False
        edited = subprocess.run(
            build_mkvpropedit_args(path, info, title),
            capture_output=True, text=True, timeout=300, env=env)
        if edited.returncode != 0:
            log.warning("mkvpropedit failed for %s: %s", path.name,
                        (edited.stderr or edited.stdout).strip()[:300])
            return False
    except Exception as exc:  # metadata must never fail a download
        log.warning("MKV title cleanup failed for %s: %s", path.name, exc)
        return False
    log.info("Cleaned MKV titles in %s -> %r", path.name, title)
    return True
