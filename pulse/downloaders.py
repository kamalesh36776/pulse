"""Download implementations: Telegram file, magnet, torrent, HTTP, Drive.

Each downloader receives a :class:`JobContext` and either returns
(job done), raises ``asyncio.CancelledError`` (user cancelled), or raises
``RuntimeError`` (the worker retries up to MAX_RETRIES).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import jellyfin as jellyfin_mod
from .format import bar, card, eta_str, human_size, md_escape
from .qbittorrent import client_from_env, engine_from_env, magnet_infohash
from .rename import (
    collision_free_path,
    rename_media_files,
    safe_join,
    smart_rename,
    truncate_filename,
)

log = logging.getLogger(__name__)

TG_CHUNK_SIZE = 512 * 1024  # Telegram API per-part limit; resume aligns to it


def chunk_count(total: int, chunk: int = TG_CHUNK_SIZE) -> int:
    return (total + chunk - 1) // chunk if total > 0 else 0


def segment_plan(total: int, workers: int,
                 chunk: int = TG_CHUNK_SIZE) -> list[tuple[int, int]]:
    """Split file into (start_chunk, end_chunk_exclusive) per worker."""
    n = chunk_count(total, chunk)
    if n == 0:
        return []
    workers = max(1, min(workers, n))
    base, extra = divmod(n, workers)
    plan, start = [], 0
    for i in range(workers):
        size = base + (1 if i < extra else 0)
        plan.append((start, start + size))
        start += size
    return plan


def chunk_bytes(index: int, total: int, chunk: int = TG_CHUNK_SIZE) -> int:
    return max(0, min(chunk, total - index * chunk))


def _doc_identity(document: Any) -> dict[str, str]:
    """Stable identity of a Telegram document, for sidecar validation.

    Stored in new sidecars; old sidecars without it are still honoured
    (resume compat) as long as the .part checks below pass.
    """
    identity = {}
    for key, attr in (("doc_id", "id"), ("doc_access_hash", "access_hash")):
        value = getattr(document, attr, None)
        if value is not None:
            identity[key] = str(value)
    return identity


def load_sidecar_bitmap(part: Path, sidecar: Path, total: int,
                        n_chunks: int,
                        identity: dict[str, str] | None = None,
                        ) -> list[bool] | None:
    """Return the saved chunk bitmap, or None if it cannot be trusted.

    The bitmap is only honoured when the .part file actually exists
    with exactly ``total`` bytes (it is ftruncated to that size before
    segments run): a missing/short .part with a trusted bitmap would
    skip chunks and produce a zero-holed file that passes the final
    size check. A stored document identity, when present, must match.
    """
    try:
        saved = json.loads(sidecar.read_text())
    except Exception:
        return None
    if saved.get("total") != total or len(saved.get("done", [])) != n_chunks:
        return None
    for key, value in (identity or {}).items():
        if key in saved and str(saved[key]) != str(value):
            return None
    try:
        if part.stat().st_size != total:
            return None
    except OSError:
        return None
    return [bool(x) for x in saved["done"]]


def write_sidecar_atomic(sidecar: Path, total: int, done: list[bool],
                         identity: dict[str, str] | None = None) -> None:
    """Write the bitmap sidecar via tmp+replace (no torn JSON on crash)."""
    payload = {"total": total, "done": done, **(identity or {})}
    tmp = sidecar.with_name(sidecar.name + ".tmp")
    try:
        tmp.write_text(json.dumps(payload))
        os.replace(tmp, sidecar)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


async def _run_segments(segment: Callable[[int, int], Awaitable[None]],
                        plan: list[tuple[int, int]]) -> None:
    """Run segment coroutines; on any error/cancel, cancel and await
    every sibling before propagating, so no orphan segment keeps
    writing to the fd (or racing the sidecar) after the caller has
    closed/saved them."""
    tasks = [asyncio.create_task(segment(first, last)) for first, last in plan]
    try:
        await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


def flood_wait_seconds(exc: BaseException) -> float | None:
    """Seconds to wait if ``exc`` is a Telethon FloodWaitError.

    Telethon auto-sleeps flood waits up to the client's
    ``flood_sleep_threshold`` (120s in Pulse); longer waits raise.
    Detected by class name + ``seconds`` attribute so this module
    does not need Telethon importable to classify the error.
    """
    if type(exc).__name__ != "FloodWaitError":
        return None
    seconds = getattr(exc, "seconds", None)
    if isinstance(seconds, (int, float)) and seconds >= 0:
        return float(seconds)
    return None


@dataclass
class JobContext:
    """Everything a downloader needs, injected by the bot service."""

    job_id: int
    event: Any                      # Telethon message event (or None on recovery)
    dest: str
    meta: dict[str, Any]
    settings: Any
    store: Any                      # jobs.JobStore
    aria: Any                       # aria2_client.Aria2
    tg: Any                         # Telethon client
    active: dict[int, dict]         # shared active-job registry
    reply: Callable[..., Awaitable[Any]]
    edit: Callable[..., Awaitable[None]]
    # Schedules auto-deletion of a finished/transient card. BotService
    # injects its _delete_later; the no-op default keeps direct
    # construction (tests, scripts) working.
    delete_later: Callable[[Any, float], None] = field(
        default=lambda msg, delay=10.0: None)
    env: dict[str, str] = field(default_factory=dict)
    qbit: Any = None                # qbittorrent.QBittorrent (lazy)

    @property
    def staging_dir(self) -> Path:
        """Per-job staging OUTSIDE Jellyfin-scanned library folders.

        Downloads used to land directly in library/movies etc., so
        when one job finished and triggered a Jellyfin refresh, the
        other still-downloading ugly-named partials got scanned into
        Recently Added. Staging lives at
        <library>/.pulse-staging/<folder>/job-<id>: same filesystem
        (atomic move on completion), not inside any library folder
        Jellyfin scans.
        """
        dest = Path(self.dest)
        root = getattr(self.settings, "library_root", None)
        base = Path(root) if root else dest.parent
        return base / ".pulse-staging" / dest.name / f"job-{self.job_id}"

    def ensure_staging(self) -> Path:
        staging = self.staging_dir
        staging.mkdir(parents=True, exist_ok=True)
        # qBittorrent runs as uid 1000; every level must be writable
        # (QBIT_UID/QBIT_GID -> chown+775, else 777; see 2.2).
        for parent in (staging, staging.parent, staging.parent.parent):
            _ensure_dest_writable(str(parent), self.env)
        if self.meta.get("staging") != str(staging):
            self.meta["staging"] = str(staging)
            try:
                self.store.patch_meta(self.job_id, staging=str(staging))
            except Exception:
                pass
        return staging

    def qbittorrent(self) -> Any:
        if self.qbit is None:
            self.qbit = client_from_env(self.env)
        return self.qbit

    def use_qbittorrent(self) -> bool:
        return engine_from_env(self.env) == "qbittorrent" \
            and self.qbittorrent() is not None

    def paused(self) -> bool:
        # The persisted meta flag is the shared truth: Telegram
        # buttons and the web panel both write it (patch_meta), so a
        # pause/resume from either surface is honoured here and the
        # live registry is kept in sync for card buttons. Falls back
        # to registry/meta when the store is unavailable (tests).
        store = self.store
        if store is not None and hasattr(store, "get"):
            try:
                job = store.get(self.job_id)
            except Exception:
                job = None
            if job is not None and "paused" in (job.get("meta") or {}):
                want = bool(job["meta"]["paused"])
                info = self.active.get(self.job_id)
                if info is not None:
                    info["paused"] = want
                return want
        info = self.active.get(self.job_id)
        if info is not None:
            return bool(info.get("paused"))
        return bool(self.meta.get("paused"))

    def user_cancelled(self) -> bool:
        """True only for an explicit user cancel (not bot shutdown)."""
        if self.active.get(self.job_id, {}).get("cancelled"):
            return True
        return self.store.get_state(self.job_id) == "cancel-requested"

    def cancelled(self) -> bool:
        """True when cancelled via Telegram or the web panel."""
        if self.active.get(self.job_id, {}).get("cancelled"):
            return True
        return self.store.get_state(self.job_id) == "cancel-requested"

    def refresh_jellyfin(self) -> None:
        jellyfin_mod.refresh_library(
            self.env.get("JELLYFIN_URL"), self.env.get("JELLYFIN_KEY")
        )

    def refresh_jellyfin_after_cancel(self) -> None:
        refresh_jellyfin_after_cancel(self.env)


_cancel_refresh_lock = threading.Lock()
_last_cancel_refresh = 0.0
CANCEL_REFRESH_DEBOUNCE_SECS = 15.0


def refresh_jellyfin_after_cancel(env: dict | None) -> bool:
    """Refresh Jellyfin after cancel cleanup, coalesced + never raises.

    Pre-allocated partials (aria2 falloc, qBittorrent) sit in the
    library folder while downloading, so Jellyfin may have scanned
    them in; deleting them without a rescan leaves ghost entries in
    Recently Added. Bot watcher, bot cancel fallback and panel
    cancel can all clean up the same job within seconds, so calls
    inside the debounce window collapse into one refresh.
    """
    global _last_cancel_refresh
    if not env:
        return False
    now = time.monotonic()
    with _cancel_refresh_lock:
        if now - _last_cancel_refresh < CANCEL_REFRESH_DEBOUNCE_SECS:
            return False
        _last_cancel_refresh = now
    try:
        return jellyfin_mod.refresh_library(
            env.get("JELLYFIN_URL"), env.get("JELLYFIN_KEY"))
    except Exception as exc:  # refresh must never break a cancel
        log.warning("Jellyfin refresh after cancel failed: %s", exc)
        return False


def check_disk(dest: str, min_free_gb: int,
               needed_bytes: int = 0) -> None:
    """Refuse to start/continue without room for the file + reserve."""
    os.makedirs(dest, exist_ok=True)
    free = shutil.disk_usage(dest).free
    reserve = min_free_gb * 1024**3
    if free < needed_bytes + reserve:
        need_gb = (needed_bytes + reserve) / 1024**3
        raise RuntimeError(
            f"⚠️ Not enough disk space: need ~{need_gb:.1f} GB "
            f"(incl. {min_free_gb} GB reserve), "
            f"{free / 1024**3:.1f} GB free.")


def stall_timeout_secs(env: dict | None) -> int:
    """Zero-progress stall limit (STALL_TIMEOUT_MINS, default 30).

    0 disables. Only *zero* progress counts — a slow torrent that
    is still moving bytes never trips this.
    """
    try:
        return max(0, int((env or {}).get("STALL_TIMEOUT_MINS")
                          or 30)) * 60
    except (TypeError, ValueError):
        return 30 * 60


def _delete_partial_files(paths, dest: str) -> int:
    """Delete a cancelled job's partial files (+ .aria2 controls).

    Only files inside ``dest`` are touched; empty folders left behind
    by a torrent are pruned up to (not including) ``dest`` itself.
    """
    root = Path(dest).resolve()
    removed = 0
    for item in paths or []:
        try:
            path = Path(item).resolve()
            if not path.is_relative_to(root):
                continue
            for candidate in (path, path.with_name(path.name + ".aria2")):
                if candidate.is_file():
                    candidate.unlink()
                    removed += 1
            parent = path.parent
            while parent != root and parent.is_relative_to(root):
                try:
                    parent.rmdir()  # only succeeds when empty
                except OSError:
                    break
                parent = parent.parent
        except OSError as exc:
            log.warning("Cancel cleanup could not remove %s: %s", item, exc)
    return removed


def cleanup_cancelled_job(aria: Any, dest: str, meta: dict,
                          qbit: Any = None,
                          env: dict | None = None) -> int:
    """Delete a user-cancelled job's partials, whatever stage it died at.

    Covers the windows the downloaders' own cleanup cannot reach:
    cancel during the retry sleep, a watcher that never got to run,
    or an aria2 GID removed externally. File paths are captured from
    aria2 (falling back to the paths persisted in meta) BEFORE the
    GID is removed — after removal aria2 can no longer report them,
    which is how partials used to survive cancellation. Idempotent.
    """
    removed = 0
    staging = (meta or {}).get("staging")
    if staging:
        # meta is partly caller/download-derived: never rmtree (or
        # delete partials under) a staging path that resolves
        # outside a real .pulse-staging tree. ".." segments and
        # symlinks are resolved before the check. Legit staging is
        # <library>/.pulse-staging/<folder>/job-<id>; dest is
        # <library>/<folder> (or the library root from aria_ctrl).
        staging_path = Path(str(staging)).resolve()
        dest_path = Path(dest).resolve()
        roots = (dest_path.parent / ".pulse-staging",
                 dest_path / ".pulse-staging")
        if not (staging_path.name.startswith("job-")
                and any(staging_path.is_relative_to(r) for r in roots)):
            log.warning("Refusing to clean staging outside "
                        ".pulse-staging: %s", staging_path)
            staging = None
        else:
            staging = str(staging_path)
    had_engine_job = bool((meta or {}).get("qbit_hash")
                          or (meta or {}).get("gid"))
    infohash = (meta or {}).get("qbit_hash")
    if infohash and qbit is not None:
        # Category-guarded inside the client: a non-Pulse torrent
        # with this hash is refused, never deleted.
        try:
            paths = [str(Path(dest) / f["name"])
                     for f in qbit.files(infohash)]
        except Exception:
            paths = list(meta.get("files") or [])
        try:
            qbit.delete(infohash, delete_files=True)
        except Exception as exc:
            log.debug("qBittorrent delete during cancel cleanup: %s", exc)
        removed += _delete_partial_files(paths, dest)
        if staging:
            removed += _delete_partial_files(paths, staging)
    gid = (meta or {}).get("gid")
    if gid and aria is None:
        # aria2 unreachable: persisted paths still let us clear
        # partials (and the Jellyfin ghost) instead of stranding them.
        removed += _delete_partial_files(
            list(meta.get("files") or []), dest)
        if staging:
            removed += _delete_partial_files(
                list(meta.get("files") or []), staging)
    if gid and aria is not None:
        paths = []
        try:
            paths = [str(f.path) for f in aria.get(gid).files]
        except Exception:
            paths = list(meta.get("files") or [])
        try:
            aria.remove(gid, files=True)
        except Exception as exc:
            log.debug("aria2 remove during cancel cleanup failed: %s", exc)
        removed += _delete_partial_files(paths, dest)
        if staging:
            removed += _delete_partial_files(paths, staging)
    tmp = (meta or {}).get("gdown_tmp")
    if tmp:  # per-job gdown temp folder, only ever ours to delete
        tmp_path = Path(str(tmp))
        if tmp_path.name.startswith(".pulse-gdown-") and \
                tmp_path.resolve().parent in (
                    Path(dest).resolve(),
                    Path(staging).resolve() if staging else Path(dest).resolve()):
            shutil.rmtree(tmp_path, ignore_errors=True)
    name = (meta or {}).get("name")
    if name and (meta or {}).get("type") in (None, "file"):
        # Telegram-file partial: <name>.part + bitmap sidecar
        for root in (dest, staging):
            if not root:
                continue
            part = Path(root) / (Path(str(name)).name + ".part")
            removed += _delete_partial_files(
                [part, part.with_name(part.name + ".json")], root)
    if staging:
        # Whole per-job staging tree is ours (validated above);
        # clear it on cancel.
        shutil.rmtree(staging, ignore_errors=True)
    if env and (removed or had_engine_job):
        # Partials may already be gone (watcher cleaned first) while
        # Jellyfin still holds the ghost entry; debounce coalesces.
        refresh_jellyfin_after_cancel(env)
    return removed


def finalize_to_library(ctx: JobContext, paths: list,
                        move_unrenamed: bool = True) -> list[str]:
    """Rename+clean in staging, then move the clean result to dest.

    Paths may be in staging (new jobs), in dest (legacy in-flight
    jobs started before staging existed), or in qBittorrent's temp
    root; anything outside staging is moved in first. Only the
    clean, organised folder/file ever lands in the library dest,
    so a Jellyfin refresh can never scan an ugly partial.
    Returns renamed names ([] when no media was found).
    """
    staging = ctx.ensure_staging()
    dest = Path(ctx.dest)

    collision_free = collision_free_path  # capped, truncation-safe
    dest.mkdir(parents=True, exist_ok=True)
    staged: list[str] = []
    for item in paths or []:
        path = Path(str(item))
        if not path.exists():
            continue
        if path.resolve().is_relative_to(staging.resolve()):
            staged.append(str(path))
        else:
            # Preserve relative subpath (e.g. Subs/English.srt from
            # qBittorrent temp root) so rescue_subs can find it:
            # strip only the common download-root prefix.
            rel = Path(path.name)
            for marker in ("Subs", "Subtitles", "subs", "subtitles"):
                if marker in path.parts:
                    rel = Path(*path.parts[path.parts.index(marker):])
                    break
            target = staging / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() and target.resolve() != path.resolve():
                target = collision_free(target)
            shutil.move(str(path), str(target))
            staged.append(str(target))
    renamed = rename_media_files(staged, str(staging))
    if not renamed:
        if move_unrenamed:  # non-media download: keep old behaviour
            for item in staged:
                src = Path(item)
                if src.exists():
                    shutil.move(str(src),
                                str(collision_free(dest / src.name)))
            shutil.rmtree(staging, ignore_errors=True)
        return []
    # Move each renamed item's top-level folder (Movie (2024)/,
    # Show/) or bare file into dest, merging on collision.
    moved_tops: set[Path] = set()
    for name in renamed:
        found = next((f for f in staging.rglob(name) if f.is_file()), None)
        if found is None:
            continue
        rel = found.relative_to(staging)
        top = staging / rel.parts[0] if len(rel.parts) > 1 else found
        if top in moved_tops:
            continue
        moved_tops.add(top)
        target = dest / top.name
        if top.is_file():
            # Bare file (no year/episode folder): renamed companion
            # subtitles sit beside it in staging (Inception.English.srt)
            # and are not in `renamed` — move them too or the rmtree
            # below deletes them.
            companions = [
                c for c in sorted(top.parent.iterdir())
                if c.is_file() and c != top
                and c.suffix.lower() in (".srt", ".ass", ".vtt", ".sub")
                and (c.stem == top.stem
                     or c.stem.startswith(top.stem + "."))]
            dst = collision_free(target)
            shutil.move(str(top), str(dst))
            for comp in companions:
                suffix = comp.name[len(top.stem):]
                shutil.move(str(comp), str(collision_free(
                    dest / truncate_filename(dst.stem + suffix))))
        elif not target.exists():
            shutil.move(str(top), str(target))
        else:
            for src in sorted(top.rglob("*")):
                if src.is_file():
                    dst = target / src.relative_to(top)
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst = collision_free(dst)
                    shutil.move(str(src), str(dst))
    shutil.rmtree(staging, ignore_errors=True)
    return renamed


async def _watch_aria2(ctx: JobContext, msg: Any, download: Any,
                       icon: str, title: str) -> None:
    """Follow an aria2 download to completion, updating card + DB progress."""
    gid = download.gid
    fail_count = 0
    last_ui = 0.0
    poll_interval = 2.0  # adaptive: fast while resolving, slower while transferring
    dest_name = Path(ctx.dest).name
    # Captured before any aria2 removal, starting with the download
    # object itself: a GID removed externally before the first poll
    # must not strand its partial files.
    try:
        known_paths: list[str] = [str(f.path) for f in download.files]
    except Exception:
        known_paths = []
    if known_paths:
        ctx.meta["files"] = known_paths
    pause_applied: bool | None = None  # what we last set on this GID
    disk_checked = False
    stall_secs = stall_timeout_secs(ctx.env)
    last_bytes = 0
    last_progress_at = time.monotonic()

    async def enforce_pause() -> None:
        """Apply the job's paused flag to the CURRENT gid.

        Pause pressed before the GID existed (or during magnet
        metadata, before the follow to the real GID) used to be lost:
        _control_one had no GID to pause and nothing re-applied it.
        Only transitions we own are enforced, so a GID paused
        directly from the panel is not force-resumed here.
        """
        nonlocal pause_applied
        want = ctx.paused()
        if want and pause_applied is not True:
            try:
                await asyncio.to_thread(ctx.aria.pause, gid)
                pause_applied = True
            except Exception as exc:
                log.debug("aria2 pause job #%s gid %s: %s",
                          ctx.job_id, gid, exc)
        elif not want and pause_applied is True:
            try:
                await asyncio.to_thread(ctx.aria.resume, gid)
                pause_applied = False
            except Exception as exc:
                log.debug("aria2 resume job #%s gid %s: %s",
                          ctx.job_id, gid, exc)

    try:
        await enforce_pause()
        while True:
            # Sleep in short slices so cancellation stays responsive
            # without busy-polling the aria2 RPC.
            waited = 0.0
            while waited < poll_interval:
                await asyncio.sleep(0.5)
                waited += 0.5
                if ctx.cancelled():
                    raise asyncio.CancelledError()

            try:
                current = ctx.aria.get(gid)
                fail_count = 0
            except Exception as exc:
                fail_count += 1
                log.warning("aria2 poll failed for job #%s (%s/3): %s",
                            ctx.job_id, fail_count, exc)
                if fail_count >= 3:
                    raise RuntimeError(
                        "Lost connection to aria2c — will retry on restart."
                    ) from exc
                continue

            if current.has_failed or getattr(current, "is_removed", False):
                error = current.error_message or "aria2c reported download failure."
                ctx.aria.remove(gid, files=False)
                raise RuntimeError(error)

            # Magnet metadata completes first under its own GID, followed by
            # the real download GID. Follow it and persist for restart resume.
            try:
                paths_now = [str(f.path) for f in current.files]
                if paths_now:
                    known_paths = paths_now
                    ctx.meta["files"] = paths_now
            except Exception:
                pass
            await enforce_pause()

            follow_ids = getattr(current, "followed_by_ids", None) or []
            if follow_ids:
                gid = follow_ids[0]
                ctx.meta["gid"] = gid
                # patch_meta, not set_state(full meta): the in-memory
                # meta is stale and would clobber a persisted paused
                # flag (and progress) written since the job started.
                ctx.store.patch_meta(ctx.job_id, gid=gid)
                if ctx.job_id in ctx.active:
                    ctx.active[ctx.job_id]["gid"] = gid
                pause_applied = None  # new GID: re-apply pause to it
                await enforce_pause()
                continue

            # Size-aware disk guard once the real total is known,
            # and a zero-progress stall watchdog (paused exempt).
            if current.total_length and not disk_checked:
                disk_checked = True
                check_disk(ctx.dest, getattr(ctx.settings, "min_free_gb", 0),
                           needed_bytes=max(
                               0, current.total_length
                               - current.completed_length))
            if ctx.paused() or current.completed_length > last_bytes:
                last_bytes = current.completed_length
                last_progress_at = time.monotonic()
            elif stall_secs > 0 and \
                    time.monotonic() - last_progress_at > stall_secs:
                raise RuntimeError(
                    f"Stalled: no progress for {stall_secs // 60}m "
                    f"(peers={getattr(current, 'connections', 0) or 0}).")
            is_metadata = bool(getattr(current, "is_metadata", False))
            bytes_done = bool(current.total_length) and (
                current.completed_length >= current.total_length
            )
            if (current.is_complete or bytes_done) and not is_metadata:
                ctx.aria.remove(gid, files=False)
                display_name = getattr(current, "name", "") or ""
                # Rename + Jellyfin-organise for every aria2 type
                # (magnet, torrent, HTTP, Drive), not just torrents.
                try:
                    paths = [str(f.path) for f in current.files]
                except Exception as exc:
                    log.warning("Could not read download file list: %s", exc)
                    paths = []
                renamed = await asyncio.to_thread(
                    finalize_to_library, ctx, paths)
                if len(renamed) == 1:
                    display_name = renamed[0]
                elif renamed:
                    display_name = (
                        f"{Path(display_name).name} ({len(renamed)} files renamed)"
                    )
                ctx.store.patch_meta(
                    ctx.job_id, name=display_name, progress=100,
                    done_bytes=current.total_length,
                    total_bytes=current.total_length, speed=0,
                )
                ctx.store.set_state(ctx.job_id, "done")
                for _p in paths:  # own .aria2 controls only
                    Path(str(_p) + ".aria2").unlink(missing_ok=True)
                await ctx.edit(msg, card("✅", "Complete", ctx.job_id, [
                    f"📄 `{md_escape(display_name)}`",
                    f"📦 `{human_size(current.total_length)}`",
                    f"📂 `{dest_name}`",
                ]), force=True)
                # Complete card stays (Kamalesh: know done vs not).
                await asyncio.to_thread(ctx.refresh_jellyfin)
                return

            # Back off once bytes are flowing; UI edits are throttled anyway.
            poll_interval = 5.0 if current.total_length else 2.0
            if current.total_length and time.time() - last_ui >= ctx.settings.ui_secs:
                last_ui = time.time()
                pct = current.completed_length / current.total_length * 100
                speed = current.download_speed
                remaining = (current.total_length - current.completed_length) / (speed + 0.001)
                peers = getattr(current, "connections", 0) or 0
                rows = [
                    f"📄 `{md_escape(smart_rename(current.name))}`",
                    f"📊 `{bar(pct)}`",
                    f"📈 **{pct:.1f}%** · `{human_size(current.completed_length)}`"
                    f" / `{human_size(current.total_length)}`",
                    f"⚡ `{human_size(speed)}/s`  ⏱ `{eta_str(remaining)}`",
                ]
                if icon == "🧲" and peers:
                    rows.append(f"🟢 **{peers}** peers")
                rows.append(f"📂 `{dest_name}`")
                await ctx.edit(msg, card(icon, title, ctx.job_id, rows))
                ctx.store.patch_meta(
                    ctx.job_id, name=getattr(current, "name", ""), gid=gid,
                    files=known_paths,
                    progress=round(pct, 1), done_bytes=current.completed_length,
                    total_bytes=current.total_length, speed=speed,
                )
    except asyncio.CancelledError:
        if ctx.user_cancelled():
            # Paths first, removal second (cleanup_cancelled_job):
            # once the GID is removed aria2 cannot report its files.
            # known_paths/meta cover a GID already removed externally.
            meta = {**ctx.meta, "gid": gid,
                    "files": known_paths or ctx.meta.get("files") or []}
            removed = await asyncio.to_thread(
                cleanup_cancelled_job, ctx.aria, ctx.dest, meta, env=ctx.env)
        else:  # shutdown/restart: keep partials so it resumes
            removed = 0
        log.info("Job #%s cancelled; removed %d partial file(s)",
                 ctx.job_id, removed)
        await ctx.edit(
            msg, card("❌", "Cancelled", ctx.job_id, [
                f"📂 `{dest_name}`",
                "🧹 Partial files cleared." if ctx.user_cancelled()
                else "⏸ Paused for restart — will resume.",
            ]),
            force=True,
        )
        if ctx.user_cancelled():
            ctx.delete_later(msg, 10)
        raise


async def _resume_or_add(ctx: JobContext, msg: Any, icon: str, title: str,
                         add: Callable[[], Any]) -> None:
    """Resume a previous aria2 GID when possible, else add a fresh download."""
    if ctx.meta.get("gid"):
        try:
            download = ctx.aria.get(ctx.meta["gid"])
            if ctx.job_id in ctx.active:
                ctx.active[ctx.job_id]["gid"] = download.gid
            await _watch_aria2(ctx, msg, download, icon, title)
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.info("Job #%s: old GID unusable (%s); re-adding", ctx.job_id, exc)
    download = add()
    ctx.meta["gid"] = download.gid
    ctx.store.patch_meta(ctx.job_id, gid=download.gid)
    if ctx.job_id in ctx.active:
        ctx.active[ctx.job_id]["gid"] = download.gid
    await _watch_aria2(ctx, msg, download, icon, title)


def _ensure_dest_writable(dest: str,
                          env: dict[str, str] | None = None) -> None:
    """Library subdirs were root-owned 755; qBittorrent (uid 1000)
    could not write save_path once useDownloadPath=false, so every
    torrent landed in state=error (jobs 32-34). Create + make
    writable, best effort (Pulse container runs as root). With
    QBIT_UID/QBIT_GID set, chown + 775 instead of world-writable.
    """
    try:
        d = Path(dest)
        d.mkdir(parents=True, exist_ok=True)
        uid = (env or {}).get("QBIT_UID") or os.getenv("QBIT_UID")
        gid = (env or {}).get("QBIT_GID") or os.getenv("QBIT_GID")
        if uid and gid:
            os.chown(d, int(uid), int(gid))
            os.chmod(d, 0o775)
        else:
            os.chmod(d, 0o777)
    except (OSError, ValueError) as exc:
        log.warning("dest %s permissions not updated: %s", dest, exc)

def _qbit_save_path(ctx: JobContext) -> str:
    """Save path as qBittorrent sees it: per-job staging, so partials
    never sit in a Jellyfin-scanned library folder."""
    root = (ctx.env.get("QBIT_LIBRARY_ROOT") or "/pulse-library").rstrip("/")
    staging = ctx.ensure_staging()
    try:
        rel = staging.resolve().relative_to(
            ctx.settings.library_root.resolve())
        return f"{root}/{rel.as_posix()}"
    except Exception:
        return (f"{root}/.pulse-staging/{Path(ctx.dest).name}"
                f"/job-{ctx.job_id}")



def _map_qbit_path(ctx: JobContext, qpath: str) -> str:
    """Map a qBittorrent-container path to Pulse's view.

    /pulse-library/... is the library (ctx.settings.library_root);
    /downloads/... is qBittorrent's temp/completed root, mounted
    into Pulse at QBIT_DOWNLOADS_ROOT (default /qbit-downloads).
    TempPathEnabled put completed files in /downloads/incomplete
    while Pulse renamed from dest and found nothing (jobs 29-31).
    """
    root = (ctx.env.get("QBIT_LIBRARY_ROOT") or "/pulse-library").rstrip("/")
    dl_root = (ctx.env.get("QBIT_DOWNLOADS_ROOT")
               or "/qbit-downloads").rstrip("/")
    q = str(qpath or "")
    if q == root or q.startswith(root + "/"):
        return str(ctx.settings.library_root) + q[len(root):]
    if q == "/downloads" or q.startswith("/downloads/"):
        return dl_root + q[len("/downloads"):]
    return q


def _qbit_file_paths(ctx: JobContext, current: dict,
                     files: list[dict]) -> list[str]:
    """Actual on-disk paths for a completed qBittorrent torrent."""
    candidates: list[str] = []
    content = str(current.get("content_path") or "")
    names = [str(f.get("name") or "") for f in files if f.get("name")]
    if content and len(names) == 1 and \
            Path(content).name == Path(names[0]).name:
        candidates.append(_map_qbit_path(ctx, content))
    for base_key in ("download_path", "save_path"):
        base = str(current.get(base_key) or "")
        if base:
            candidates += [_map_qbit_path(ctx, f"{base.rstrip('/')}/{n}")
                           for n in names]
    if content and not names:
        candidates.append(_map_qbit_path(ctx, content))
    candidates += [str(ctx.staging_dir / n) for n in names]
    candidates += [str(Path(ctx.dest) / n) for n in names]  # legacy
    seen, out = set(), []
    for c in candidates:
        if c not in seen:
            seen.add(c); out.append(c)
    existing = [c for c in out if Path(c).exists()]
    return existing or out

async def _watch_qbittorrent(ctx: JobContext, msg: Any,
                             infohash: str) -> None:
    """Follow a qBittorrent torrent to completion (category pulse)."""
    qbit = ctx.qbittorrent()
    dest_name = Path(ctx.dest).name
    last_ui = 0.0
    fail_count = 0
    pause_applied: bool | None = None
    error_recovered = False
    disk_checked = False
    stall_secs = stall_timeout_secs(ctx.env)
    last_bytes = 0
    last_progress_at = time.monotonic()

    async def enforce_pause() -> None:
        nonlocal pause_applied
        want = ctx.paused()
        try:
            if want and pause_applied is not True:
                await asyncio.to_thread(qbit.pause, infohash)
                pause_applied = True
            elif not want and pause_applied is True:
                await asyncio.to_thread(qbit.resume, infohash)
                pause_applied = False
        except Exception as exc:
            log.debug("qBittorrent pause job #%s: %s", ctx.job_id, exc)

    try:
        await enforce_pause()
        while True:
            waited = 0.0
            while waited < 2.0:
                await asyncio.sleep(0.5)
                waited += 0.5
                if ctx.cancelled():
                    raise asyncio.CancelledError()
            try:
                current = await asyncio.to_thread(qbit.get, infohash)
                fail_count = 0
            except Exception as exc:
                fail_count += 1
                log.warning("qBittorrent poll failed job #%s (%s/3): %s",
                            ctx.job_id, fail_count, exc)
                if fail_count >= 3:
                    raise RuntimeError(
                        "Lost connection to qBittorrent — will retry.") from exc
                continue
            if current is None:
                raise RuntimeError(
                    "Torrent vanished from qBittorrent (removed externally?).")
            await enforce_pause()
            state = str(current.get("state", ""))
            progress = float(current.get("progress") or 0)
            total = int(current.get("size") or current.get("total_size") or 0)
            done = int(current.get("downloaded") or 0)
            speed = int(current.get("dlspeed") or 0)
            peers = int(current.get("num_seeds") or 0) + \
                int(current.get("num_leechs") or 0)
            name = str(current.get("name") or "")
            if state in ("error", "missingFiles"):
                if not error_recovered:
                    # One recovery per watch: fix dest perms, recheck
                    # + start. Permission errors (jobs 32-34) clear
                    # this way; a bare retry loop never did.
                    error_recovered = True
                    ctx.ensure_staging()
                    log.warning(
                        "Job #%s qBittorrent state %s; recheck+start",
                        ctx.job_id, state)
                    await asyncio.to_thread(qbit.recheck, infohash)
                    await asyncio.sleep(3)
                    await asyncio.to_thread(qbit.resume, infohash)
                    pause_applied = False
                    continue
                raise RuntimeError(
                    f"qBittorrent reported state {state} "
                    f"(save_path={current.get('save_path')}); "
                    "recheck+start did not clear it.")
            if state in ("moving", "checkingUP", "checkingDL",
                         "checkingResumeData"):
                last_progress_at = time.monotonic()
                continue  # qBittorrent still moving/checking files
            if total and not disk_checked:
                disk_checked = True
                check_disk(ctx.dest, getattr(ctx.settings, "min_free_gb", 0),
                           needed_bytes=max(0, total - done))
            if ctx.paused() or done > last_bytes:
                last_bytes = done
                last_progress_at = time.monotonic()
            elif stall_secs > 0 and progress < 1.0 and \
                    time.monotonic() - last_progress_at > stall_secs:
                raise RuntimeError(
                    f"Stalled: no progress for {stall_secs // 60}m "
                    f"(peers={peers}).")
            complete = progress >= 1.0 or state in (
                "uploading", "stalledUP", "pausedUP", "stoppedUP", "forcedUP", "queuedUP")
            if complete and total:
                files = await asyncio.to_thread(qbit.files, infohash)
                paths = _qbit_file_paths(ctx, current, files)
                existing = [x for x in paths if Path(x).exists()]
                if not existing:
                    raise RuntimeError(
                        "qBittorrent complete but files not found at "
                        + ", ".join(paths[:3]))
                # Rename+clean in staging, move clean folder to
                # dest. Legacy jobs (savepath was dest) and
                # temp-path completions are moved into staging
                # first by finalize_to_library.
                renamed = await asyncio.to_thread(
                    finalize_to_library, ctx, existing, False)
                if not renamed:
                    raise RuntimeError(
                        "qBittorrent complete but rename found no media "
                        f"in {existing[:3]}")
                # Only now remove from qBittorrent (no seeding).
                await asyncio.to_thread(
                    qbit.delete, infohash, delete_files=False)
                display = renamed[0] if len(renamed) == 1 else (
                    f"{Path(name).name} ({len(renamed)} files renamed)"
                    if renamed else name)
                ctx.store.patch_meta(
                    ctx.job_id, name=display, progress=100,
                    done_bytes=total, total_bytes=total, speed=0)
                ctx.store.set_state(ctx.job_id, "done")
                await ctx.edit(msg, card("✅", "Complete", ctx.job_id, [
                    f"📄 `{md_escape(display)}`",
                    f"📦 `{human_size(total)}`",
                    f"📂 `{dest_name}`",
                ]), force=True)
                # Complete card stays (Kamalesh: know done vs not).
                await asyncio.to_thread(ctx.refresh_jellyfin)
                return
            if total and time.time() - last_ui >= ctx.settings.ui_secs:
                last_ui = time.time()
                pct = progress * 100
                eta = int(current.get("eta") or 0)
                rows = [
                    f"📄 `{md_escape(smart_rename(name))}`",
                    f"📊 `{bar(pct)}`",
                    f"📈 **{pct:.1f}%** · `{human_size(done)}`"
                    f" / `{human_size(total)}`",
                    f"⚡ `{human_size(speed)}/s`  ⏱ "
                    f"`{eta_str(eta) if 0 < eta < 8640000 else '—'}`",
                    f"🟢 **{peers}** peers",
                    f"📂 `{dest_name}`",
                ]
                await ctx.edit(msg, card("🧲", "Torrent", ctx.job_id, rows))
                ctx.store.patch_meta(
                    ctx.job_id, name=name, progress=round(pct, 1),
                    done_bytes=done, total_bytes=total, speed=speed,
                    peers=peers)
    except asyncio.CancelledError:
        if ctx.user_cancelled():
            meta = {**ctx.meta, "qbit_hash": infohash}
            removed = await asyncio.to_thread(
                cleanup_cancelled_job, None, ctx.dest, meta, qbit=qbit,
                env=ctx.env)
        else:
            removed = 0
        log.info("Job #%s cancelled; removed %d partial file(s)",
                 ctx.job_id, removed)
        await ctx.edit(msg, card("❌", "Cancelled", ctx.job_id, [
            f"📂 `{dest_name}`",
            "🧹 Partial files cleared." if ctx.user_cancelled()
            else "⏸ Paused for restart — will resume.",
        ]), force=True)
        if ctx.user_cancelled():
            ctx.delete_later(msg, 10)
        raise


async def _qbit_magnet(ctx: JobContext, msg: Any) -> None:
    ctx.ensure_staging()
    qbit = ctx.qbittorrent()
    infohash = ctx.meta.get("qbit_hash") or magnet_infohash(ctx.meta["url"])
    existing = None
    if infohash:
        existing = await asyncio.to_thread(qbit.get, infohash)
    if existing is None:  # fresh add or restart with torrent gone
        infohash = await asyncio.to_thread(
            qbit.add_magnet, ctx.meta["url"],
            _qbit_save_path(ctx), ctx.job_id)
    if not infohash:
        raise RuntimeError("Could not determine magnet infohash.")
    ctx.meta["qbit_hash"] = infohash
    ctx.meta["engine"] = "qbittorrent"
    ctx.store.patch_meta(ctx.job_id, qbit_hash=infohash,
                         engine="qbittorrent")
    if ctx.job_id in ctx.active:
        ctx.active[ctx.job_id]["qbit_hash"] = infohash
    await _watch_qbittorrent(ctx, msg, infohash)


async def magnet_dl(ctx: JobContext) -> None:
    if ctx.use_qbittorrent():
        msg = await ctx.reply(ctx.event, card(
            "🧲", "Queuing Magnet", ctx.job_id, [
                f"📂 `{Path(ctx.dest).name}`",
                "⏳ Adding to qBittorrent...",
            ]))
        await _qbit_magnet(ctx, msg)
        return
    msg = await ctx.reply(ctx.event, card("🧲", "Queuing Magnet", ctx.job_id, [
        f"📂 `{Path(ctx.dest).name}`", "⏳ Connecting to aria2c...",
    ]))
    await _resume_or_add(ctx, msg, "🧲", "Torrent",
                         lambda: ctx.aria.add_magnet(ctx.meta["url"], str(ctx.ensure_staging())))


async def _recover_event(ctx: JobContext) -> Any:
    """Re-fetch the original Telegram message after a restart."""
    event = ctx.event
    if event is not None and getattr(event, "document", None):
        return event
    chat_id, msg_id = ctx.meta.get("chat_id"), ctx.meta.get("msg_id")
    if chat_id and msg_id:
        try:
            return await ctx.tg.get_messages(chat_id, ids=msg_id)
        except Exception as exc:
            log.warning("Job #%s: could not recover message: %s", ctx.job_id, exc)
    return None


async def torrent_dl(ctx: JobContext) -> None:
    event = await _recover_event(ctx)
    if event is None or not getattr(event, "document", None):
        raise RuntimeError("Torrent attachment is unavailable.")
    ctx.event = event
    engine = "qBittorrent" if ctx.use_qbittorrent() else "aria2"
    msg = await ctx.reply(event, card("🧲", "Starting torrent", ctx.job_id, [
        f"📂 `{Path(ctx.dest).name}`", f"⏳ Adding torrent to {engine}...",
    ]))
    if ctx.use_qbittorrent() and ctx.meta.get("qbit_hash"):
        existing = await asyncio.to_thread(
            ctx.qbittorrent().get, ctx.meta["qbit_hash"])
        if existing is not None:  # restart re-attach, no duplicate add
            if ctx.job_id in ctx.active:
                ctx.active[ctx.job_id]["qbit_hash"] = ctx.meta["qbit_hash"]
            await _watch_qbittorrent(ctx, msg, ctx.meta["qbit_hash"])
            return
    if ctx.meta.get("gid") and not ctx.use_qbittorrent():
        # _resume_or_add's add() here was lambda: None — an expired
        # GID crashed on None.gid instead of re-downloading the
        # .torrent attachment below.
        try:
            download = await asyncio.to_thread(ctx.aria.get, ctx.meta["gid"])
            if ctx.job_id in ctx.active:
                ctx.active[ctx.job_id]["gid"] = download.gid
            await _watch_aria2(ctx, msg, download, "🧲", "Torrent")
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.info("Job #%s: old torrent GID unusable (%s); "
                     "re-downloading .torrent", ctx.job_id, exc)
    fd, torrent_path = tempfile.mkstemp(
        prefix="torrent-", suffix=".torrent", dir=str(ctx.settings.data_dir)
    )
    os.close(fd)
    try:
        result = await event.download_media(file=torrent_path)
        if not result or not os.path.exists(torrent_path) or os.path.getsize(torrent_path) == 0:
            raise RuntimeError("Telegram returned an empty torrent attachment.")
        if ctx.use_qbittorrent():
            ctx.ensure_staging()
            infohash = await asyncio.to_thread(
                ctx.qbittorrent().add_torrent_file, torrent_path,
                _qbit_save_path(ctx), ctx.job_id)
            if not infohash:
                raise RuntimeError("Could not determine torrent infohash.")
            ctx.meta["qbit_hash"] = infohash
            ctx.meta["engine"] = "qbittorrent"
            ctx.store.patch_meta(ctx.job_id, qbit_hash=infohash,
                                 engine="qbittorrent")
            if ctx.job_id in ctx.active:
                ctx.active[ctx.job_id]["qbit_hash"] = infohash
            download = None
        else:
            download = ctx.aria.add_torrent(
                torrent_path, str(ctx.ensure_staging()))
    finally:
        try:
            os.remove(torrent_path)
        except FileNotFoundError:
            pass
    if download is None:  # qBittorrent path
        await _watch_qbittorrent(ctx, msg, ctx.meta["qbit_hash"])
        return
    ctx.meta["gid"] = download.gid
    ctx.store.patch_meta(ctx.job_id, gid=download.gid)
    if ctx.job_id in ctx.active:
        ctx.active[ctx.job_id]["gid"] = download.gid
    await _watch_aria2(ctx, msg, download, "🧲", "Torrent")


async def http_dl(ctx: JobContext) -> None:
    raw_name = Path(ctx.meta["url"].split("?")[0]).name or f"dl_{int(time.time())}"
    name = smart_rename(raw_name)
    msg = await ctx.reply(ctx.event, card("🌐", "HTTP Transfer", ctx.job_id, [
        f"📄 `{md_escape(name)}`", f"📂 `{Path(ctx.dest).name}`",
        "⏳ Starting aria2c...",
    ]))
    await _resume_or_add(
        ctx, msg, "🌐", "HTTP",
        lambda: ctx.aria.add_uris([ctx.meta["url"]],
                                  str(ctx.ensure_staging()), out=name),
    )


async def gdrive_dl(ctx: JobContext) -> None:
    url = ctx.meta["url"]
    dest_name = Path(ctx.dest).name
    msg = await ctx.reply(ctx.event, card("☁️", "Google Drive", ctx.job_id, [
        f"📂 `{dest_name}`", "⏳ Trying aria2c + cookies...",
    ]))

    cookies_file = ctx.settings.data_dir / "gdrive_cookies.txt"
    if cookies_file.exists():
        try:
            download = ctx.aria.add_uris(
                [url], str(ctx.ensure_staging()),
                extra_options={"load-cookies": str(cookies_file)},
            )
            ctx.meta["gid"] = download.gid
            ctx.store.patch_meta(ctx.job_id, gid=download.gid)
            if ctx.job_id in ctx.active:
                ctx.active[ctx.job_id]["gid"] = download.gid
            await ctx.edit(msg, card("☁️", "Google Drive", ctx.job_id, [
                f"📂 `{dest_name}`", "⚡ Downloading via aria2c + cookies...",
            ]))
            await _watch_aria2(ctx, msg, download, "☁️", "GDrive")
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("aria2c GDrive attempt failed (%s), falling back to gdown", exc)

    await ctx.edit(msg, card("☁️", "Google Drive", ctx.job_id, [
        f"📂 `{dest_name}`", "⏳ Falling back to gdown...",
        "_(Place `gdrive_cookies.txt` in bot dir for faster downloads)_",
    ]))

    # Per-job temp subfolder inside dest: everything gdown writes
    # is unambiguously this job's. The old before/after diff of the
    # whole destination renamed (on success) or deleted (on cancel)
    # other concurrent jobs' new files in the same folder.
    staging = ctx.ensure_staging()
    tmp_dir = Path(tempfile.mkdtemp(
        prefix=f".pulse-gdown-{ctx.job_id}-", dir=staging))
    # Persisted so cancel cleanup can find it even if this process
    # dies (panel cancel with the bot down).
    ctx.store.patch_meta(ctx.job_id, gdown_tmp=str(tmp_dir))
    gdown_bin = shutil.which("gdown") or str(ctx.settings.data_dir / "venv/bin/gdown")
    try:
        process = await asyncio.create_subprocess_exec(
            gdown_bin, "--fuzzy", url, "-O", str(tmp_dir) + "/", "--quiet",
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except FileNotFoundError as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise RuntimeError(
            "gdown is not installed or not in PATH. Install via: pip install gdown"
        ) from exc

    if ctx.job_id in ctx.active:
        ctx.active[ctx.job_id]["process"] = process
    last_ui = time.time()
    gdown_paused = False
    try:
        while True:
            if ctx.cancelled():
                raise asyncio.CancelledError()
            # Panel pause only writes the flag (no process handle
            # across processes); honour it here. Bot pause also
            # SIGSTOPs directly — double-stop is harmless.
            want_pause = ctx.paused()
            if want_pause and not gdown_paused:
                try:
                    process.send_signal(signal.SIGSTOP)
                    gdown_paused = True
                except (ProcessLookupError, OSError):
                    pass
            elif not want_pause and gdown_paused:
                try:
                    process.send_signal(signal.SIGCONT)
                    gdown_paused = False
                except (ProcessLookupError, OSError):
                    pass
            try:
                await asyncio.wait_for(process.wait(), timeout=2.0)
                break
            except TimeoutError:
                if time.time() - last_ui >= ctx.settings.ui_secs:
                    last_ui = time.time()
                    await ctx.edit(msg, card("☁️", "Downloading", ctx.job_id, [
                        f"📂 `{dest_name}`", "⏳ gdown in progress...",
                    ]))
        if process.returncode == 0:
            moved = []
            for path in sorted(tmp_dir.rglob("*")):
                if not path.is_file():
                    continue
                target = staging / path.relative_to(tmp_dir)
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists():
                    target = collision_free_path(target)
                shutil.move(str(path), str(target))
                moved.append(target)
            await asyncio.to_thread(finalize_to_library, ctx, moved)
            ctx.store.patch_meta(ctx.job_id, progress=100, speed=0)
            ctx.store.set_state(ctx.job_id, "done")
            await ctx.edit(msg, card("✅", "GDrive Complete", ctx.job_id, [
                f"📂 `{dest_name}`",
            ]), force=True)
            await asyncio.to_thread(ctx.refresh_jellyfin)
        else:
            raise RuntimeError(
                "gdown exited with non-zero — check link/permissions or add cookies."
            )
    except asyncio.CancelledError:
        try:
            process.terminate()
            await asyncio.sleep(0.5)
            process.kill()
        except ProcessLookupError:
            pass
        if ctx.user_cancelled():
            ctx.refresh_jellyfin_after_cancel()
        await ctx.edit(msg, card("❌", "Cancelled", ctx.job_id, [
            f"📂 `{dest_name}`",
            "🧹 Partial files cleared." if ctx.user_cancelled()
            else "⏸ Interrupted — will retry after restart.",
        ]), force=True)
        ctx.delete_later(msg, 10)
        raise
    finally:
        # Only this job's temp folder; gdown has no resume here, so
        # a partial in it is useless on retry/restart either way.
        shutil.rmtree(tmp_dir, ignore_errors=True)

async def file_dl(ctx: JobContext) -> None:
    """Telegram document download: parallel segmented streams.

    Segments are chunk-aligned with a bitmap sidecar for resume;
    each stream is bounded by ``limit`` so it cannot overrun its
    segment. Pause/cancel/progress behave as before.
    """
    event = await _recover_event(ctx)
    if event is None or not getattr(event, "document", None):
        ctx.store.set_state(ctx.job_id, "failed")
        await ctx.reply(None, card("❌", "Recovery Failed", ctx.job_id,
                                   ["Original message no longer accessible after restart."]))
        # Failed card stays
        return
    ctx.event = event

    raw_name = next(
        (getattr(a, "file_name", None) for a in event.document.attributes
         if hasattr(a, "file_name")),
        None,
    ) or f"tg_{event.id}"
    name = smart_rename(raw_name)
    final = safe_join(str(ctx.ensure_staging()), name)
    part = final.with_name(final.name + ".part")
    # Legacy in-flight job: .part/sidecar sat in dest (scanned by
    # Jellyfin). Move them into staging so resume keeps working
    # and the partial leaves the library folder.
    legacy_part = Path(ctx.dest) / part.name
    if not part.exists() and legacy_part.exists():
        shutil.move(str(legacy_part), str(part))
        legacy_sidecar = legacy_part.with_name(legacy_part.name + ".json")
        if legacy_sidecar.exists():
            shutil.move(str(legacy_sidecar),
                        str(part.with_name(part.name + ".json")))
    total = getattr(event.document, "size", 0) or 0
    # Persist the name up front so cancel cleanup (e.g. during the
    # retry sleep, before any progress patch) can find the .part.
    ctx.store.patch_meta(ctx.job_id, name=name)

    if final.exists() and total and final.stat().st_size == total:
        # Crash after os.replace(part, final) but before finalize:
        # the complete file is stranded in staging — finalize it
        # into the library instead of marking done and abandoning it.
        renamed = await asyncio.to_thread(
            finalize_to_library, ctx, [str(final)])
        ctx.store.patch_meta(ctx.job_id, name=renamed[0] if renamed else name,
                             progress=100, done_bytes=total,
                             total_bytes=total, speed=0)
        ctx.store.set_state(ctx.job_id, "done")
        skip_msg = await ctx.reply(event, card("⚠️", "Skipped", ctx.job_id, [
            f"📄 `{md_escape(name)}`", "File already downloaded; moved to library.",
        ]))
        ctx.delete_later(skip_msg, 10)
        await asyncio.to_thread(ctx.refresh_jellyfin)
        return
    # Duplicate already in library dest (bare, Movie (Year)/, or
    # Show/Season XX/ for episodes)?
    candidates = [Path(ctx.dest) / name,
                  Path(ctx.dest) / Path(name).stem / name]
    ep = re.match(r"(.+?) - S(\d{1,2})E\d{1,3}(?:-E\d{1,3})?\.",
                  name)
    if ep:
        candidates.append(Path(ctx.dest) / ep.group(1)
                          / f"Season {int(ep.group(2)):02d}" / name)
    for existing in candidates:
        if total and existing.is_file() \
                and existing.stat().st_size == total:
            ctx.store.patch_meta(ctx.job_id, progress=100,
                                 done_bytes=total, total_bytes=total,
                                 speed=0)
            shutil.rmtree(ctx.staging_dir, ignore_errors=True)
            ctx.store.set_state(ctx.job_id, "done")
            skip_msg = await ctx.reply(event, card("⚠️", "Skipped", ctx.job_id, [
                f"📄 `{md_escape(name)}`",
                "File already exists in library with correct size.",
            ]))
            ctx.delete_later(skip_msg, 10)
            return

    # Parallel segmented download with a chunk bitmap sidecar, so
    # resume works even though segments finish out of order. Legacy
    # .part files (contiguous, no sidecar) are honoured.
    from .config import load_panel_settings
    workers = load_panel_settings(ctx.settings.data_dir)["tg_parallel"] \
        if getattr(ctx.settings, "data_dir", None) else \
        getattr(ctx.settings, "tg_parallel", 4)
    if total < 8 * 1024**2:
        workers = 1
    n_chunks = chunk_count(total) if total else 0
    sidecar = part.with_name(part.name + ".json")
    identity = _doc_identity(event.document)
    done: list[bool] = [False] * n_chunks
    if total and sidecar.exists():
        saved_done = load_sidecar_bitmap(part, sidecar, total, n_chunks,
                                         identity)
        if saved_done is not None:
            done = saved_done
        else:
            # Untrusted bitmap (missing/wrong-size .part, wrong
            # document, torn JSON): discard it and start the bitmap
            # fresh rather than skipping chunks into a holed file.
            # No legacy fallback here — a segmented .part is not a
            # trustworthy contiguous prefix.
            log.warning("Job #%s: discarding untrusted sidecar %s",
                        ctx.job_id, sidecar.name)
            sidecar.unlink(missing_ok=True)
    elif total and part.exists() and 0 < part.stat().st_size < total:
        # Legacy contiguous prefix — only when the .part is SHORTER
        # than the file. A full-size .part with no sidecar is what a
        # kill between ftruncate(total) and the first sidecar write
        # leaves behind: zero-filled, not downloaded. Honouring it
        # as a complete prefix renamed zeros to "Complete".
        legacy = min(part.stat().st_size // TG_CHUNK_SIZE, n_chunks)
        done = [i < legacy for i in range(n_chunks)]
    already = sum(chunk_bytes(i, total) for i, d in enumerate(done) if d)
    current = already

    msg = await ctx.reply(event, card(
        "▶️" if already else "⬇️", "Downloading", ctx.job_id, [
            f"📄 `{md_escape(name)}`",
            *([f"⏩ Resuming from `{human_size(already)}`"] if already else []),
            f"📂 `{Path(ctx.dest).name}`", f"🚀 Connecting ({workers} streams)...",
        ]))
    start = time.time()
    last_ui = 0.0
    last_sidecar_save = 0.0
    chunks_since_save = 0

    known_total = total  # 0 = unknown size (sequential fallback)

    def save_sidecar(force: bool = False) -> None:
        """Persist the bitmap, throttled: rewriting the full sidecar
        after every 512 KiB chunk is O(n^2) on a large file. A kill
        inside the throttle window only under-claims chunks (they
        re-download), never over-claims. Pause/cancel/error force.

        Unknown-size downloads never write a sidecar: the sequential
        fallback reassigns ``total`` to bytes-so-far, so a sidecar
        would record a partial total with an empty bitmap and be
        discarded on resume anyway. Those restart from zero (the
        .part prefix cannot be trusted without a known total)."""
        nonlocal last_sidecar_save, chunks_since_save
        if not known_total or len(done) != n_chunks:
            return
        chunks_since_save += 1
        now = time.time()
        if not force and chunks_since_save < 64 \
                and now - last_sidecar_save < 2.0:
            return
        try:
            write_sidecar_atomic(sidecar, total, done, identity)
        except OSError:
            pass
        last_sidecar_save = now
        chunks_since_save = 0

    check_disk(ctx.dest, getattr(ctx.settings, "min_free_gb", 0),
               needed_bytes=max(0, total - already))
    fd = -1
    try:
        fd = os.open(part, os.O_WRONLY | os.O_CREAT, 0o644)
        if total:
            # Sidecar BEFORE ftruncate: a kill in between must not
            # leave a full-size zero .part with no bitmap to
            # distrust it.
            save_sidecar(force=True)
            os.ftruncate(fd, total)
    except BaseException:
        if fd != -1:
            os.close(fd)
        raise

    async def progress() -> None:
        nonlocal last_ui
        now = time.time()
        if now - last_ui < ctx.settings.ui_secs:
            return
        last_ui = now
        speed = (current - already) / (now - start + 0.001)
        pct = (current / total * 100) if total else 100.0
        await ctx.edit(msg, card("⬇️", "Downloading", ctx.job_id, [
            f"📄 `{md_escape(name)}`", f"📊 `{bar(pct)}`",
            f"📈 **{pct:.1f}%** · `{human_size(current)}` / `{human_size(total)}`",
            f"⚡ `{human_size(speed)}/s`  ⏱ `{eta_str((total-current)/(speed+0.001))}`",
            f"📂 `{Path(ctx.dest).name}`",
        ]))
        ctx.store.patch_meta(ctx.job_id, name=name, progress=round(pct, 1),
                             done_bytes=current, total_bytes=total, speed=speed)

    async def segment(first: int, last: int) -> None:
        nonlocal current
        idx = first
        flood_waits = 0
        while idx < last:
            if done[idx]:
                idx += 1
                continue
            # contiguous run of missing chunks in this segment
            run_end = idx
            while run_end < last and not done[run_end]:
                run_end += 1
            offset = idx * TG_CHUNK_SIZE
            try:
                async for chunk in ctx.tg.iter_download(
                        event.document, offset=offset,
                        request_size=TG_CHUNK_SIZE, limit=run_end - idx):
                    if ctx.cancelled():
                        raise asyncio.CancelledError()
                    if ctx.paused():
                        save_sidecar(force=True)
                    while ctx.paused():
                        await asyncio.sleep(1)
                        if ctx.cancelled():
                            raise asyncio.CancelledError()
                    expect = chunk_bytes(idx, total)
                    if len(chunk) != expect:
                        raise RuntimeError(
                            f"Telegram chunk {idx}: got {len(chunk)} of "
                            f"{expect} bytes")
                    written = os.pwrite(fd, chunk, idx * TG_CHUNK_SIZE)
                    if written != expect:
                        raise RuntimeError(
                            f"Short write on chunk {idx}: {written} of "
                            f"{expect} bytes")
                    if not done[idx]:
                        done[idx] = True
                        current += expect
                    idx += 1
                    save_sidecar()
                    await progress()
                    if idx >= run_end:
                        break
            except Exception as exc:
                wait = flood_wait_seconds(exc)
                if wait is None or flood_waits >= 10:
                    raise
                # Long flood wait (> Telethon's auto-sleep threshold):
                # back off and resume this segment from the bitmap
                # instead of failing the whole job.
                flood_waits += 1
                save_sidecar(force=True)
                log.warning("Telegram flood wait %.0fs on job %s "
                            "(segment %s, wait %s/10)",
                            wait, ctx.job_id, first, flood_waits)
                deadline = wait + 1
                while deadline > 0:
                    if ctx.cancelled():
                        raise asyncio.CancelledError()
                    step = min(1.0, deadline)
                    await asyncio.sleep(step)
                    deadline -= step
                continue
            if idx < run_end:  # stream ended early; retry segment tail
                raise RuntimeError("Telegram stream ended early")

    try:
        if total:
            plan = segment_plan(total, workers)
            await _run_segments(segment, plan)
            if not all(done):
                raise RuntimeError("Download incomplete: missing chunks")
        else:  # unknown size: sequential fallback (no sidecar/resume;
            # total tracks bytes-so-far only for the final size report)
            async for chunk in ctx.tg.iter_download(
                    event.document, request_size=TG_CHUNK_SIZE):
                if ctx.cancelled():
                    raise asyncio.CancelledError()
                written = os.pwrite(fd, chunk, current)
                if written != len(chunk):
                    raise RuntimeError(
                        f"Short write: {written} of {len(chunk)} bytes")
                current += len(chunk)
                total = current
    except asyncio.CancelledError:
        os.close(fd); fd = -1
        if ctx.user_cancelled():
            _delete_partial_files([part, sidecar], str(ctx.staging_dir))
            ctx.refresh_jellyfin_after_cancel()
        else:
            save_sidecar(force=True)
        await ctx.edit(msg, card("❌", "Cancelled", ctx.job_id, [
            f"📄 `{md_escape(name)}`",
            "🧹 Partial file cleared." if ctx.user_cancelled()
            else f"⏸ Saved `{human_size(current)}` — resumes after restart.",
        ]), force=True)
        ctx.delete_later(msg, 10)
        raise
    except Exception as exc:
        os.close(fd); fd = -1
        save_sidecar(force=True)
        raise RuntimeError(f"Download stream error: {exc}") from exc
    finally:
        if fd != -1:
            os.close(fd)
    sidecar.unlink(missing_ok=True)

    actual = part.stat().st_size
    if total and actual != total:
        part.unlink()
        raise RuntimeError(
            f"Size mismatch: expected {human_size(total)}, got "
            f"{human_size(actual)}. Deleted .part — will retry."
        )
    os.replace(part, final)
    renamed = await asyncio.to_thread(
        finalize_to_library, ctx, [str(final)])
    if renamed:
        name = renamed[0]
    speed = (total - already) / (time.time() - start + 0.001)
    ctx.store.patch_meta(ctx.job_id, name=name, progress=100,
                         done_bytes=total, total_bytes=total, speed=0)
    ctx.store.set_state(ctx.job_id, "done")
    await ctx.edit(msg, card("✅", "Complete", ctx.job_id, [
        f"📄 `{md_escape(name)}`", f"📦 `{human_size(total)}`",
        f"⚡ avg `{human_size(speed)}/s`", f"📂 `{Path(ctx.dest).name}`",
    ]), force=True)
    await asyncio.to_thread(ctx.refresh_jellyfin)  # Complete card stays


DOWNLOADERS = {
    "magnet": magnet_dl,
    "torrent": torrent_dl,
    "http": http_dl,
    "gdrive": gdrive_dl,
    "file": file_dl,
}
