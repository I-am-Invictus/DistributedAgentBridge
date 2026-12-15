"""Pydantic models for the engineering-manager decision protocol (Phase 4D).

Two boundary models carry everything across the :class:`ManagerAdapter` seam
(Phase 4A §9.1):

- :class:`ManagerPacket` — the compact, bounded input the runtime renders for
  one debounced event batch. It carries *deltas and summaries only*: never
  worker transcripts, never raw logs (those stay in ``job_logs`` and are
  fetched on explicit demand).
- :class:`ManagerDecision` — the validated structured output. The manager's
  free-text reasoning is kept only as a short ``rationale``; every actionable
  element is a typed record the runtime applies deterministically.

Both are validated at the boundary. Closed vocabularies (review verdicts,
integration statuses, escalation severities) use :data:`typing.Literal` so an
invalid decision is rejected before it can touch the task layer.
"""

from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator

#: Hard upper bound on the milestone-context block of a packet (Phase 4A §9.1:
#: "milestone context (<= 2 KB)").
MILESTONE_CONTEXT_LIMIT = 2048

#: Hard upper bound on a single review item's result summary. Mirrors the
#: ``JobResult.summary`` cap collected by the session driver so a packet can
#: never smuggle a transcript in through the review block.
REVIEW_SUMMARY_LIMIT = 600

#: Hard upper bound on the manager's persisted rationale (a short note, not a
#: reasoning trace — Phase 4A §9.1).
RATIONALE_LIMIT = 1000

#: Review verdicts accepted by :meth:`TaskManager.record_review`.
ReviewVerdictValue = Literal["approve", "changes", "reject"]

#: Integration statuses accepted by :meth:`TaskManager.record_integration`.
IntegrationStatusValue = Literal["merged", "conflict", "rejected", "skipped"]

#: Deterministic escalation severities (Phase 4A §10.4).
SeverityValue = Literal["info", "warning", "critical"]


def _bounded(field_name: str, limit: int):
    """Return a validator enforcing a max length on a string field."""

    def _validate(value: str) -> str:
        if len(value) > limit:
            raise ValueError(
                f"{field_name} exceeds {limit} characters "
                f"(got {len(value)}); packets and decisions stay bounded"
            )
        return value

    return _validate


class TaskDelta(BaseModel):
    """One task-state change since the manager's last ack (§9.1)."""

    task_id: str
    state: str
    title: str = ""
    transition: Optional[str] = None  # "from->to" when derived from an event
    project_id: Optional[str] = None


class ReviewItem(BaseModel):
    """A worker result awaiting the manager's review verdict (§9.1).

    ``summary`` is the compact ``JobResult.summary`` (<= ``REVIEW_SUMMARY_LIMIT``
    chars); raw logs and transcripts are deliberately absent.
    """

    task_id: str
    attempt_id: Optional[str] = None
    job_id: Optional[str] = None
    summary: str = ""
    files_changed: list[str] = Field(default_factory=list)
    error_class: Optional[str] = None
    task_state: str = ""
    model_used: Optional[str] = None
    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    reasoning_tokens: Optional[int] = None

    @field_validator("summary")
    @classmethod
    def _summary_bounded(cls, value: str) -> str:
        return _bounded("summary", REVIEW_SUMMARY_LIMIT)(value)


class EscalationItem(BaseModel):
    """An open (prepared) escalation surfaced to the manager (§10.4)."""

    escalation_id: str
    task_id: Optional[str] = None
    severity: SeverityValue = "info"
    occurrences: int = 1
    detail: dict[str, Any] = Field(default_factory=dict)


class ManagerPacket(BaseModel):
    """The compact, bounded input for one manager invocation (§9.1).

    ``batch_id`` is deterministic (derived from the event range it covers) so a
    redelivered batch reproduces the same id and cannot apply a second decision
    (§8.4). ``cursor_start``/``cursor_end`` bound the event range the batch
    covers; the runtime acks ``cursor_end`` once the decision is persisted.
    """

    batch_id: str
    project_id: str
    cursor_start: int = 0
    cursor_end: int = 0
    milestone_context: str = ""
    task_deltas: list[TaskDelta] = Field(default_factory=list)
    review_items: list[ReviewItem] = Field(default_factory=list)
    escalation_items: list[EscalationItem] = Field(default_factory=list)
    #: Worker ids the runtime can dispatch to (capability/capacity aware).
    available_workers: list[str] = Field(default_factory=list)
    #: Tasks currently in the ready pool, for decomposition context.
    ready_tasks: list[TaskDelta] = Field(default_factory=list)

    @field_validator("milestone_context")
    @classmethod
    def _context_bounded(cls, value: str) -> str:
        return _bounded("milestone_context", MILESTONE_CONTEXT_LIMIT)(value)


