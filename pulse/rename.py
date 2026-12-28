"""Smart media renaming and torrent-leftover cleanup."""

from __future__ import annotations

import glob
import logging
import re
import secrets
import time
from collections.abc import Iterable
from pathlib import Path

from .mkvmeta import clean_mkv_titles

log = logging.getLogger(__name__)

_RE_NOISE = re.compile(
    r"\b(bluray|blu-ray|bdrip|brrip|webrip|web-dl|webdl|hdtv|dvdrip"
    r"|hdrip|1080p|720p|480p|2160p|4k|uhd|hevc|x264|x265|h264|h265"
    r"|avc|aac(?:\s?5\s1)?|ac3|dts|dd[p+]?\s?5\s1|dd5?\.?1"
    r"|atmos|truehd|10bit|hdr|sdr|remux"
    r"|proper|repack|yts|yify|rarbg|ettv|psa|ntb|evo|sparks"
    r"|hq|hd|fullhd|web|amzn|nf|dsnp|hmax|atvp"
    r"|predvd|dvdscr|cam|ts|tc|sample|uncut|extended|directors|cut)\b",
    re.IGNORECASE,
)
# Language/track words are only release noise at the END of a title
# ("Movie Tamil", "Movie Dual Audio"); mid-title they can be the
# title itself ("The English Patient"), so they are stripped
# trailing-only, and never when that would empty the title.
_RE_TRAILING_NOISE = re.compile(
    r"\s+(?:tamil|telugu|hindi|malayalam|kannada|english|esubs|msubs"
    r"|subs|subbed|dubbed|dual|multi|audio)$",
    re.IGNORECASE,
)
_RE_YEAR = re.compile(r"\b(19|20)\d{2}\b")
_RE_EP = re.compile(
    r"\bS(?P<season>\d{1,2})[\s._-]*(?:EP|E)[\s._-]*(?P<episode>\d{1,3})\b"
    r"|\b(?P<season_x>\d{1,2})x(?P<episode_x>\d{1,3})\b",
    re.IGNORECASE,
)
_RE_EP_ONLY = re.compile(r"\b(?:EP|E(?:PISODE)?)[\s._-]*(\d{1,3})\b", re.IGNORECASE)
_RE_MULTI_EP = re.compile(
    r"\bS(?P<season>\d{1,2})[\s._-]*E(?P<first>\d{1,3})"
    r"(?:[\s._-]*E|-|~)(?P<last>\d{1,3})\b", re.IGNORECASE)
_RE_ANIME_NUM = re.compile(r"\s-\s(\d{1,4})(?:\s|$)")
# Movie-release tags. With a release year also present, a trailing
# " - 192" is release junk (e.g. an audio bitrate), not an anime
# episode: "Ramayana 2026 Tamil DD+5.1 - 192" is a movie, while a
# fansub name like "Frieren - 07" or "Naruto 2002 - 192" (year but
# no release tags) still reads as an episode.
_RE_RELEASE_TAGS = re.compile(
    r"\b(tamil|telugu|hindi|malayalam|kannada|dual\s+audio|multi\s+audio"
    r"|dd[p+]?|aac|ac3|dts|atmos|truehd|web-?dl|webrip|bluray|blu-ray"
    r"|hdrip|bdrip|dvdrip|hdtv)\b",
    re.IGNORECASE,
)
_RE_SITE_PREFIX = re.compile(
    r"^(?:www\.)?(?:[\w-]+\.)+(?:com|net|org|io|in|me|cc|xyz|de|gg|bz|to|vip|site|online)\s*[-–—]\s*",
    re.IGNORECASE)
_RE_SAMPLE = re.compile(r"\bsample\b", re.IGNORECASE)
_SAMPLE_MAX_BYTES = 100 * 1024 * 1024  # 100 MB


def _is_sample_video(path: Path) -> bool:
    """Small file/folder literally named 'sample' (release extra)."""
    if _RE_SAMPLE.search(path.stem) or _RE_SAMPLE.search(path.parent.name):
        try:
            return path.stat().st_size < _SAMPLE_MAX_BYTES
        except OSError:
            return False
    return False


MEDIA_EXT_RE = re.compile(
    r"\.(mkv|mp4|avi|mov|m4v|wmv|flv|ts|webm|mp3|flac|aac|m4a)$", re.IGNORECASE
)
_UNSAFE_CHARS = re.compile(r'[\[\]{}<>:"/\\|?*\x00-\x1f]')
# Filesystem components cap at 255 bytes. Leave room for the
# ".part.json" sidecar suffix (10 bytes) so a download in progress
# can always create its .part and sidecar next to the final name.
MAX_FILENAME_BYTES = 245
_RE_KEEP_SUFFIX = re.compile(
    r"^(?P<title>.*?)(?P<suffix> - S\d{2}E\d{2,3}(?:-E\d{2,3})?"
    r"| \(\d{4}\)| \(\d+\))?(?P<ext>\.[A-Za-z0-9]{1,10})?$"
)


