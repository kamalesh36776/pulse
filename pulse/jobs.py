"""SQLite job store — schema-compatible with the original ``jobs.db``.

Original schema (kept exactly, so history carries over)::

    jobs(id INTEGER PRIMARY KEY AUTOINCREMENT,
         type TEXT, state TEXT, dest TEXT, meta TEXT)  -- meta is JSON

States: pending -> running -> done | failed | cancelled,
plus ``cancel-requested`` written by the web panel for the bot to observe.
On startup, ``running`` jobs are reset to ``pending`` and re-queued
(aria2 GIDs / .part files make them resume rather than restart).
"""

from __future__ import annotations

import json
import os
import logging
import sqlite3
import threading
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

ACTIVE_STATES = ("pending", "running", "cancel-requested")


def _json_default(value: Any) -> str:
    """Stringify path-like values (aria2p returns PosixPath file paths,
    which crashed progress patch_meta with a JSON TypeError and failed
    live magnet jobs). Other types still raise, so real bugs surface."""
    if isinstance(value, (os.PathLike, Path)):
        return os.fspath(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _dumps(obj: Any, **kw: Any) -> str:
    return json.dumps(obj, default=_json_default, **kw)


def job_identity(meta: dict[str, Any]) -> str:
    """Stable identity so the same magnet/url/file isn't queued twice."""
    kind = meta.get("type")
    if kind in ("file", "torrent"):
        return f"{kind}:{meta.get('chat_id')}:{meta.get('msg_id')}"
    if kind in ("magnet", "http", "gdrive"):
        return f"{kind}:{meta.get('url')}"
    return _dumps(meta, sort_keys=True)


class JobStore:
    """Thread-safe wrapper around the jobs table."""

    def __init__(self, db_path: str | Path) -> None:
        self._path = str(db_path)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(self._path, check_same_thread=False, timeout=30)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.execute("PRAGMA busy_timeout=30000")
        self._db.execute(
            """CREATE TABLE IF NOT EXISTS jobs(
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   type TEXT, state TEXT, dest TEXT, meta TEXT)"""
        )
        self._db.execute(
            "CREATE INDEX IF NOT EXISTS idx_jobs_state ON jobs(state)"
        )
        self._db.commit()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # -- recovery ------------------------------------------------------
    def recover_running(self) -> int:
        """Recover jobs interrupted during a process restart.

        Running jobs are re-queued. A cancel requested before shutdown is
        finalized instead of being re-queued or left permanently stuck.
        """
        with self._lock:
            running = self._db.execute(
                "UPDATE jobs SET state='pending' WHERE state='running'"
            )
            cancelled = self._db.execute(
                "UPDATE jobs SET state='cancelled' WHERE state='cancel-requested'"
            )
            self._db.commit()
            return running.rowcount + cancelled.rowcount

    # -- writes --------------------------------------------------------
    def enqueue(self, meta: dict[str, Any], dest: str) -> int | None:
        """Insert a pending job unless an identical active one exists.

        Returns the new job id, or None when it is a duplicate.
        """
        ident = job_identity(meta)
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                for row_id, raw_meta in self._db.execute(
                    "SELECT id, meta FROM jobs "
                    "WHERE state IN ('pending','running','cancel-requested')"
                ):
                    try:
                        existing = json.loads(raw_meta) if raw_meta else {}
                    except (TypeError, json.JSONDecodeError):
                        continue
                    if isinstance(existing, dict) and job_identity(existing) == ident:
                        self._db.commit()
                        log.info("Duplicate job ignored (matches #%s)", row_id)
                        return None
                cur = self._db.execute(
                    "INSERT INTO jobs(type,state,dest,meta) VALUES(?,?,?,?)",
                    (meta["type"], "pending", dest, _dumps(meta, sort_keys=True)),
                )
                self._db.commit()
                return int(cur.lastrowid)
            except Exception:
                self._db.rollback()
                raise

    def start_pending(self, job_id: int, meta: dict[str, Any]) -> bool:
        """Atomically claim a pending job, leaving cancellation requests intact.

        The in-memory ``meta`` may be stale (queued before a panel
        pause/resume landed in the DB), so DB meta is merged under it
        and a persisted ``paused`` flag always wins — otherwise a
        panel pause of a pending job was silently lost on start.
        """
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                row = self._db.execute(
                    "SELECT meta FROM jobs WHERE id=? AND state='pending'",
                    (job_id,),
                ).fetchone()
                if row is None:
                    self._db.rollback()
                    return False
                try:
                    db_meta = json.loads(row[0]) if row[0] else {}
                except (TypeError, json.JSONDecodeError):
                    db_meta = {}
                if not isinstance(db_meta, dict):
                    db_meta = {}
                merged = {**db_meta, **meta}
                if "paused" in db_meta:
                    merged["paused"] = db_meta["paused"]
                cur = self._db.execute(
                    "UPDATE jobs SET state='running', meta=? "
                    "WHERE id=? AND state='pending'",
                    (_dumps(merged), job_id),
                )
                self._db.commit()
                return cur.rowcount == 1
            except Exception:
                self._db.rollback()
                raise

    def set_state(self, job_id: int, state: str, meta: dict[str, Any] | None = None) -> None:
        with self._lock:
            if meta is not None:
                self._db.execute(
                    "UPDATE jobs SET state=?, meta=? WHERE id=?",
                    (state, _dumps(meta), job_id),
                )
            else:
                self._db.execute(
                    "UPDATE jobs SET state=? WHERE id=?", (state, job_id)
                )
            self._db.commit()

    def patch_meta(self, job_id: int, **fields: Any) -> dict[str, Any]:
        """Merge fields into a job's meta JSON (progress reporting).

        BEGIN IMMEDIATE makes the read-modify-write atomic across
        processes: the bot (progress/gid) and the web panel (paused)
        hold separate JobStore instances, so the per-instance lock
        alone let an interleaved patch silently revert the other's
        fields (e.g. a panel pause undone by a progress patch).
        """
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                row = self._db.execute(
                    "SELECT meta FROM jobs WHERE id=?", (job_id,)
                ).fetchone()
                meta: dict[str, Any] = {}
                if row and row[0]:
                    try:
                        parsed = json.loads(row[0])
                        if isinstance(parsed, dict):
                            meta = parsed
                    except json.JSONDecodeError:
                        log.warning("Job #%s has corrupt meta; resetting it", job_id)
                meta.update(fields)
                self._db.execute(
                    "UPDATE jobs SET meta=? WHERE id=?",
                    (_dumps(meta), job_id),
                )
                self._db.commit()
                return meta
            except Exception:
                self._db.rollback()
                raise

    def request_cancel(self, job_id: int) -> dict[str, Any] | None:
        """Mark an active job cancel-requested. Returns its meta, or None
        when the job does not exist / is already finished."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                row = self._db.execute(
                    "SELECT state, meta FROM jobs WHERE id=?", (job_id,)
                ).fetchone()
                if not row or row[0] not in ACTIVE_STATES:
                    self._db.rollback()
                    return None
                new_state = "cancelled" if row[0] == "pending" else "cancel-requested"
                self._db.execute(
                    "UPDATE jobs SET state=? WHERE id=?", (new_state, job_id)
                )
                self._db.commit()
            except Exception:
                self._db.rollback()
                raise
        try:
            meta = json.loads(row[1]) if row[1] else {}
        except json.JSONDecodeError:
            meta = {}
        return meta if isinstance(meta, dict) else {}

    def retry_job(self, job_id: int) -> bool:
        """Reset a failed/cancelled job to pending (panel Retry).

        Clears the paused flag and stale progress so it actually
        runs; gid/qbit_hash stay, so engines re-attach/resume when
        the transfer still exists and re-add when it does not.
        """
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                row = self._db.execute(
                    "SELECT state, meta FROM jobs WHERE id=?", (job_id,)
                ).fetchone()
                if not row or row[0] not in ("failed", "cancelled"):
                    self._db.rollback()
                    return False
                try:
                    meta = json.loads(row[1]) if row[1] else {}
                except (TypeError, json.JSONDecodeError):
                    meta = {}
                if not isinstance(meta, dict):
                    meta = {}
                meta.update(paused=False, progress=0, speed=0)
                cur = self._db.execute(
                    "UPDATE jobs SET state='pending', meta=? "
                    "WHERE id=? AND state IN ('failed','cancelled')",
                    (_dumps(meta), job_id),
                )
                self._db.commit()
                return cur.rowcount == 1
            except Exception:
                self._db.rollback()
                raise

    def clear_finished(self) -> int:
        """Delete all done/failed/cancelled job rows."""
        with self._lock:
            cur = self._db.execute(
                "DELETE FROM jobs "
                "WHERE state IN ('done','failed','cancelled')")
            self._db.commit()
            return cur.rowcount

    def prune_old(self, keep: int = 500) -> int:
        """Keep at most ``keep`` finished rows (newest) so jobs.db
        stays compact. Active rows are never pruned."""
        keep = max(0, int(keep))
        with self._lock:
            cur = self._db.execute(
                "DELETE FROM jobs "
                "WHERE state IN ('done','failed','cancelled') "
                "AND id NOT IN ("
                "  SELECT id FROM jobs "
                "  WHERE state IN ('done','failed','cancelled') "
                "  ORDER BY id DESC LIMIT ?)",
                (keep,),
            )
            self._db.commit()
            return cur.rowcount

    def finalize_cancel_requests(self, exclude_ids: set[int] | None = None) -> int:
        """Finalize orphaned cancellation requests without touching active jobs."""
        ids = sorted(exclude_ids or ())
        with self._lock:
            # Cheap SELECT gate: the worker calls this every loop
            # iteration, and an UPDATE+commit with nothing to do is
            # a pointless WAL write every second.
            if ids:
                placeholders = ",".join("?" for _ in ids)
                pending = self._db.execute(
                    f"SELECT 1 FROM jobs WHERE state='cancel-requested' "
                    f"AND id NOT IN ({placeholders}) LIMIT 1", ids,
                ).fetchone()
            else:
                pending = self._db.execute(
                    "SELECT 1 FROM jobs WHERE state='cancel-requested' "
                    "LIMIT 1").fetchone()
            if not pending:
                return 0
            if ids:
                placeholders = ",".join("?" for _ in ids)
                cur = self._db.execute(
                    f"UPDATE jobs SET state='cancelled' "
                    f"WHERE state='cancel-requested' AND id NOT IN ({placeholders})",
                    ids,
                )
            else:
                cur = self._db.execute(
                    "UPDATE jobs SET state='cancelled' WHERE state='cancel-requested'"
                )
            self._db.commit()
            return cur.rowcount

    # -- reads ---------------------------------------------------------
    def get_state(self, job_id: int) -> str | None:
        with self._lock:
            row = self._db.execute(
                "SELECT state FROM jobs WHERE id=?", (job_id,)
            ).fetchone()
            return row[0] if row else None

    def get(self, job_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute(
                "SELECT id,type,state,dest,meta FROM jobs WHERE id=?",
                (job_id,)).fetchone()
        if not row:
            return None
        try:
            meta = json.loads(row[4]) if row[4] else {}
        except (TypeError, json.JSONDecodeError):
            meta = {}
        return {"id": row[0], "type": row[1], "state": row[2],
                "dest": row[3], "meta": meta if isinstance(meta, dict) else {}}

    def pending(self) -> list[dict[str, Any]]:
        """All pending jobs, oldest first, corrupt rows skipped."""
        with self._lock:
            raw = list(self._db.execute(
                "SELECT id,type,dest,meta FROM jobs WHERE state='pending' ORDER BY id"
            ))
        jobs = []
        for job_id, kind, dest, raw_meta in raw:
            try:
                meta = json.loads(raw_meta) if raw_meta else {}
            except (TypeError, json.JSONDecodeError):
                log.warning("Skipping corrupt job row id=%s", job_id)
                continue
            if isinstance(meta, dict):
                jobs.append({"id": job_id, "type": kind, "dest": dest, "meta": meta})
        return jobs

    def recent(self, limit: int = 80) -> list[dict[str, Any]]:
        """Newest jobs first, shaped for the web panel."""
        with self._lock:
            rows = self._db.execute(
                "SELECT id,type,state,dest,meta FROM jobs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        out = []
        for job_id, kind, state, dest, raw_meta in rows:
            try:
                meta = json.loads(raw_meta) if raw_meta else {}
            except json.JSONDecodeError:
                meta = {}
            if not isinstance(meta, dict):
                meta = {}
            out.append({
                "id": job_id, "type": kind, "state": state, "dest": dest,
                "name": meta.get("name") or meta.get("url") or kind,
                "gid": meta.get("gid"),
                "qbit_hash": meta.get("qbit_hash"),
                "progress": meta.get("progress", 0),
                "done_bytes": meta.get("done_bytes", 0),
                "total_bytes": meta.get("total_bytes", 0),
                "speed": meta.get("speed", 0),
                "paused": bool(meta.get("paused")),
            })
        return out

    def done_count(self) -> int:
        with self._lock:
            return int(self._db.execute(
                "SELECT COUNT(*) FROM jobs WHERE state='done'"
            ).fetchone()[0])
