"""Pydantic models for the principal-engineer packet protocol (Phase 4E).

The principal engineer is a *manual, provider-independent* participant
(Phase 4A §10.1, Phase 4E brief §4): the runtime renders a compact, bounded
:class:`PrincipalPacket`; the operator delivers it to any selected frontier
model; the model's structured reply is parsed into a :class:`PrincipalResponse`
and submitted back. No external provider integration exists in this phase,
and none is required — the packet protocol is the transport-agnostic seam.

Design rules (Phase 4E brief §5-§6):

- A packet carries **only the information necessary for the requested
  decision**: deltas, summaries, and artifact references — never project
  histories, worker transcripts, or raw logs.
- Every packet has a stable identifier and a content fingerprint; a response
  must reference both, so a stale or mismatched reply is rejected.
- A response is a validated set of typed actions drawn from a closed
  vocabulary; the packet declares which actions are permitted, so an
  unauthorized action rejects the whole response.
- Task decomposition reuses the manager layer's :class:`TaskSubmission`,
  :class:`ReviewVerdict`, and :class:`IntegrationDirective` models, so the
  principal's plan materializes through the same validated task-layer
  operations as a manager decision.
"""

from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator

from .models import (
    IntegrationDirective,
    ReviewItem,
    ReviewVerdict,
    TaskSubmission,
    _bounded,
)

#: The supported principal packet kinds (Phase 4E brief §5). Closed set.
PrincipalPacketKindValue = Literal[
    "project_init",
    "milestone_plan",
    "architecture_decision",
    "escalation_resolution",
    "critical_review",
    "milestone_acceptance",
]

#: The closed action vocabulary a principal response may contain. Each action
#: maps onto a deterministic task-layer or escalation-layer operation; there
#: is no free-form execution element (no shell, no raw database writes).
PrincipalActionValue = Literal[
    "milestone_plan",
    "architecture_decision",
    "escalation_resolution",
    "review_verdict",
    "integration_directive",
    "corrective_action",
    "verification_requirement",
    "milestone_acceptance",
]

#: Default permitted actions per packet kind (Phase 4E brief §5). A packet may
#: narrow this set, never widen it beyond the vocabulary.
KIND_DEFAULT_ACTIONS: dict[str, tuple[str, ...]] = {
    "project_init": ("milestone_plan", "architecture_decision"),
    "milestone_plan": (
        "milestone_plan",
        "architecture_decision",
        "corrective_action",
    ),
    "architecture_decision": ("architecture_decision",),
    "escalation_resolution": (
        "escalation_resolution",
        "corrective_action",
        "verification_requirement",
    ),
    "critical_review": (
        "review_verdict",
        "integration_directive",
        "corrective_action",
        "verification_requirement",
    ),
    "milestone_acceptance": (
        "milestone_acceptance",
        "corrective_action",
    ),
}

#: Upper bounds (Phase 4E brief §5: bounded, compact context).
OBJECTIVE_LIMIT = 1000
DECISION_REQUEST_LIMIT = 1000
RATIONALE_LIMIT = 1000
NOTE_ITEM_LIMIT = 400
NOTE_LIST_LIMIT = 20
ESCALATION_RESOLUTION_VALUES = Literal["proceed", "redirect", "cancel"]
MILESTONE_ACCEPTANCE_VALUES = Literal["accept", "reject"]


def _bounded_items(limit: int, count: int = NOTE_LIST_LIMIT):
    """Validate a list of bounded, non-empty-ish note strings."""

    def _validate(value: list[str]) -> list[str]:
        if len(value) > count:
            raise ValueError(f"note list exceeds {count} items (got {len(value)})")
        bounded = _bounded("note", limit)
        return [bounded(item) for item in value]

    return _validate


class MilestonePlanAction(BaseModel):
    """A principal-approved milestone plan: a milestone plus (optionally) a
    coarse task list. With tasks present the plan materializes directly;
    without them the local manager decomposes the milestone (§16 step 2)."""

    milestone_title: str = Field(min_length=1)
    acceptance_criteria: list[str] = Field(default_factory=list)
    sequencing_notes: str = ""
    tasks: list[TaskSubmission] = Field(default_factory=list)

    @field_validator("acceptance_criteria")
    @classmethod
    def _criteria_bounded(cls, value: list[str]) -> list[str]:
        return _bounded_items(NOTE_ITEM_LIMIT)(value)

    @field_validator("sequencing_notes")
    @classmethod
    def _notes_bounded(cls, value: str) -> str:
        return _bounded("sequencing_notes", OBJECTIVE_LIMIT)(value)


