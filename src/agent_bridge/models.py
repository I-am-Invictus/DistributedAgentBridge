"""Domain models shared across the bridge: job state machine, job records,
worker configuration, and MCP response schemas.

All timestamps are ISO 8601 strings in UTC (``2024-05-01T12:34:56.789012+00:00``).
"""

from __future__ import annotations

import enum
from datetime import datetime, timezone
from typing import Any, Optional

from pydantic import BaseModel, Field


def utc_now() -> str:
    """Current UTC time as an ISO 8601 string."""
    return datetime.now(timezone.utc).isoformat()


class JobState(str, enum.Enum):
    """Lifecycle states of a delegated job."""

    QUEUED = "QUEUED"
    ASSIGNED = "ASSIGNED"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCEL_REQUESTED = "CANCEL_REQUESTED"
    CANCELLED = "CANCELLED"


TERMINAL_STATES: frozenset[JobState] = frozenset(
    {JobState.COMPLETED, JobState.FAILED, JobState.CANCELLED}
)

#: Legal state transitions. Terminal states have no outgoing edges.
ALLOWED_TRANSITIONS: dict[JobState, frozenset[JobState]] = {
    JobState.QUEUED: frozenset(
        {JobState.ASSIGNED, JobState.FAILED, JobState.CANCELLED}
    ),
    #: ASSIGNED -> QUEUED exists solely for crash recovery: a job assigned but
    #: never started is returned to the queue so it can be re-dispatched.
    JobState.ASSIGNED: frozenset(
        {JobState.QUEUED, JobState.RUNNING, JobState.FAILED, JobState.CANCELLED}
    ),
    JobState.RUNNING: frozenset(
        {JobState.COMPLETED, JobState.FAILED, JobState.CANCEL_REQUESTED}
    ),
    JobState.CANCEL_REQUESTED: frozenset(
        {JobState.CANCELLED, JobState.COMPLETED, JobState.FAILED}
    ),
    JobState.COMPLETED: frozenset(),
    JobState.FAILED: frozenset(),
    JobState.CANCELLED: frozenset(),
}


def is_valid_transition(current: JobState, target: JobState) -> bool:
    """True if ``current -> target`` is a legal transition."""
    return target in ALLOWED_TRANSITIONS[current]


class Job(BaseModel):
    """A single delegated task and its execution metadata."""

    job_id: str
    state: JobState = JobState.QUEUED
    task: str
    repo_path: str
    worker_id: Optional[str] = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=utc_now)
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    result: Optional[dict[str, Any]] = None
    error: Optional[str] = None
    status_message: Optional[str] = None


class TestResult(BaseModel):
    name: str
    passed: bool
    duration_seconds: Optional[float] = None
    message: Optional[str] = None


class JobResult(BaseModel):
    """Outcome of a successfully (or unsuccessfully) finished job.

    Kept compact by design: verbose raw logs live in the job log store and
    are fetched separately.
    """

    summary: str
    files_changed: list[str] = Field(default_factory=list)
    tests_executed: int = 0
    test_results: list[TestResult] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    log_ref: str
    duration_seconds: Optional[float] = None


class WorkerConfig(BaseModel):
    """Static configuration for a worker agent, loaded from YAML."""

    worker_id: str
    machine: str
    worker_type: str = "remote-model"
    model: Optional[str] = None
    #: Opaque model-inference endpoint metadata (e.g. a llama-swap URL). The
    #: core never dereferences this; adapters may use it to reach the model.
    #: Inference endpoints are separate from the agent execution environment.
    inference_endpoint: Optional[str] = None
    adapter: str = "mock"
    available: bool = True
    metadata: dict[str, Any] = Field(default_factory=dict)


class WorkerStatus(BaseModel):
    """Runtime status of a configured worker."""

    worker_id: str
    available: bool
    active_jobs: int = 0
    message: Optional[str] = None


class WorkerListResponse(BaseModel):
    workers: list[WorkerStatus]
    count: int


class JobStartedResponse(BaseModel):
    job_id: str
    state: JobState
    worker_id: Optional[str] = None
    status_message: str
    created_at: str


class JobStatusResponse(BaseModel):
    job_id: str
    state: JobState
    worker_id: Optional[str] = None
    task: str
    repo_path: str
    created_at: str
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    error: Optional[str] = None
    status_message: Optional[str] = None
    is_terminal: bool
    #: Isolated git worktree for this job (workers that use one), with the
    #: branch and resolved base commit needed to review and integrate the
    #: work explicitly. ``None`` when the job has no worktree (yet).
    worktree: Optional[WorktreeInfo] = None


class JobResultResponse(BaseModel):
    job_id: str
    state: JobState
    result: Optional[JobResult] = None
    error: Optional[str] = None
    status_message: Optional[str] = None
    #: Worktree mapping for review/integration (see :class:`JobStatusResponse`).
    worktree: Optional[WorktreeInfo] = None


class CancelResponse(BaseModel):
    job_id: str
    accepted: bool
    state: JobState
    message: str


class JobLogRecord(BaseModel):
    """One entry from the persistent job log store."""

    id: int
    job_id: str
    ts: str
    level: str
    message: str


class WorktreeInfo(BaseModel):
    """An isolated git worktree assigned to a delegated job.

    Stored against the bridge job so worktrees can be inspected, reviewed,
    and explicitly cleaned up later. The manager never deletes branches and
    never merges them.
    """

    job_id: str
    repo_path: str
    branch: str
    path: str
    #: The base commit/ref the worktree was created from (resolved at
    #: creation), so reviewers can diff exactly the worker's changes.
    base: Optional[str] = None
    created_at: str = Field(default_factory=utc_now)
    removed_at: Optional[str] = None