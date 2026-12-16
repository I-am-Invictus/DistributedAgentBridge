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


#: Failure classification taxonomy (Phase 4A design §11.4). The runtime
#: classifies *deterministic* failure signals only; semantic correctness
#: verdicts belong to the review layers (manager / principal engineer) and
#: never to this taxonomy. ``None`` means "not classified" (records written
#: before Phase 4B, or paths that did not classify).
ERROR_CLASS_INFRASTRUCTURE = "infrastructure"
ERROR_CLASS_WORKER = "worker"
ERROR_CLASS_SEMANTIC = "semantic"
ERROR_CLASS_CANCELLED = "cancelled"
ERROR_CLASS_UNKNOWN = "unknown"
ERROR_CLASSES: frozenset[str] = frozenset(
    {
        ERROR_CLASS_INFRASTRUCTURE,
        ERROR_CLASS_WORKER,
        ERROR_CLASS_SEMANTIC,
        ERROR_CLASS_CANCELLED,
        ERROR_CLASS_UNKNOWN,
    }
)


def classify_job_error(error: Optional[str]) -> str:
    """Deterministically classify a job error string (Phase 4A §11.4).

    The bridge's own failure messages have stable, controlled formats; this
    maps them to the taxonomy without any inference. Unknown shapes default
    to ``worker`` (the worker surfaced the failure); internal watcher bugs
    map to ``unknown``. This function never claims semantic understanding of
    an implementation's correctness — that is a review-layer decision.
    """
    if not error:
        return ERROR_CLASS_UNKNOWN
    if error.startswith("opencode connection error:"):
        return ERROR_CLASS_INFRASTRUCTURE
    if error.startswith("dispatch failed:"):
        return ERROR_CLASS_INFRASTRUCTURE
    if "interrupted by server restart" in error:
        return ERROR_CLASS_INFRASTRUCTURE
    if "unavailable:" in error and error.startswith("worker '"):
        return ERROR_CLASS_INFRASTRUCTURE
    if error.startswith("opencode watcher error:"):
        return ERROR_CLASS_UNKNOWN
    # Stall / wait-bound / no-reply / assistant-typed errors are all
    # worker-side outcomes.
    return ERROR_CLASS_WORKER


class TaskState(str, enum.Enum):
    """Lifecycle states of a durable engineering task (Phase 4A §5.2).

    A task is engineering intent; a :class:`Job` is one execution attempt's
    vehicle. Task completion is distinct from job completion: a COMPLETED
    job only makes implementation *available for review* — the task reaches
    its own COMPLETED state only after an explicit review approval and a
    recorded integration decision.
    """

    PENDING_DEPS = "PENDING_DEPS"
    READY = "READY"
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    AWAITING_REVIEW = "AWAITING_REVIEW"
    CHANGES_REQUESTED = "CHANGES_REQUESTED"
    AWAITING_INTEGRATION = "AWAITING_INTEGRATION"
    COMPLETED = "COMPLETED"
    FAILED_ATTEMPTS = "FAILED_ATTEMPTS"
    BLOCKED = "BLOCKED"
    ESCALATED = "ESCALATED"
    CANCELLED = "CANCELLED"


TASK_TERMINAL_STATES: frozenset[TaskState] = frozenset(
    {TaskState.COMPLETED, TaskState.CANCELLED}
)

#: Legal task transitions (Phase 4A §5.2). Terminal states have no outgoing
#: edges except CANCELLED's absence; FAILED_ATTEMPTS may only be escalated
#: or cancelled (a fresh budget is an explicit operator/manager action via
#: ESCALATED -> READY).
ALLOWED_TASK_TRANSITIONS: dict[TaskState, frozenset[TaskState]] = {
    TaskState.PENDING_DEPS: frozenset(
        {TaskState.READY, TaskState.BLOCKED, TaskState.ESCALATED, TaskState.CANCELLED}
    ),
    TaskState.READY: frozenset(
        {
            TaskState.QUEUED,
            TaskState.BLOCKED,
            TaskState.ESCALATED,
            TaskState.CANCELLED,
        }
    ),
    TaskState.QUEUED: frozenset(
        {
            TaskState.RUNNING,
            # QUEUED -> READY releases a claimed-but-never-executed attempt
            # (dispatch setup failure, crash reconciliation, or an
            # infrastructure-classified job failure that must not consume
            # the task's attempt budget).
            TaskState.READY,
            TaskState.FAILED_ATTEMPTS,
            TaskState.BLOCKED,
            TaskState.ESCALATED,
            TaskState.CANCELLED,
        }
    ),
    TaskState.RUNNING: frozenset(
        {
            TaskState.AWAITING_REVIEW,
            TaskState.READY,
            TaskState.FAILED_ATTEMPTS,
            TaskState.BLOCKED,
            TaskState.ESCALATED,
            TaskState.CANCELLED,
        }
    ),
    TaskState.AWAITING_REVIEW: frozenset(
        {
            TaskState.CHANGES_REQUESTED,
            TaskState.AWAITING_INTEGRATION,
            TaskState.BLOCKED,
            TaskState.ESCALATED,
            TaskState.CANCELLED,
        }
    ),
    TaskState.CHANGES_REQUESTED: frozenset(
        {
            TaskState.READY,
            TaskState.BLOCKED,
            TaskState.ESCALATED,
            TaskState.CANCELLED,
        }
    ),
    TaskState.AWAITING_INTEGRATION: frozenset(
        {
            TaskState.COMPLETED,
            TaskState.BLOCKED,
            TaskState.ESCALATED,
            TaskState.CANCELLED,
        }
    ),
    TaskState.COMPLETED: frozenset(),
    TaskState.FAILED_ATTEMPTS: frozenset(
        {TaskState.ESCALATED, TaskState.CANCELLED}
    ),
    TaskState.BLOCKED: frozenset(
        {TaskState.READY, TaskState.ESCALATED, TaskState.CANCELLED}
    ),
    TaskState.ESCALATED: frozenset(
        {TaskState.READY, TaskState.BLOCKED, TaskState.CANCELLED}
    ),
    TaskState.CANCELLED: frozenset(),
}