class ArchitectureDecisionAction(BaseModel):
    """A bounded architectural decision record (Phase 4A §10.3)."""

    decision: str = Field(min_length=1)
    rationale: str = ""
    constraints: list[str] = Field(default_factory=list)

    @field_validator("decision")
    @classmethod
    def _decision_bounded(cls, value: str) -> str:
        return _bounded("decision", OBJECTIVE_LIMIT)(value)

    @field_validator("rationale")
    @classmethod
    def _rationale_bounded(cls, value: str) -> str:
        return _bounded("rationale", RATIONALE_LIMIT)(value)

    @field_validator("constraints")
    @classmethod
    def _constraints_bounded(cls, value: list[str]) -> list[str]:
        return _bounded_items(NOTE_ITEM_LIMIT)(value)


class EscalationResolutionAction(BaseModel):
    """How a prepared escalation is resolved (Phase 4A §10.3).

    ``proceed`` resumes the blocked task; ``redirect`` resumes it with
    directives the local manager must honor; ``cancel`` cancels the task.
    """

    escalation_id: str = Field(min_length=1)
    resolution: ESCALATION_RESOLUTION_VALUES
    directives: list[str] = Field(default_factory=list)
    task_id: Optional[str] = None

    @field_validator("directives")
    @classmethod
    def _directives_bounded(cls, value: list[str]) -> list[str]:
        return _bounded_items(NOTE_ITEM_LIMIT)(value)


class MilestoneAcceptanceAction(BaseModel):
    """The milestone acceptance gate outcome (Phase 4E brief §5)."""

    milestone_id: str = Field(min_length=1)
    verdict: MILESTONE_ACCEPTANCE_VALUES
    findings: str = ""

    @field_validator("findings")
    @classmethod
    def _findings_bounded(cls, value: str) -> str:
        return _bounded("findings", RATIONALE_LIMIT)(value)


class PrincipalPacket(BaseModel):
    """The compact, bounded input for one principal-engineer decision.

    ``fingerprint`` is a content hash (excluding identity and timestamp) so
    the same decision context always produces the same fingerprint; a
    response whose fingerprint does not match the packet's is stale and is
    rejected (Phase 4E brief §6).
    """

    packet_id: str
    project_id: str
    kind: PrincipalPacketKindValue
    milestone_id: Optional[str] = None
    escalation_id: Optional[str] = None
    objective: str = ""
    requirements: list[str] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(default_factory=list)
    implementation_state: str = ""
    relevant_decisions: list[str] = Field(default_factory=list)
    worker_results: list[ReviewItem] = Field(default_factory=list)
    verification_evidence: list[str] = Field(default_factory=list)
    unresolved_issues: list[str] = Field(default_factory=list)
    previous_attempts: list[str] = Field(default_factory=list)
    alternatives: list[str] = Field(default_factory=list)
    decision_requested: str = ""
    permitted_actions: list[PrincipalActionValue] = Field(default_factory=list)
    fingerprint: str = ""
    created_at: str = ""

    @field_validator("objective")
    @classmethod
    def _objective_bounded(cls, value: str) -> str:
        return _bounded("objective", OBJECTIVE_LIMIT)(value)

    @field_validator("decision_requested")
    @classmethod
    def _decision_bounded(cls, value: str) -> str:
        return _bounded("decision_requested", DECISION_REQUEST_LIMIT)(value)

    @field_validator("implementation_state")
    @classmethod
    def _state_bounded(cls, value: str) -> str:
        return _bounded("implementation_state", OBJECTIVE_LIMIT)(value)

    @field_validator("requirements", "acceptance_criteria", "verification_evidence")
    @classmethod
    def _criteria_bounded(cls, value: list[str]) -> list[str]:
        return _bounded_items(NOTE_ITEM_LIMIT)(value)

    @field_validator(
        "relevant_decisions", "unresolved_issues", "previous_attempts", "alternatives"
    )
    @classmethod
    def _notes_bounded(cls, value: list[str]) -> list[str]:
        return _bounded_items(NOTE_ITEM_LIMIT)(value)


