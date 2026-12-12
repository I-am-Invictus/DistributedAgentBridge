"""Adapter interface for worker execution backends.

A worker adapter knows how to run (or reach) a coding agent on a machine.
Phase 1 ships the mock adapter only; real adapters (e.g. OpenCode on a
remote host) implement the same contract without touching core logic.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Optional

from ..models import Job


class WorkerUnavailableError(Exception):
    """Raised when a worker cannot accept a job right now."""

    def __init__(self, worker_id: str, reason: str = "unavailable") -> None:
        self.worker_id = worker_id
        self.reason = reason
        super().__init__(f"worker {worker_id!r} unavailable: {reason}")


class WorkerAdapter(ABC):
    """Contract every worker execution backend must implement."""

    #: Stable identifier matching ``WorkerConfig.worker_id``.
    worker_id: str

    @abstractmethod
    def is_available(self) -> bool:
        """True if this worker can currently accept jobs."""

    @abstractmethod
    async def submit(self, job: Job) -> None:
        """Begin executing ``job``. Must return immediately after kickoff;
        the job's lifetime is independent of this call.

        Raises :class:`WorkerUnavailableError` if the job cannot be started.
        """

    @abstractmethod
    async def status(self, job_id: str) -> dict[str, Any]:
        """Adapter-side status for a job (may be empty for mock workers)."""

    @abstractmethod
    async def get_result(self, job_id: str) -> Optional[dict[str, Any]]:
        """Adapter-side result for a job, if available."""

    @abstractmethod
    async def cancel(self, job_id: str) -> bool:
        """Request cancellation of a running job.

        Returns True if cancellation was initiated/confirmed.
        """

    @abstractmethod
    async def shutdown(self) -> None:
        """Release resources; running jobs are abandoned (persistence is the
        source of truth, not in-memory state)."""

    async def reconcile(self, job_ids: set[str]) -> int:
        """Abort orphaned worker-side work for jobs in ``job_ids``.

        Called at bridge startup for jobs that were still active when the
        process died. Returns the number of orphaned sessions/work items
        stopped. The default implementation does nothing; adapters with
        persistent worker-side state (e.g. OpenCode sessions) override it.
        """
        return 0