"""SQLite-backed persistence for jobs and their logs.

The store owns a single connection guarded by an RLock (WAL mode), so it is
safe to use from multiple worker callbacks and the MCP request handlers.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from typing import Any, Optional

from .models import (
    Job,
    JobLogRecord,
    JobState,
    WorktreeInfo,
    is_valid_transition,
    utc_now,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    task TEXT NOT NULL,
    repo_path TEXT NOT NULL,
    worker_id TEXT,
    metadata TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    started_at TEXT,
    completed_at TEXT,
    result TEXT,
    error TEXT,
    status_message TEXT
);

CREATE TABLE IF NOT EXISTS job_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    ts TEXT NOT NULL,
    level TEXT NOT NULL,
    message TEXT NOT NULL,
    FOREIGN KEY (job_id) REFERENCES jobs (job_id)
);

CREATE INDEX IF NOT EXISTS idx_job_logs_job_id ON job_logs (job_id);

CREATE TABLE IF NOT EXISTS worktrees (
    job_id TEXT PRIMARY KEY,
    repo_path TEXT NOT NULL,
    branch TEXT NOT NULL,
    path TEXT NOT NULL,
    base TEXT,
    created_at TEXT NOT NULL,
    removed_at TEXT
);
"""


class InvalidTransitionError(Exception):
    """Raised when a job state transition is not allowed."""

    def __init__(self, job_id: str, current: JobState, target: JobState) -> None:
        self.job_id = job_id
        self.current = current
        self.target = target
        super().__init__(
            f"invalid state transition for {job_id}: {current.value} -> {target.value}"
        )