def truncate_filename(name: str, max_bytes: int = MAX_FILENAME_BYTES) -> str:
    """Cap ``name`` at ``max_bytes`` UTF-8 bytes, keeping the
    extension and any year/episode/collision suffix intact."""
    if len(name.encode("utf-8")) <= max_bytes:
        return name
    match = _RE_KEEP_SUFFIX.match(name)
    title = match.group("title") if match else name
    suffix = (match.group("suffix") or "") if match else ""
    ext = (match.group("ext") or "") if match else ""
    budget = max_bytes - len((suffix + ext).encode("utf-8"))
    if budget < 1:  # suffix+ext alone overflow: drop the suffix
        suffix, budget = "", max_bytes - len(ext.encode("utf-8"))
    cut = title.encode("utf-8")[:budget].decode("utf-8", "ignore")
    if not cut.strip(" ._-\t"):
        # Unique per call: two same-second fallbacks must not collide.
        cut = f"download_{int(time.time())}_{secrets.token_hex(3)}"
        cut = cut.encode("utf-8")[:max(1, budget)].decode("utf-8", "ignore")
    else:
        cut = cut.strip(" ._-\t")
    return cut + suffix + ext


def collision_free_path(dst: Path, limit: int = 1000) -> Path:
    """First free ``name (2).ext`` / ``(3)`` ... variant of ``dst``.

    Capped loop, and the counter is guaranteed to survive truncation:
    with a near-245-byte stem, truncate_filename can drop the
    `` (n)`` suffix (budget overflow), which would reproduce an
    existing name forever. In that case the stem is shortened
    explicitly so the counter always fits.
    """
    if not dst.exists():
        return dst
    for index in range(2, limit):
        cand_name = truncate_filename(f"{dst.stem} ({index}){dst.suffix}")
        if cand_name == dst.name or f"({index})" not in cand_name:
            tail = f" ({index}){dst.suffix}"
            keep = MAX_FILENAME_BYTES - len(tail.encode("utf-8"))
            stem = dst.stem.encode("utf-8")[:max(1, keep)].decode(
                "utf-8", "ignore").strip(" ._-\t") or "download"
            cand_name = stem + tail
        cand = dst.with_name(cand_name)
        if not cand.exists():
            return cand
    raise FileExistsError(f"No free collision name for {dst} in {limit} tries")


