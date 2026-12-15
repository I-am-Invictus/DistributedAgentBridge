"""Adapter interface for worker execution backends.

A worker adapter knows how to run (or reach) a coding agent on a machine.
Phase 1 ships the mock adapter only; real adapters (e.g. OpenCode on a
remote host) implement the same contract without touching core logic.

Phase 4B replaces the old destructive ``reconcile`` (abort orphaned
sessions, fail their jobs) with :meth:`WorkerAdapter.recover_jobs`:
adapters that can observe worker-side state *classify* each interrupted job
(collect a settled result, reattach to a live session, or declare the state
undeterminable) instead of destroying recoverable work.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

from ..models import Job


class WorkerUnavailableError(Exception):
    """Raised when a worker cannot accept a job right now."""

    def __init__(self, worker_id: str, reason: str = "unavailable") -> None:
        self.worker_id = worker_id
        self.reason = reason
        super().__init__(f"worker {worker_id!r} unavailable: {reason}")


class WorkerProgressStalledError(Exception):
    """Raised when a reachable worker stops showing meaningful progress."""

    def __init__(self, worker_id: str, session_id: str, seconds: float) -> None:
        self.worker_id = worker_id
        self.session_id = session_id
        self.seconds = float(seconds)
        super().__init__(
            f"worker {worker_id!r} session {session_id} made no progress "
            f"(meaningful progress absent) for {seconds:.0f}s"
        )


class WorkerExecutionBudgetExceededError(Exception):
    """Raised when an assignment exceeds its bounded wall-clock budget."""

    def __init__(self, worker_id: str, session_id: str, seconds: float) -> None:
        self.worker_id = worker_id
        self.session_id = session_id
        self.seconds = float(seconds)
        super().__init__(
            f"worker {worker_id!r} session {session_id} exceeded execution "
            f"budget of {seconds:.0f}s"
        )


@dataclass
class RecoveryReport:
    """Outcome of one :meth:`WorkerAdapter.recover_jobs` call.

    ``resolved`` lists every job the adapter took responsibility for — the
    service must then fall back to legacy crash recovery only for jobs it
    did *not* resolve. ``collected``/``reattached``/``pending``/``cancelled``
    describe what happened to each resolved job; ``reasons`` explains
    pending/cancelled decisions for logs and events.
    """

    resolved: set[str] = field(default_factory=set)
    collected: list[str] = field(default_factory=list)
    reattached: list[str] = field(default_factory=list)
    pending: list[str] = field(default_factory=list)
    cancelled: list[str] = field(default_factory=list)
    reasons: dict[str, str] = field(default_factory=dict)


class WorkerAdapter(ABC):
    """Contract every worker execution backend must implement."""

    #: Stable identifier matching ``WorkerConfig.worker_id``.
    worker_id: str

    #: True when the adapter can classify interrupted jobs from
    #: worker-side evidence (collect/reattach recovery, Phase 4B). Adapters
    #: that cannot (e.g. the in-process mock) leave ``recover_jobs``
    #: unresolved so legacy crash recovery applies to their jobs.
    supports_recovery: bool = False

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

    async def recover_jobs(self, jobs: Sequence[Job]) -> RecoveryReport:
        """Classify and recover non-terminal jobs after a bridge restart.

        Called at startup for jobs that were still active when the process
        died. Adapters with persistent worker-side state (e.g. OpenCode
        sessions) *collect* results from settled sessions, *reattach* to
        still-running ones, and mark undeterminable jobs pending for bounded
        retries — they must not abort recoverable work or fail jobs solely
        because their original watcher is gone (Phase 4B).

        Jobs left out of ``report.resolved`` fall back to legacy crash
        recovery in the service. The default implementation resolves
        nothing, preserving legacy behavior for stateless adapters.
        """
        return RecoveryReport()