class JobStore:
    """Thread-safe SQLite persistence for jobs and job logs."""

    def __init__(self, db_path: str | os.PathLike[str]) -> None:
        self._db_path = str(db_path)
        parent = os.path.dirname(self._db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        # Multiple bridge processes may share one database (e.g. a fresh
        # primary session while an earlier bridge is still alive); WAL alone
        # still fails writers immediately, so wait briefly on lock contention.
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    # ------------------------------------------------------------------ jobs

    def insert_job(self, job: Job) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO jobs (
                    job_id, state, task, repo_path, worker_id, metadata,
                    created_at, started_at, completed_at, result, error, status_message
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job.job_id,
                    job.state.value,
                    job.task,
                    job.repo_path,
                    job.worker_id,
                    json.dumps(job.metadata),
                    job.created_at,
                    job.started_at,
                    job.completed_at,
                    json.dumps(job.result) if job.result is not None else None,
                    job.error,
                    job.status_message,
                ),
            )
            self._conn.commit()

    def get_job(self, job_id: str) -> Optional[Job]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
        return self._row_to_job(row) if row is not None else None

    def list_jobs(self) -> list[Job]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs ORDER BY created_at DESC"
            ).fetchall()
        return [self._row_to_job(row) for row in rows]

    def set_state(
        self,
        job_id: str,
        target: JobState,
        *,
        worker_id: Optional[str] = None,
        started_at: Optional[str] = None,
        completed_at: Optional[str] = None,
        error: Optional[str] = None,
        status_message: Optional[str] = None,
    ) -> Job:
        """Atomically transition a job to ``target``, validating the edge.

        Raises :class:`InvalidTransitionError` if the edge is illegal and
        ``KeyError`` if the job does not exist.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"unknown job: {job_id}")
            current = JobState(row["state"])
            if not is_valid_transition(current, target):
                raise InvalidTransitionError(job_id, current, target)

            sets = ["state = ?"]
            params: list[Any] = [target.value]
            if worker_id is not None:
                sets.append("worker_id = ?")
                params.append(worker_id)
            if started_at is not None:
                sets.append("started_at = ?")
                params.append(started_at)
            if completed_at is not None:
                sets.append("completed_at = ?")
                params.append(completed_at)
            if error is not None:
                sets.append("error = ?")
                params.append(error)
            if status_message is not None:
                sets.append("status_message = ?")
                params.append(status_message)
            params.append(job_id)
            self._conn.execute(
                f"UPDATE jobs SET {', '.join(sets)} WHERE job_id = ?", params
            )
            self._conn.commit()
            updated = self._conn.execute(
                "SELECT * FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            return self._row_to_job(updated)  # type: ignore[arg-type]

    def update_status(self, job_id: str, status_message: str) -> None:
        """Update only the human-readable status message (no state change)."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE jobs SET status_message = ? WHERE job_id = ?",
                (status_message, job_id),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                raise KeyError(f"unknown job: {job_id}")

    def set_result(self, job_id: str, result: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE jobs SET result = ? WHERE job_id = ?",
                (json.dumps(result), job_id),
            )
            self._conn.commit()

    def delete_job(self, job_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM jobs WHERE job_id = ?", (job_id,))
            self._conn.execute("DELETE FROM job_logs WHERE job_id = ?", (job_id,))
            self._conn.commit()
            return cur.rowcount > 0

    # ------------------------------------------------------------------ logs

    def append_log(self, job_id: str, level: str, message: str, ts: Optional[str] = None) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO job_logs (job_id, ts, level, message) VALUES (?, ?, ?, ?)",
                (job_id, ts or utc_now(), level, message),
            )
            self._conn.commit()
            return int(cur.lastrowid)  # type: ignore[arg-type]

    def get_logs(self, job_id: str, limit: int = 200) -> list[JobLogRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM job_logs WHERE job_id = ? ORDER BY id ASC LIMIT ?",
                (job_id, limit),
            ).fetchall()
        return [
            JobLogRecord(
                id=row["id"],
                job_id=row["job_id"],
                ts=row["ts"],
                level=row["level"],
                message=row["message"],
            )
            for row in rows
        ]

    # ---------------------------------------------------------- worktrees

    def insert_worktree(self, info: WorktreeInfo) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO worktrees (
                    job_id, repo_path, branch, path, base, created_at, removed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    info.job_id,
                    info.repo_path,
                    info.branch,
                    info.path,
                    info.base,
                    info.created_at,
                    info.removed_at,
                ),
            )
            self._conn.commit()

    def get_worktree(self, job_id: str) -> Optional[WorktreeInfo]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM worktrees WHERE job_id = ?", (job_id,)
            ).fetchone()
        return self._row_to_worktree(row) if row is not None else None

    def list_worktrees(self, include_removed: bool = False) -> list[WorktreeInfo]:
        query = "SELECT * FROM worktrees"
        if not include_removed:
            query += " WHERE removed_at IS NULL"
        query += " ORDER BY created_at DESC"
        with self._lock:
            rows = self._conn.execute(query).fetchall()
        return [self._row_to_worktree(row) for row in rows]

    def mark_worktree_removed(self, job_id: str) -> None:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE worktrees SET removed_at = ? WHERE job_id = ?",
                (utc_now(), job_id),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                raise KeyError(f"unknown worktree: {job_id}")

    # ------------------------------------------------------------- internals

    @staticmethod
    def _row_to_worktree(row: sqlite3.Row) -> WorktreeInfo:
        return WorktreeInfo(
            job_id=row["job_id"],
            repo_path=row["repo_path"],
            branch=row["branch"],
            path=row["path"],
            base=row["base"],
            created_at=row["created_at"],
            removed_at=row["removed_at"],
        )

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> Job:
        return Job(
            job_id=row["job_id"],
            state=JobState(row["state"]),
            task=row["task"],
            repo_path=row["repo_path"],
            worker_id=row["worker_id"],
            metadata=json.loads(row["metadata"] or "{}"),
            created_at=row["created_at"],
            started_at=row["started_at"],
            completed_at=row["completed_at"],
            result=json.loads(row["result"]) if row["result"] else None,
            error=row["error"],
            status_message=row["status_message"],
        )

    def close(self) -> None:
        with self._lock:
            self._conn.close()