def smart_rename(raw: str | None) -> str:
    """Turn a release filename into a clean Jellyfin-friendly name.

    Examples:
        ``Movie.Name.2024.1080p.WEB-DL.x265.mkv`` -> ``Movie Name (2024).mkv``
        ``Show.S02E03.720p.mkv`` -> ``Show - S02E03.mkv``
        ``Anime EP 7.mkv`` -> ``Anime - S01E07.mkv``
    Path components are always stripped, so the result is a bare filename
    and can never traverse directories.
    """
    basename = str(raw or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not basename or basename in (".", ".."):
        return f"download_{int(time.time())}_{secrets.token_hex(3)}"

    ext_match = MEDIA_EXT_RE.search(basename)
    ext = ext_match.group(0).lower() if ext_match else Path(basename).suffix.lower()
    # Never let a crafted "extension" smuggle separators or dots-only names.
    if ext and not re.fullmatch(r"\.[A-Za-z0-9]{1,10}", ext):
        ext = ""
    stem = basename[: ext_match.start()] if ext_match else Path(basename).stem
    stem = re.sub(r"^\[[^\]]+\]\s*", "", stem)          # [SubsPlease] prefix
    stem = re.sub(r"\[[^\]]*\]", " ", stem)              # [1080p] [A1B2C3D4] tags
    stem = _RE_SITE_PREFIX.sub("", stem.strip())
    stem = re.sub(r"\s+", " ", re.sub(r"[._]+", " ", stem)).strip()

    multi_match = _RE_MULTI_EP.search(stem)
    ep_match = None if multi_match else _RE_EP.search(stem)
    ep_only = None if (ep_match or multi_match) else _RE_EP_ONLY.search(stem)
    anime_match = None
    if not (ep_match or ep_only or multi_match):
        cand = _RE_ANIME_NUM.search(stem)
        # "Title - 07" is an episode; "Title - 2024" is a year, not ep 2024.
        # A year plus movie-release tags makes it a movie release, so
        # the trailing number is junk, not an episode (see above).
        if cand and int(cand.group(1)) < 1000 and not (
                _RE_YEAR.search(stem[: cand.start()])
                and _RE_RELEASE_TAGS.search(stem)):
            anime_match = cand
    year_match = None
    if not (ep_match or ep_only or multi_match or anime_match):
        # The release year is the LAST year in the name, not the
        # first: titles can start with a year ("1917.2019.1080p",
        # "2001.A.Space.Odyssey.1968"). A lone year with nothing
        # before it is the title itself ("1917.mkv"), not a suffix.
        years = list(_RE_YEAR.finditer(stem))
        if years and stem[: years[-1].start()].strip(" ._-()"):
            year_match = years[-1]

    if multi_match:
        raw_title = stem[: multi_match.start()]
        suffix = (f"S{int(multi_match.group('season')):02d}"
                  f"E{int(multi_match.group('first')):02d}"
                  f"-E{int(multi_match.group('last')):02d}")
    elif anime_match:
        raw_title = stem[: anime_match.start()]
        suffix = f"S01E{int(anime_match.group(1)):02d}"
    elif ep_match:
        raw_title = stem[: ep_match.start()]
        season = ep_match.group("season") or ep_match.group("season_x")
        episode = ep_match.group("episode") or ep_match.group("episode_x")
        suffix = f"S{int(season):02d}E{int(episode):02d}"
    elif ep_only:
        raw_title = stem[: ep_only.start()]
        suffix = f"S01E{int(ep_only.group(1)):02d}"
    else:
        raw_title = stem[: year_match.start()] if year_match else stem
        suffix = f"({year_match.group(0)})" if year_match else ""

    title = _RE_NOISE.sub(" ", raw_title)
    title = _UNSAFE_CHARS.sub(" ", title)
    title = re.sub(r"[()]+", " ", title)
    title = re.sub(r"\s+", " ", title).strip(" ._-\t")
    title = re.sub(r"\s*[-–—]\s*", " - ", title).strip(" -")
    while True:  # trailing language/track noise, never emptying
        stripped = _RE_TRAILING_NOISE.sub("", title).strip(" -")
        if stripped == title or not stripped:
            break
        title = stripped
    if not title:
        title = f"download_{int(time.time())}"

    if suffix.startswith("S"):
        name = f"{title} - {suffix}"
    elif suffix:
        name = f"{title} {suffix}"
    else:
        name = title
    return truncate_filename(name + ext)


def safe_join(dest: str | Path, filename: str) -> Path:
    """Join ``filename`` under ``dest``, refusing anything that escapes it."""
    root = Path(dest).resolve()
    target = (root / Path(str(filename).replace("\\", "/")).name).resolve()
    if target.parent != root:
        raise ValueError(f"Refusing path outside destination: {filename!r}")
    return target


def purge_torrent_leftovers(dest: str | Path) -> None:
    """Delete ``.aria2``/``.torrent`` leftovers in dest and its subfolders.

    Media files are kept; this only removes control files so finished
    torrents vanish from the library.
    """
    root = Path(dest).resolve()
    if not root.exists():
        return
    candidates = list(root.glob("*.aria2")) + list(root.glob("*.torrent"))
    for child in root.iterdir():
        # Never follow a symlinked subfolder out of dest.
        if child.is_dir() and not child.is_symlink():
            candidates += list(child.glob("*.aria2")) + list(child.glob("*.torrent"))
    for path in candidates:
        # A symlinked control file pointing outside dest must not
        # delete its target; only unlink links/files inside dest.
        if not path.resolve().is_relative_to(root) and not path.is_symlink():
            continue
        try:
            path.unlink()
        except OSError as exc:
            log.warning("Could not delete leftover %s: %s", path, exc)


def rename_media_files(paths: Iterable[str | Path], dest: str | Path) -> list[str]:
    """Apply :func:`smart_rename` to completed media files under ``dest``.

    Files outside ``dest`` (path-traversal guard) and non-media files are
    skipped. Name collisions get a ``(2)``, ``(3)``… suffix. Returns the
    new filenames. MKVs also get their container/track titles cleaned
    to match (see :mod:`pulse.mkvmeta`); that never fails the rename.
    """
    root = Path(dest).resolve()
    renamed: list[str] = []
    # Sample extras are only skipped when a real feature is also
    # present — a lone 'Sample.mkv' the user asked for is kept.
    media = [Path(i).resolve() for i in paths
             if Path(i).resolve().is_relative_to(root)
             and Path(i).is_file() and MEDIA_EXT_RE.search(Path(i).name)]
    has_feature = any(not _is_sample_video(p) for p in media)
    single_video = len([p for p in media
                        if not _is_sample_video(p)]) == 1

    def rescue_subs(path: Path, target: Path) -> None:
        """Subs/ subfolder subtitles -> beside the renamed feature.

        Only for a single-video torrent: with several episodes there
        is no unambiguous owner. Symlinks are never followed out.
        """
        if not single_video:
            return
        for sub_dir_name in ("Subs", "Subtitles", "subs", "subtitles"):
            sub_dir = path.parent / sub_dir_name
            if not (sub_dir.is_dir() and not sub_dir.is_symlink()):
                continue
            for idx, sub in enumerate(sorted(sub_dir.rglob("*")), 1):
                if (not sub.is_file() or sub.is_symlink()
                        or sub.suffix.lower()
                        not in (".srt", ".ass", ".vtt", ".sub")):
                    continue
                if not sub.resolve().is_relative_to(sub_dir.resolve()):
                    continue
                lang = re.sub(r"^\d+[_.-]*", "", sub.stem).strip(" ._-")
                lang = re.sub(r"[^A-Za-z0-9_-]+", "-", lang).strip("-")
                suffix = f".{lang}" if lang else f".sub{idx}"
                sub_target = target.with_name(truncate_filename(
                    target.stem + suffix + sub.suffix.lower()))
                if sub_target.exists() and lang:
                    sub_target = target.with_name(truncate_filename(
                        target.stem + f".{lang}.{idx}"
                        + sub.suffix.lower()))
                if not sub_target.exists():
                    sub.rename(sub_target)
            try:
                sub_dir.rmdir()
            except OSError:
                pass

    for item in paths:
        try:
            path = Path(item).resolve()
            if not path.is_relative_to(root) or not path.is_file():
                continue
            if not MEDIA_EXT_RE.search(path.name):
                continue
            if has_feature and _is_sample_video(path):
                path.unlink(missing_ok=True)
                log.info("Skipped & removed sample file: %s", path.name)
                continue
            clean = smart_rename(path.name)
            ep = re.search(
                r"^(.*) - S(\d{2})E\d{2,3}(?:-E\d{2,3})?(\.[^.]+)$", clean)
            movie = re.search(r"^(.* \(\d{4}\))(\.[^.]+)$", clean)
            if ep:  # Show/Season 01/Show - S01E03.mkv (Jellyfin layout)
                folder = root / ep.group(1) / f"Season {int(ep.group(2)):02d}"
            elif movie:  # Movie (2024)/Movie (2024).mkv
                folder = root / movie.group(1)
            else:
                folder = root
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / clean
            if target.resolve() == path:
                # Already clean: still counts as renamed, or the
                # qBittorrent watcher fails a completed download
                # whose name needed no change.
                renamed.append(target.name)
                rescue_subs(path, target)
                clean_mkv_titles(target)
                continue
            if target.exists():
                target = collision_free_path(target)
            path.rename(target)
            for sub_ext in (".srt", ".ass", ".vtt", ".sub"):
                # Escape glob metachars: a stem like "Show [1080p]..."
                # otherwise matches nothing and orphans subtitles.
                for sub in path.parent.glob(
                        f"{glob.escape(path.stem)}*{sub_ext}"):
                    lang = sub.stem[len(path.stem):].strip(" ._-")
                    sub_target = target.with_name(truncate_filename(
                        target.stem + (f".{lang}" if lang else "") + sub_ext))
                    if not sub_target.exists():
                        sub.rename(sub_target)
            rescue_subs(path, target)
            renamed.append(target.name)
            clean_mkv_titles(target)
            # Prune release junk (YTSProxies.txt, cover jpg, nfo) and the
            # now-empty release folder the torrent downloaded into.
            if path.parent != root:
                for junk in path.parent.iterdir():
                    if junk.is_file() and junk.suffix.lower() in (
                            ".txt", ".jpg", ".jpeg", ".png", ".nfo", ".url"):
                        junk.unlink(missing_ok=True)
                parent = path.parent
                while parent != root and parent.is_relative_to(root):
                    try:
                        parent.rmdir()
                    except OSError:
                        break
                    parent = parent.parent
            log.info("Torrent file renamed: %s -> %s", path.name, target.name)
        except OSError as exc:
            log.warning("Could not rename completed torrent file %s: %s", item, exc)
    return renamed