def is_valid_task_transition(current: TaskState, target: TaskState) -> bool:
    """True if ``current -> target`` is a legal task transition."""
    return target in ALLOWED_TASK_TRANSITIONS[current]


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
    #: Deterministic failure classification (Phase 4B; ``None`` for records
    #: written before the migration or by paths that did not classify).
    error_class: Optional[str] = None
    #: Durable engineering task this job executes as an attempt of (Phase
    #: 4B); ``None`` for direct-mode jobs that predate the task layer.
    task_id: Optional[str] = None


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
    #: Optional telemetry (Phase 3B R2, decision D9 — additive; MCP tool
    #: signatures unchanged): the model the worker session *actually used*
    #: ("providerID/modelID", from assistant messages' ``info.model``) and
    #: per-job token usage summed over the session's assistant turns.
    #: ``None`` when the server reported none (older results lack these).
    model_used: Optional[str] = None
    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    reasoning_tokens: Optional[int] = None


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
    #: Maximum concurrent jobs this worker will accept; ``None`` = no explicit
    #: cap. Used by the scheduler for budget-aware selection. The bridge is
    #: the only dispatcher, so the scheduler is the enforcing point.
    max_concurrent_jobs: Optional[int] = None
    #: Optional capability tags (e.g. ``["opencode", "git"]``) for filtering
    #: which workers can serve a job. Empty = no capability filtering.
    capabilities: list[str] = Field(default_factory=list)
    #: Optional inference-group identifier (Phase 3B R3). Workers that share
    #: the same inference backend declare the same group; the scheduler then
    #: enforces the registry-level aggregate cap on *concurrent jobs* for the
    #: whole group (see :class:`InferenceGroupConfig`). ``None`` = not grouped.
    inference_group: Optional[str] = None


class InferenceGroupConfig(BaseModel):
    """Aggregate concurrency limit for a shared inference backend.

    Worker execution capacity and inference capacity are separate concepts
    (decision D5): several workers may share one inference endpoint, and they
    declare that sharing via ``WorkerConfig.inference_group``. The scheduler
    refuses to dispatch more than ``max_concurrent_jobs`` concurrent jobs in
    total across all workers of a group. The cap counts *jobs*, never
    inference requests or tokens — the bridge is not an inference proxy or
    router, and the value is an experimental limit calibrated by measurement,
    not a proven backend capacity.
    """

    #: Group identifier referenced by ``WorkerConfig.inference_group``.
    group: str
    #: Maximum concurrent jobs across all workers in this group (>= 1).
    max_concurrent_jobs: int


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
    #: Deterministic failure classification (additive, Phase 4B).
    error_class: Optional[str] = None
    #: Durable engineering task this job is an attempt of (additive, Phase 4B).
    task_id: Optional[str] = None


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


# ------------------------------------------------------------ task layer
#
# Durable engineering entities (Phase 4A §5, §12.1). They live above jobs:
# a task is engineering intent that survives failed execution attempts,
# while a job is one attempt's execution vehicle.


class EventRecord(BaseModel):
    """One append-only event-log row (Phase 4A §8.2). ``id`` is the cursor."""

    id: int
    ts: str
    kind: str
    entity_type: str
    entity_id: str
    project_id: Optional[str] = None
    payload: dict[str, Any] = Field(default_factory=dict)
    severity: str = "info"


class Project(BaseModel):
    project_id: str
    name: str
    repo_path: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=utc_now)