class TaskSubmission(BaseModel):
    """A task the manager wants created (plan decomposition, §7.2)."""

    title: str
    spec: str
    acceptance_criteria: list[str] = Field(default_factory=list)
    depends_on: list[str] = Field(default_factory=list)
    max_attempts: int = 3
    authorized_files: list[str] = Field(default_factory=list)
    repo_path: Optional[str] = None  # defaults to the project's repo_path
    milestone_id: Optional[str] = None
    #: When set, the runtime submits (dispatches) the task right after creating
    #: it instead of leaving it READY for a later batch.
    submit: bool = False
    worker_id: Optional[str] = None
    #: Optional manager-chosen reference key. ``depends_on`` entries may be
    #: existing task ids *or* the ``key`` of another submission in the same
    #: decision, letting the manager express a plan DAG in one batch; the
    #: runtime resolves keys to real task ids in dependency order.
    key: Optional[str] = None

    @field_validator("max_attempts")
    @classmethod
    def _budget_positive(cls, value: int) -> int:
        if value < 1:
            raise ValueError("max_attempts must be >= 1")
        return value


class TaskDispatch(BaseModel):
    """An existing READY task the manager authorizes for worker dispatch."""

    task_id: str
    worker_id: Optional[str] = None


class ReviewVerdict(BaseModel):
    """The manager's verdict on one review item (§7.2)."""

    task_id: str
    verdict: ReviewVerdictValue
    findings: Optional[str] = None


class IntegrationDirective(BaseModel):
    """The manager's integration decision for an approved task (§7.2, §14).

    The runtime *records* this decision; it never executes git merges itself.
    """

    task_id: str
    status: IntegrationStatusValue
    decided_by: str = "manager"
    branch: Optional[str] = None
    base: Optional[str] = None
    merged_commit: Optional[str] = None
    conflict_notes: Optional[str] = None
    rejection_reason: Optional[str] = None


class EscalationRequest(BaseModel):
    """A request to prepare (open) an escalation record (§10.4).

    Phase 4D *prepares* the escalation (fingerprint, dedupe, severity);
    Phase 4E renders the principal packet and resolves it. ``reason`` is the
    manager's bounded justification; deterministic signals are attached by
    the tracker. ``reason_class`` (Phase 4E §7) classifies the escalation
    reason against the closed vocabulary; reasons outside the escalation
    policy (slow inference, transient worker unavailability, routine test
    failures, ...) are rejected by the tracker instead of escalating.
    """

    task_id: Optional[str] = None
    severity: SeverityValue = "warning"
    reason: str
    fingerprint_hint: Optional[str] = None
    reason_class: Optional[str] = None

    @field_validator("reason")
    @classmethod
    def _reason_bounded(cls, value: str) -> str:
        return _bounded("reason", RATIONALE_LIMIT)(value)


class ManagerDecision(BaseModel):
    """The validated structured output of one manager invocation (§9.1).

    Every actionable element maps deterministically onto an existing task-layer
    operation; nothing here requires the runtime to interpret free text.
    """

    batch_id: str
    rationale: str = ""
    task_submissions: list[TaskSubmission] = Field(default_factory=list)
    task_dispatches: list[TaskDispatch] = Field(default_factory=list)
    review_verdicts: list[ReviewVerdict] = Field(default_factory=list)
    integration_directives: list[IntegrationDirective] = Field(default_factory=list)
    escalation_requests: list[EscalationRequest] = Field(default_factory=list)
    #: Questions deferred to the principal engineer (Phase 4E); recorded, not
    #: acted on, in 4D.
    principal_questions: list[str] = Field(default_factory=list)

    @field_validator("rationale")
    @classmethod
    def _rationale_bounded(cls, value: str) -> str:
        return _bounded("rationale", RATIONALE_LIMIT)(value)

    @property
    def is_empty(self) -> bool:
        """True when the decision carries no actionable element."""
        return not (
            self.task_submissions
            or self.task_dispatches
            or self.review_verdicts
            or self.integration_directives
            or self.escalation_requests
            or self.principal_questions
        )


class EscalationRecord(BaseModel):
    """A persisted escalation row (Phase 4A §12.1), prepared in 4D."""

    escalation_id: str
    project_id: str
    task_id: Optional[str] = None
    fingerprint: str
    severity: SeverityValue = "info"
    status: Literal["open", "packet_rendered", "resolved"] = "open"
    occurrences: int = 1
    packet_path: Optional[str] = None
    resolution_ref: Optional[str] = None
    detail: dict[str, Any] = Field(default_factory=dict)
    created_at: str = ""
    resolved_at: Optional[str] = None
