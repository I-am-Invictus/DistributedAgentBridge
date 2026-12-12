"""Job lifecycle management on top of :class:`~agent_bridge.storage.JobStore`.

The manager is the only component allowed to change job state. It validates
transitions via the store, assigns identifiers, and applies crash-recovery
semantics on startup.
"""

from __future__ import annotations

import uuid
from typing import Any, Optional

from .models import (
    TERMINAL_STATES,
    Job,
    JobLogRecord,
    JobResult,
    JobState,
    utc_now,
)
from .storage import JobStore


class JobNotFoundError(KeyError):
    """Raised when a job id does not exist."""

    def __init__(self, job_id: str) -> None:
        self.job_id = job_id
        super().__init__(f"unknown job: {job_id}")


class JobManager:
    """Creates jobs, drives their state machine, and records logs."""

    def __init__(self, store: JobStore) -> None:
        self._store = store

    @property
    def store(self) -> JobStore:
        return self._store

    # ------------------------------------------------------------- creation

    def create_job(
        self,
        task: str,
        repo_path: str,
        worker_id: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> Job:
        job_id = f"job-{uuid.uuid4().hex[:12]}"
        job = Job(
            job_id=job_id,
            state=JobState.QUEUED,
            task=task,
            repo_path=repo_path,
            worker_id=worker_id,
            metadata=dict(metadata or {}),
        )
        self._store.insert_job(job)
        self.append_log(
            job_id,
            "INFO",
            f"job created (worker_id={worker_id!r})"
            if worker_id
            else "job created (unassigned)",
        )
        return job

    def get_job(self, job_id: str) -> Job:
        job = self._store.get_job(job_id)
        if job is None:
            raise JobNotFoundError(job_id)
        return job

    def list_jobs(self) -> list[Job]:
        return self._store.list_jobs()

    # ---------------------------------------------------------- transitions

    def assign_worker(self, job_id: str, worker_id: str) -> Job:
        """QUEUED -> ASSIGNED."""
        return self._store.set_state(
            job_id,
            JobState.ASSIGNED,
            worker_id=worker_id,
            status_message=f"assigned to worker {worker_id}",
        )

    def mark_running(self, job_id: str) -> Job:
        """ASSIGNED -> RUNNING."""
        return self._store.set_state(
            job_id,
            JobState.RUNNING,
            started_at=utc_now(),
            status_message="running",
        )

    def complete_job(
        self,
        job_id: str,
        result: JobResult | dict[str, Any],
    ) -> Job:
        """RUNNING -> COMPLETED (or CANCEL_REQUESTED -> COMPLETED)."""
        if isinstance(result, JobResult):
            result_dict = result.model_dump(mode="json")
        else:
            result_dict = dict(result)
        job = self._store.set_state(
            job_id,
            JobState.COMPLETED,
            completed_at=utc_now(),
            status_message="completed",
        )
        self._store.set_result(job_id, result_dict)
        self.append_log(job_id, "INFO", "job completed")
        return self.get_job(job_id)

    def fail_job(self, job_id: str, error: str) -> Job:
        """QUEUED/ASSIGNED/RUNNING/CANCEL_REQUESTED -> FAILED."""
        job = self._store.set_state(
            job_id,
            JobState.FAILED,
            completed_at=utc_now(),
            error=error,
            status_message="failed",
        )
        self.append_log(job_id, "ERROR", f"job failed: {error}")
        return job

    def request_cancel(self, job_id: str) -> tuple[bool, Job]:
        """Ask for cancellation.

        Returns ``(accepted, job)``. Queued/assigned jobs are cancelled
        immediately; running jobs move to CANCEL_REQUESTED and the worker
        is expected to move them to CANCELLED. Cancelling a terminal job is
        a no-op that reports ``accepted=False``.
        """
        job = self.get_job(job_id)
        current = job.state

        if current in TERMINAL_STATES:
            return (
                False,
                job,
            )
        if current is JobState.RUNNING:
            updated = self._store.set_state(
                job_id,
                JobState.CANCEL_REQUESTED,
                status_message="cancel requested",
            )
            self.append_log(job_id, "INFO", "cancel requested for running job")
            return (True, updated)
        # QUEUED or CANCEL_REQUESTED -> CANCELLED immediately
        updated = self._store.set_state(
            job_id,
            JobState.CANCELLED,
            completed_at=utc_now(),
            status_message="cancelled",
        )
        self.append_log(job_id, "INFO", "job cancelled before execution")
        return (True, updated)

    def confirm_cancel(self, job_id: str) -> Job:
        """Worker-side confirmation: CANCEL_REQUESTED -> CANCELLED."""
        return self._store.set_state(
            job_id,
            JobState.CANCELLED,
            completed_at=utc_now(),
            status_message="cancelled",
        )

    # ------------------------------------------------------------- recovery

    def recover_interrupted(self) -> dict[str, int]:
        """Apply crash-recovery semantics after a server restart.

        - RUNNING -> FAILED ("interrupted by server restart; work lost")
        - ASSIGNED -> QUEUED (eligible for re-dispatch)

        Returns counts keyed by outcome.
        """
        recovered = {"requeued": 0, "failed": 0}
        for job in self._store.list_jobs():
            if job.state is JobState.RUNNING:
                self._store.set_state(
                    job.job_id,
                    JobState.FAILED,
                    completed_at=utc_now(),
                    error="interrupted by server restart; work lost, re-submit the task",
                    status_message="failed",
                )
                self.append_log(
                    job.job_id,
                    "ERROR",
                    "recovery: job was RUNNING at restart; marked FAILED (work lost)",
                )
                recovered["failed"] += 1
            elif job.state is JobState.ASSIGNED:
                self._store.set_state(
                    job.job_id,
                    JobState.QUEUED,
                    status_message="requeued after server restart",
                )
                self.append_log(
                    job.job_id,
                    "INFO",
                    "recovery: job was ASSIGNED at restart; requeued for dispatch",
                )
                recovered["requeued"] += 1
        return recovered

    def update_status(self, job_id: str, status_message: str) -> None:
        """Set a status message without changing job state."""
        self.get_job(job_id)
        self._store.update_status(job_id, status_message)

    # ----------------------------------------------------------------- logs

    def append_log(self, job_id: str, level: str, message: str) -> int:
        return self._store.append_log(job_id, level, message)

    def get_logs(self, job_id: str, limit: int = 200) -> list[JobLogRecord]:
        self.get_job(job_id)
        return self._store.get_logs(job_id, limit=limit)