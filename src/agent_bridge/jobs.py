"""Job lifecycle management on top of :class:`~agent_bridge.storage.JobStore`.

The manager is the only component allowed to change job state. It validates
transitions via the store, assigns identifiers, and applies crash-recovery
semantics on startup.
"""

from __future__ import annotations

import uuid
from typing import Any, Optional

from .models import (
    ERROR_CLASS_INFRASTRUCTURE,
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
        # Phase 4A §8.2: the event log records the job's origin too, so a
        # consumer streaming from cursor 0 sees every job that ever existed.
        self._store.append_event(
            kind="job.created",
            entity_type="job",
            entity_id=job_id,
            payload={"worker_id": worker_id},
        )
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
    #
    # Every transition emits its event-log row in the *same transaction* as
    # the state change (Phase 4A §8.2): a committed transition always has
    # its event, and a rejected transition (invalid edge) can never leave one
    # behind.

    def assign_worker(self, job_id: str, worker_id: str) -> Job:
        """QUEUED -> ASSIGNED."""
        return self._store.set_state(
            job_id,
            JobState.ASSIGNED,
            worker_id=worker_id,
            status_message=f"assigned to worker {worker_id}",
            event=("job.assigned", job_id, {"worker_id": worker_id}),
        )

    def mark_running(self, job_id: str) -> Job:
        """ASSIGNED -> RUNNING."""
        return self._store.set_state(
            job_id,
            JobState.RUNNING,
            started_at=utc_now(),
            status_message="running",
            event=("job.running", job_id, {}),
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
            event=("job.completed", job_id, {}),
        )
        self._store.set_result(job_id, result_dict)
        self.append_log(job_id, "INFO", "job completed")
        return self.get_job(job_id)

    def fail_job(
        self,
        job_id: str,
        error: str,
        error_class: Optional[str] = None,
    ) -> Job:
        """QUEUED/ASSIGNED/RUNNING/CANCEL_REQUESTED -> FAILED.

        ``error_class`` records the deterministic failure classification
        (Phase 4A §11.4); ``None`` leaves the record unclassified (paths
        predating Phase 4B and callers that do not classify).
        """
        job = self._store.set_state(
            job_id,
            JobState.FAILED,
            completed_at=utc_now(),
            error=error,
            status_message="failed",
            error_class=error_class,
            event=(
                "job.failed",
                job_id,
                {"error_class": error_class} if error_class else {},
            ),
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
                event=("job.cancel_requested", job_id, {}),
            )
            self.append_log(job_id, "INFO", "cancel requested for running job")
            return (True, updated)
        # QUEUED or CANCEL_REQUESTED -> CANCELLED immediately
        updated = self._store.set_state(
            job_id,
            JobState.CANCELLED,
            completed_at=utc_now(),
            status_message="cancelled",
            event=("job.cancelled", job_id, {"immediate": True}),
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
            event=("job.cancelled", job_id, {"confirmed": True}),
        )

    # ------------------------------------------------------------- recovery

    def recover_interrupted(
        self, job_ids: Optional[set[str]] = None
    ) -> dict[str, int]:
        """Apply crash-recovery semantics after a server restart.

        - RUNNING -> FAILED ("interrupted by server restart; work lost"),
          classified ``infrastructure``.
        - ASSIGNED -> QUEUED (eligible for re-dispatch).

        ``job_ids`` scopes recovery to a subset (Phase 4B: the service calls
        it only for jobs whose adapter could not classify them — adapters
        with collect-or-reattach recovery handle their own jobs). When
        ``None``, every job is considered (legacy behavior).

        Returns counts keyed by outcome.
        """
        recovered = {"requeued": 0, "failed": 0}
        for job in self._store.list_jobs():
            if job_ids is not None and job.job_id not in job_ids:
                continue
            if job.state is JobState.RUNNING:
                self._store.set_state(
                    job.job_id,
                    JobState.FAILED,
                    completed_at=utc_now(),
                    error=(
                        "interrupted by server restart; work lost, "
                        "re-submit the task"
                    ),
                    status_message="failed",
                    error_class=ERROR_CLASS_INFRASTRUCTURE,
                    event=(
                        "job.failed",
                        job.job_id,
                        {"error_class": ERROR_CLASS_INFRASTRUCTURE,
                         "recovery": "restart"},
                    ),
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
                    event=("job.requeued", job.job_id, {"recovery": "restart"}),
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