class PrincipalResponse(BaseModel):
    """The validated structured output of one principal-engineer decision.

    ``packet_id`` and ``fingerprint`` bind the response to its originating
    packet; the submission pipeline rejects mismatches, duplicates, stale
    fingerprints, unauthorized actions, and contradictions before anything
    is applied.
    """

    packet_id: str = Field(min_length=1)
    fingerprint: str = Field(min_length=1)
    rationale: str = ""
    milestone_plans: list[MilestonePlanAction] = Field(default_factory=list)
    architecture_decisions: list[ArchitectureDecisionAction] = Field(
        default_factory=list
    )
    escalation_resolutions: list[EscalationResolutionAction] = Field(
        default_factory=list
    )
    review_verdicts: list[ReviewVerdict] = Field(default_factory=list)
    integration_directives: list[IntegrationDirective] = Field(default_factory=list)
    corrective_actions: list[str] = Field(default_factory=list)
    verification_requirements: list[str] = Field(default_factory=list)
    milestone_acceptances: list[MilestoneAcceptanceAction] = Field(
        default_factory=list
    )

    @field_validator("rationale")
    @classmethod
    def _rationale_bounded(cls, value: str) -> str:
        return _bounded("rationale", RATIONALE_LIMIT)(value)

    @field_validator("corrective_actions", "verification_requirements")
    @classmethod
    def _notes_bounded(cls, value: list[str]) -> list[str]:
        return _bounded_items(NOTE_ITEM_LIMIT)(value)

    @property
    def is_empty(self) -> bool:
        """True when the response carries no actionable element."""
        return not (
            self.milestone_plans
            or self.architecture_decisions
            or self.escalation_resolutions
            or self.review_verdicts
            or self.integration_directives
            or self.corrective_actions
            or self.verification_requirements
            or self.milestone_acceptances
        )

    def actions_used(self) -> set[str]:
        """The closed-vocabulary action kinds this response exercises."""
        used: set[str] = set()
        if self.milestone_plans:
            used.add("milestone_plan")
        if self.architecture_decisions:
            used.add("architecture_decision")
        if self.escalation_resolutions:
            used.add("escalation_resolution")
        if self.review_verdicts:
            used.add("review_verdict")
        if self.integration_directives:
            used.add("integration_directive")
        if self.corrective_actions:
            used.add("corrective_action")
        if self.verification_requirements:
            used.add("verification_requirement")
        if self.milestone_acceptances:
            used.add("milestone_acceptance")
        return used


class PrincipalPacketRecord(BaseModel):
    """A persisted :class:`PrincipalPacket` row (``principal_packets``)."""

    packet_id: str
    project_id: str
    kind: str
    status: Literal["rendered", "answered"] = "rendered"
    fingerprint: str
    path: Optional[str] = None
    request: PrincipalPacket
    created_at: str = ""
    answered_at: Optional[str] = None


class PrincipalResponseRecord(BaseModel):
    """A persisted principal response row (``principal_responses``).

    ``validation`` is the boundary outcome: ``accepted`` (applied or
    element-level failures recorded) or ``rejected`` (never applied).
    """

    response_id: str
    packet_id: str
    response: PrincipalResponse
    validation: Literal["accepted", "rejected"]
    validation_reason: Optional[str] = None
    applied: dict[str, Any] = Field(default_factory=dict)
    created_at: str = ""


__all__ = [
    "ArchitectureDecisionAction",
    "ESCALATION_RESOLUTION_VALUES",
    "EscalationResolutionAction",
    "KIND_DEFAULT_ACTIONS",
    "MILESTONE_ACCEPTANCE_VALUES",
    "MilestoneAcceptanceAction",
    "MilestonePlanAction",
    "PrincipalActionValue",
    "PrincipalPacket",
    "PrincipalPacketKindValue",
    "PrincipalPacketRecord",
    "PrincipalResponse",
    "PrincipalResponseRecord",
]