class Milestone(BaseModel):
    """A project milestone (Phase 4B; Phase A domain extension).

    Phase A (``docs/milestone-organization-design.md`` §Target domain) extends
    the record with objective, scope, exclusions, owner, acceptance policy,
    priority, required deliverables and verification requirements. The
    extension is strictly additive: every new field has a safe default, so
    pre-migration records and existing callers read objective/scope/etc. as
    ``None``/empty/``"manual"`` and no existing field or behavior changes.
    The defaults deliberately fabricate nothing — an unspecified policy is
    the behavior-preserving ``"manual"`` (explicit acceptance), an unspecified
    priority is ``None`` (no implicit ranking), and text/list fields are empty
    rather than invented content.
    """

    milestone_id: str
    project_id: str
    title: str
    plan_ref: Optional[str] = None
    status: str = "draft"
    lifecycle: str = "legacy"
    revision: int = 0
    updated_at: Optional[str] = None
    #: What the milestone is meant to achieve (free text). ``None`` = not
    #: stated (legacy records never fabricated one).
    objective: Optional[str] = None
    #: In-scope items. Empty list = not stated.
    scope: list[str] = Field(default_factory=list)
    #: Explicitly out-of-scope items. Empty list = not stated.
    exclusions: list[str] = Field(default_factory=list)
    #: Responsible owner identity. ``None`` = unassigned/not stated.
    owner: Optional[str] = None
    #: Acceptance mode. ``"manual"`` (the default) preserves the existing
    #: explicit-acceptance behavior; automatic or other modes are later-phase
    #: concerns and are never implied for legacy records.
    acceptance_policy: str = "manual"
    #: Ordering priority. ``None`` = unspecified (no implicit ranking of
    #: legacy records in either direction).
    priority: Optional[int] = None
    #: Deliverables required for acceptance. Empty list = not stated.
    required_deliverables: list[str] = Field(default_factory=list)
    #: Verification requirements for acceptance. Empty list = not stated.
    verification_requirements: list[str] = Field(default_factory=list)
    created_at: str = Field(default_factory=utc_now)


class Task(BaseModel):
    """A durable engineering task (Phase 4A §5.1)."""

    task_id: str
    project_id: Optional[str] = None
    milestone_id: Optional[str] = None
    title: str
    spec: str
    repo_path: str
    acceptance_criteria: list[str] = Field(default_factory=list)
    state: TaskState = TaskState.PENDING_DEPS
    max_attempts: int = 3
    attempts_used: int = 0
    authorized_files: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=utc_now)
    updated_at: str = Field(default_factory=utc_now)


class TaskAttempt(BaseModel):
    """One submission of a task to a worker (Phase 4A §5.4)."""

    attempt_id: str
    task_id: str
    attempt_no: int
    job_id: Optional[str] = None
    state: str = "submitted"
    error_class: Optional[str] = None
    notes: Optional[str] = None
    created_at: str = Field(default_factory=utc_now)
    ended_at: Optional[str] = None


class Review(BaseModel):
    review_id: str
    task_id: str
    attempt_id: Optional[str] = None
    reviewer: str
    verdict: str
    findings: Optional[str] = None
    created_at: str = Field(default_factory=utc_now)


class Integration(BaseModel):
    integration_id: str
    task_id: str
    status: str
    branch: Optional[str] = None
    base: Optional[str] = None
    merged_commit: Optional[str] = None
    conflict_notes: Optional[str] = None
    rejection_reason: Optional[str] = None
    decided_by: str
    created_at: str = Field(default_factory=utc_now)
    #: Phase 4F.2 executor evidence (``None`` for records written by the
    #: manual record-only path or by pre-4F.2 code).
    #: Exact worker commit the reviewed result was produced at.
    worker_commit: Optional[str] = None
    #: Branch the executor merges into (repo's checked-out branch).
    target_branch: Optional[str] = None
    #: Id of the approving review binding this integration to an attempt.
    review_ref: Optional[str] = None
    #: JSON snapshot of the authorization decision (mode, decided_by, risk).
    authorization: Optional[dict] = None
    #: JSON verification evidence (command, exit_code, status, output_tail).
    verification: Optional[dict] = None
    #: Failure classification for non-merged outcomes.
    failure_class: Optional[str] = None
    #: Target-branch tip recorded before the merge (recovery reference).
    rollback_ref: Optional[str] = None


# ------------------------------------------------- Phase 4B response models


class JobStatusManyResponse(BaseModel):
    """Batched status for ``worker_status_many`` (direct-mode cost cut)."""

    statuses: list[JobStatusResponse] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)


class EventBatchResponse(BaseModel):
    """Compact event deltas for ``worker_events`` (Phase 4A §8.3)."""

    events: list[EventRecord] = Field(default_factory=list)
    #: Cursor to pass as ``since_cursor`` on the next call.
    cursor: int = 0
    has_more: bool = False


class JobAwaitResponse(BaseModel):
    """Bounded-wait result for ``worker_await`` (Phase 4A §8.1)."""

    status: JobStatusResponse
    #: True when the wait timed out before a terminal state was reached.
    pending: bool


class TaskSubmitResponse(BaseModel):
    task: Task
    attempt: Optional[TaskAttempt] = None
    job: Optional[JobStartedResponse] = None
    message: str = ""


class TaskListResponse(BaseModel):
    tasks: list[Task] = Field(default_factory=list)
    count: int = 0
