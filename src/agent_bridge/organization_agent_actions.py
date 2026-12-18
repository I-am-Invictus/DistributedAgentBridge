"""Typed, activation-bound engineering actions.

The model supplies one small JSON object.  This module validates that object,
derives all authorization identities from the durable activation, and invokes
the existing :mod:`organization` command boundary.  It is intentionally not a
second lifecycle or an RPC proxy.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import organization as org
from .integration import IntegrationPrecheckError
from .organization_activation import STATUS_COMPLETED
from .runtime.identity import EngineeringPrincipal
from .models import utc_now
from .verified_git import VerifiedGit

# Routine actions remain compact; planning needs room for two assignments and
# the shared contract repeated in each affected spec. These limits are separate
# from model generation and dashboard display limits.
DEFAULT_ACTION_CHARS = 6000
ENGINEERING_PLAN_ACTION_CHARS = 32 * 1024
MAX_ACTION_CHARS = ENGINEERING_PLAN_ACTION_CHARS
MAX_ACTION_RESULT_CHARS = 12000
ACTION_PROTOCOL_VERSION = 1


class ActionError(ValueError):
    """A malformed, unauthorized, stale, or otherwise unappliable action."""


class ActionRejected(ActionError):
    """Validation rejected the action, rather than failing to execute it."""


def validation_detail(exc: ValidationError) -> str:
    return "; ".join(f"{'.'.join(map(str, err['loc']))}: {err['msg']}"
                     for err in exc.errors(include_input=False, include_url=False)[:4])[:800]


def action_size_limit(kind: str | None = None) -> int:
    return ENGINEERING_PLAN_ACTION_CHARS if kind == "start_execution" else DEFAULT_ACTION_CHARS


class ActionEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: Literal[1] = ACTION_PROTOCOL_VERSION
    kind: str = Field(min_length=1, max_length=64)
    payload: dict[str, Any]


class CreateMilestonePayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    title: str = Field(min_length=1, max_length=128)
    objective: str = Field(min_length=1, max_length=4000)
    scope: list[str] = Field(min_length=1, max_length=32)
    exclusions: list[str] = Field(default_factory=list, max_length=32)
    required_deliverables: list[str] = Field(default_factory=list, max_length=32)
    verification_requirements: list[str] = Field(default_factory=list, max_length=32)
    priority: int | None = Field(default=None, ge=0, le=2**31 - 1)
    depends_on: list[str] = Field(default_factory=list, max_length=32)


class MilestonePayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    milestone_id: str = Field(min_length=1, max_length=128)
    expected_revision: int = Field(ge=1, le=2**63 - 1)
    reason: str = Field(min_length=1, max_length=4000)
    target: Literal["ready", "planning"]
    manager_id: str | None = Field(default=None, max_length=128)


class ResponsibilityPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    responsibility_id: str = Field(min_length=1, max_length=128)


class StartExecutionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_milestone_revision: int = Field(ge=1, le=2**63 - 1)
    assignments: list[org.Assignment] = Field(min_length=1, max_length=16)


class SubmitPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    responsibility_id: str | None = Field(default=None, min_length=1, max_length=128)
    artifact_ref: str = Field(pattern=r"^git:[0-9a-f]{40}$")
    summary: str = Field(min_length=1, max_length=4000)
    git_base: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")


class ReviewPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    responsibility_id: str = Field(min_length=1, max_length=128)
    submission_id: str = Field(min_length=1, max_length=128)
    verdict: Literal["accept", "correct"]
    feedback: str = Field(min_length=1, max_length=4000)


class ConsolidateByTaskPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    responsibility_id: str = Field(min_length=1, max_length=128)
    scope_coverage: dict[str, list[org.Identifier]] = Field(min_length=1, max_length=64)
    known_limitations: list[org.Text] = Field(default_factory=list, max_length=32)
    proposed_verification: list[org.Text] = Field(default_factory=list, max_length=32)


class ConsolidatePayload(ConsolidateByTaskPayload):
    accepted_submission_ids: list[str] = Field(min_length=1, max_length=64)
    accepted_decision_ids: list[str] = Field(min_length=1, max_length=64)


class PackageReviewPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    responsibility_id: str = Field(min_length=1, max_length=128)
    package_id: str = Field(min_length=1, max_length=128)
    package_revision: int = Field(ge=1, le=2**63 - 1)
    verdict: Literal["approve", "correct"]
    feedback: str = Field(min_length=1, max_length=4000)


_SCHEMAS = {
    "create_milestone": CreateMilestonePayload,
    "advance_milestone": MilestonePayload,
    "acknowledge_responsibility": ResponsibilityPayload,
    "start_execution": StartExecutionPayload,
    "submit_deliverable": SubmitPayload,
    "review_deliverable": ReviewPayload,
    "consolidate_deliverables": ConsolidatePayload,
    "review_consolidation": PackageReviewPayload,
}

ROLE_ACTIONS = {
    "chief_engineer": frozenset({"create_milestone", "advance_milestone",
                                  "acknowledge_responsibility", "review_consolidation"}),
    "engineering_manager": frozenset({"acknowledge_responsibility", "start_execution",
                                       "review_deliverable", "consolidate_deliverables"}),
    "worker": frozenset({"acknowledge_responsibility", "submit_deliverable"}),
    "product_owner": frozenset(),
    "runtime_service": frozenset(),
}


def parse_action(text: str, *, by_task: bool = False) -> ActionEnvelope:
    if not isinstance(text, str) or not text.strip():
        raise ActionRejected(
            f"action output is empty (actual size 0; applicable limit {DEFAULT_ACTION_CHARS} characters)"
        )
    if len(text) > ENGINEERING_PLAN_ACTION_CHARS:
        raise ActionRejected(
            "action output exceeds the maximum structured action limit "
            f"(actual size {len(text)} characters; applicable limit {ENGINEERING_PLAN_ACTION_CHARS} characters)"
        )
    if text.rstrip().endswith("...") or "...[bounded]" in text:
        raise ActionRejected("action output is explicitly truncated")
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ActionRejected(f"action output is not JSON at line {exc.lineno}, column {exc.colno}: {exc.msg}") from exc
    except (ValueError, RecursionError) as exc:
        raise ActionRejected("action output is not bounded JSON") from exc
    if not isinstance(value, dict):
        raise ActionRejected("action output must be one JSON object")
    try:
        envelope = ActionEnvelope.model_validate(value)
    except ValidationError as exc:
        raise ActionRejected(f"action envelope is invalid: {validation_detail(exc)}") from exc
    schema = _SCHEMAS.get(envelope.kind)
    if schema is None:
        raise ActionRejected("unsupported engineering action kind")
    limit = action_size_limit(envelope.kind)
    if len(text) > limit:
        raise ActionRejected(
            f"{envelope.kind} action output exceeds its structured action limit "
            f"(actual size {len(text)} characters; applicable limit {limit} characters)"
        )
    if by_task and envelope.kind == "consolidate_deliverables" and not (
            {"accepted_submission_ids", "accepted_decision_ids"} & envelope.payload.keys()):
        schema = ConsolidateByTaskPayload
    try:
        schema.model_validate(envelope.payload)
    except ValidationError as exc:
        raise ActionRejected(f"invalid payload for {envelope.kind}: {validation_detail(exc)}") from exc
    return envelope


def action_protocol(role: str) -> dict[str, Any]:
    """Compact contract injected into a role context, not model authority."""
    return {"version": ACTION_PROTOCOL_VERSION, "one_action": True,
            "allowed_kinds": sorted(ROLE_ACTIONS.get(role, ())),
            "identity": "runtime supplies project, principal, role, responsibility, revisions, and request identity"}


class EngineeringActionProcessor:
    def __init__(self, service: Any):
        self.service = service
        self.store = service.store
        self.organization = service.organization

    def _activation(self, activation_id: str):
        activation = self.service.live.ledger.get_activation(activation_id)
        if activation.status != STATUS_COMPLETED:
            raise ActionError("only completed activations may produce engineering actions")
        if not activation.outcome:
            raise ActionError("completed activation has no durable outcome")
        if activation.lease_generation != self.service.live.lease.generation:
            raise ActionError("activation belongs to a stale runtime generation")
        if not self.service.live.lease.owns():
            raise ActionError("runtime lease is not owned")
        principal = self.organization._principals.get(activation.principal_id)
        if principal is None or principal.role != activation.role or activation.project_id not in principal.projects:
            raise ActionError("activation principal or project binding is no longer authorized")
        if activation.responsibility_id:
            row = self.store.connection.execute(
                "SELECT owner_id, owner_role, revision, state FROM engineering_responsibilities "
                "WHERE project_id = ? AND responsibility_id = ?",
                (activation.project_id, activation.responsibility_id)).fetchone()
            if row is None or row[0] != activation.principal_id or row[1] != activation.role \
                    or row[2] != activation.expected_responsibility_revision \
                    or row[3] not in {"assigned", "acknowledged"}:
                raise ActionError("activation responsibility binding is stale")
        project = self.store.connection.execute(
            "SELECT metadata FROM projects WHERE project_id = ?", (activation.project_id,)).fetchone()
        if project is None:
            raise ActionError("activation project no longer exists")
        if json.loads(project[0] or "{}").get("execution_suspended"):
            raise ActionError("project execution is suspended")
        return activation, principal

    @staticmethod
    def _digest(payload: dict[str, Any]) -> str:
        return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def _receipt(self, action_id: str):
        return self.store.connection.execute(
            "SELECT * FROM v2_action_receipts WHERE action_id = ?", (action_id,)).fetchone()

    def _record(self, activation, principal, action_id, envelope, status, result=None, error=None):
        now = utc_now()
        payload_digest = self._digest(envelope.payload)
        with self.store.lock:
            self.store.connection.execute("BEGIN IMMEDIATE")
            with self.store.connection:
                self.store.connection.execute(
                    "INSERT INTO v2_action_receipts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (action_id, activation.activation_id, activation.project_id, principal.principal_id,
                     principal.role, activation.responsibility_id, activation.expected_responsibility_revision,
                     envelope.kind, payload_digest, status,
                     json.dumps(result, sort_keys=True, separators=(",", ":")) if result is not None else None,
                     error, now, now))
                self.store._insert_event(kind="v2.action.processed", entity_type="activation",
                                         entity_id=activation.activation_id, project_id=activation.project_id,
                                         payload={"action_id": action_id, "kind": envelope.kind, "status": status})

    def _check_git(self, activation, payload: SubmitPayload) -> None:
        row = self.store.connection.execute(
            "SELECT task_id FROM engineering_responsibilities WHERE responsibility_id = ? AND project_id = ?",
            (activation.responsibility_id, activation.project_id)).fetchone()
        if not row:
            raise ActionError("submission responsibility is unknown")
        files_row = self.store.connection.execute("SELECT authorized_files FROM tasks WHERE task_id = ?", (row[0],)).fetchone()
        if not files_row:
            raise ActionError("submission task is unknown")
        files = json.loads(files_row[0] or "[]")
        repo = self.organization._project(activation.project_id).repo_path
        commit = payload.artifact_ref[4:]
        base = payload.git_base
        secure = getattr(self.service, "secure_execution", None)
        if secure is not None:
            try:
                if activation.principal_id not in secure.config.worker_principals:
                    raise ActionError("Worker no longer has a secure execution binding")
                identity, _, binding = secure.assignment(activation.activation_id)
                git = VerifiedGit(repo, hardened=True)
                expected = {"project": activation.project_id, "principal": activation.principal_id,
                            "responsibility": activation.responsibility_id,
                            "revision": activation.expected_responsibility_revision, "repo": git.identity(),
                            "activation": activation.activation_id, "base": base,
                            "start_revision": binding.get("start_revision", base), "files": files}
                if binding != expected:
                    raise ActionError("candidate differs from the durable secure assignment")
                current = lambda: self._activation(activation.activation_id)
                secure.transfer(git, identity, binding, commit, current)
                return current
            except IntegrationPrecheckError as exc:
                raise ActionError(str(exc)) from exc
        assignment = self.store.get_worktree(activation.responsibility_id)
        if (assignment is None or assignment.removed_at is not None or not base
                or base != assignment.base or Path(assignment.repo_path).resolve() != Path(repo).resolve()):
            raise ActionError("candidate does not match the recorded assignment repository and base")
        try:
            # Validate one exact commit on the assignment's base; landing independently
            # revalidates its ancestry against the current authorized delivery target.
            VerifiedGit(repo).validate_source(commit, base, base, files)
        except IntegrationPrecheckError as exc:
            raise ActionError(str(exc)) from exc

    def apply(self, activation_id: str, text: str, *, action_kind=None, bindings=None,
              accepted_deliverables=None) -> dict[str, Any]:
        envelope = ActionEnvelope(kind="invalid", payload={})
        try:
            envelope = parse_action(text, by_task=action_kind == "consolidate_deliverables")
            return self._apply(activation_id, envelope, text, action_kind, bindings, accepted_deliverables)
        except (ActionError, ValidationError) as exc:
            activation, principal = self._activation(activation_id)
            action_id = f"{activation_id}:0"
            error = validation_detail(exc) if isinstance(exc, ValidationError) else str(exc)
            if self._receipt(action_id) is None:
                self._record(activation, principal, action_id,
                             envelope, "rejected", error=error[:1000])
            if isinstance(exc, ValidationError):
                raise ActionRejected(error) from exc
            raise

    def _apply(self, activation_id, envelope, text, action_kind, bindings, accepted_deliverables):
        action_id = f"{activation_id}:0"
        activation = self.service.live.ledger.get_activation(activation_id)
        principal = self.organization._principals.get(activation.principal_id)
        if principal is None or principal.role != activation.role:
            raise ActionError("activation principal binding is no longer authorized")
        secure = getattr(self.service, "secure_execution", None)
        if secure is not None and activation.role == "worker":
            _, directory, _ = secure.assignment(activation_id)
            if not (directory / "action.json").is_file() or (directory / "action.json").read_text() != text:
                raise ActionError("action differs from the durable isolated Worker outcome")
        existing = self._receipt(action_id)
        digest = self._digest(envelope.payload)
        if existing:
            if existing[8] != digest:
                raise ActionError("action identity was replayed with a changed payload")
            if existing[9] != "applied":
                raise ActionError(existing[11] or "previous action was rejected")
            return json.loads(existing[10])
        # Recover a lifecycle commit that landed before the receipt write.
        request = self.store.connection.execute(
            "SELECT result FROM organization_requests WHERE principal_id = ? AND project_id = ? AND request_id = ?",
            (principal.principal_id, activation.project_id, action_id)).fetchone()
        if request is not None:
            recovered = json.loads(request[0])
            self._record(activation, principal, action_id, envelope, "applied", result=recovered)
            return recovered
        activation, principal = self._activation(activation_id)
        if envelope.kind not in ROLE_ACTIONS.get(activation.role, frozenset()):
            raise ActionError("role is not authorized for this action")
        if action_kind is not None and envelope.kind != action_kind:
            raise ActionRejected(f"expected action kind {action_kind or 'reply (no mutation)'}")
        payload = dict(envelope.payload)
        for key, value in (bindings or {}).items():
            if payload.get(key) != value:
                raise ActionRejected(f"{key} does not match the authoritative action binding")
        project_id = activation.project_id
        request_id = action_id
        expected = activation.expected_responsibility_revision
        if activation.responsibility_id and payload.get("responsibility_id") not in {None, activation.responsibility_id}:
            raise ActionRejected("payload responsibility does not match activation")
        payload.pop("responsibility_id", None)
        guard = None
        if envelope.kind == "submit_deliverable":
            typed = SubmitPayload.model_validate(envelope.payload)
            guard = self._check_git(activation, typed)
            params = org.SubmitDeliverable(project_id=project_id, request_id=request_id,
                responsibility_id=activation.responsibility_id, expected_revision=expected,
                artifact_ref=typed.artifact_ref, summary=typed.summary, git_base=typed.git_base)
        elif envelope.kind == "acknowledge_responsibility":
            params = org.ResponsibilityMutation(project_id=project_id, request_id=request_id,
                                                responsibility_id=activation.responsibility_id, expected_revision=expected)
        elif envelope.kind == "create_milestone":
            typed = CreateMilestonePayload.model_validate(envelope.payload)
            params = org.CreateMilestone(project_id=project_id, request_id=request_id, acceptance_policy="manual", **typed.model_dump())
        elif envelope.kind == "advance_milestone":
            typed = MilestonePayload.model_validate(envelope.payload)
            params = org.AdvanceMilestone(
                project_id=project_id, request_id=request_id,
                expected_revision=typed.expected_revision,
                **typed.model_dump(exclude={"expected_revision"}))
        elif envelope.kind == "start_execution":
            typed = StartExecutionPayload.model_validate(envelope.payload)
            params = org.StartExecution(project_id=project_id, request_id=request_id, responsibility_id=activation.responsibility_id,
                                        expected_revision=expected, **typed.model_dump())
        elif envelope.kind == "review_deliverable":
            typed = ReviewPayload.model_validate(envelope.payload)
            params = org.ReviewDeliverable(project_id=project_id, request_id=request_id, responsibility_id=activation.responsibility_id,
                                           expected_revision=expected, submission_id=typed.submission_id,
                                           verdict=typed.verdict, feedback=typed.feedback)
        elif envelope.kind == "consolidate_deliverables":
            if accepted_deliverables is not None or "accepted_submission_ids" not in payload:
                item = self.organization._responsibility(project_id, activation.responsibility_id)
                accepted, _ = self.organization._accepted_projection(project_id, item.milestone_id)
                if accepted_deliverables is not None and {
                        (entry.submission.task_id, entry.submission.submission_id, entry.decision.responsibility_id)
                        for entry in accepted} != {
                        (entry["task_id"], entry["submission_id"], entry["review_responsibility_id"])
                        for entry in accepted_deliverables}:
                    raise ActionError("accepted deliverables changed since this decision was dispatched")
            if "accepted_submission_ids" not in payload:
                by_task = {entry.submission.task_id: entry.submission.submission_id for entry in accepted}
                if len(by_task) != len(accepted):
                    raise ActionRejected("accepted task mapping is ambiguous")
                try:
                    coverage = {label: [by_task[ref] for ref in refs] for label, refs in payload["scope_coverage"].items()}
                except KeyError as exc:
                    raise ActionRejected("scope_coverage must use exact task_id values from accepted_deliverables") from exc
                payload.update(scope_coverage=coverage, accepted_submission_ids=list(by_task.values()),
                               accepted_decision_ids=[entry.decision.submission_id for entry in accepted])
            params = org.ConsolidateDeliverables(project_id=project_id, request_id=request_id, responsibility_id=activation.responsibility_id,
                                                  expected_revision=expected, **payload)
        elif envelope.kind == "review_consolidation":
            typed = PackageReviewPayload.model_validate(envelope.payload)
            params = org.ReviewConsolidation(project_id=project_id, request_id=request_id, responsibility_id=activation.responsibility_id,
                                             expected_revision=expected, package_id=typed.package_id, package_revision=typed.package_revision,
                                             verdict=typed.verdict, feedback=typed.feedback)
        else:
            raise ActionError("unsupported engineering action")
        try:
            kwargs = {"secure_guard": guard} if guard is not None else {}
            result = getattr(self.organization, envelope.kind)(principal, params, **kwargs)
        except org.OrganizationConflict as exc:
            if envelope.kind == "consolidate_deliverables" and str(exc).startswith((
                    "accepted submission", "accepted decision", "scope coverage", "consolidation scope",
                    "required deliverable scope")):
                raise ActionRejected(str(exc)) from exc
            self._record(activation, principal, action_id, envelope, "rejected", error=str(exc)[:1000])
            raise ActionError(str(exc)) from exc
        except Exception as exc:
            self._record(activation, principal, action_id, envelope, "rejected", error=str(exc)[:1000])
            raise ActionError(str(exc)) from exc
        self._record(activation, principal, action_id, envelope, "applied", result=result)
        return result


__all__ = ["ACTION_PROTOCOL_VERSION", "ActionError", "ActionEnvelope", "DEFAULT_ACTION_CHARS",
           "ENGINEERING_PLAN_ACTION_CHARS", "EngineeringActionProcessor", "ROLE_ACTIONS",
           "action_protocol", "action_size_limit", "parse_action"]
