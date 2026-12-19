"""Authoritative deterministic milestone workflow on the runtime database."""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
import uuid
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from .integration import IntegrationExecutor, IntegrationPrecheckError
from .manager.context import ContextReference, RoleContext, render_context
from .models import Integration, Milestone, Task, TaskState, utc_now
from .taskstore import TaskStore
from .verified_git import VerifiedGit


class OrganizationConflict(ValueError):
    """A well-formed operation conflicts with current durable state."""


Identifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
Revision = Annotated[int, Field(ge=1, le=2**63 - 1)]
GitOID = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]


class ProjectQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    project_id: Identifier


class ContextQuery(ProjectQuery):
    milestone_id: Identifier | None = None
    task_id: Identifier | None = None
    responsibility_id: Identifier | None = None
    budget_bytes: int = Field(default=8192, ge=256, le=65536)


class Mutation(ProjectQuery):
    request_id: Identifier


class CreateMilestone(Mutation):
    title: Identifier
    objective: Text
    scope: list[Text] = Field(min_length=1, max_length=32)
    exclusions: list[Text] = Field(default_factory=list, max_length=32)
    required_deliverables: list[Text] = Field(default_factory=list, max_length=32)
    verification_requirements: list[Text] = Field(default_factory=list, max_length=32)
    priority: int | None = Field(default=None, ge=0, le=2**31 - 1)
    acceptance_policy: Literal["manual"] = "manual"
    depends_on: list[Identifier] = Field(default_factory=list, max_length=32)


class MilestoneMutation(Mutation):
    milestone_id: Identifier
    expected_revision: Revision


class AdvanceMilestone(MilestoneMutation):
    target: Literal["ready", "planning"]
    reason: Text
    manager_id: Identifier | None = None


class RecoverPlanning(MilestoneMutation):
    manager_id: Identifier
    reason: Text


class SetSuspension(Mutation):
    suspended: bool
    reason: Text
    expected_revision: int = Field(ge=0, le=2**63 - 1)


class MilestoneResult(BaseModel):
    milestone: Milestone
    depends_on: list[str]
    planning: Responsibility | None = None


class Responsibility(BaseModel):
    responsibility_id: str
    project_id: str
    milestone_id: str
    task_id: str | None
    owner_id: str
    owner_role: str
    kind: Literal["planning", "work", "review", "consolidation", "acceptance"]
    state: Literal["assigned", "acknowledged", "completed", "cancelled"]
    revision: int
    submission_id: str | None
    package_id: str | None = None
    package_revision: int | None = None
    evidence_id: str | None = None
    evidence_revision: int | None = None
    created_at: str
    updated_at: str


class ResponsibilityMutation(Mutation):
    responsibility_id: Identifier
    expected_revision: Revision


class TransferResponsibility(ResponsibilityMutation):
    owner_id: Identifier
    reason: Text


class CancelResponsibility(ResponsibilityMutation):
    reason: Text


class Assignment(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    worker_id: Identifier
    title: Identifier
    spec: Text
    acceptance_criteria: list[Text] = Field(min_length=1, max_length=16)
    authorized_files: list[Identifier] = Field(min_length=1, max_length=32)
    max_revisions: int = Field(default=3, ge=1, le=10)


class StartExecution(ResponsibilityMutation):
    expected_milestone_revision: Revision
    assignments: list[Assignment] = Field(min_length=1, max_length=16)


class ExecutionResult(BaseModel):
    milestone: Milestone
    planning: Responsibility
    assignments: list[Responsibility]


class SubmitDeliverable(ResponsibilityMutation):
    artifact_ref: Annotated[str, StringConstraints(pattern=r"^(git:[0-9a-f]{40}|sha256:[0-9a-f]{64})$")]
    summary: Text
    git_base: GitOID | None = None


class Submission(BaseModel):
    submission_id: str
    task_id: str
    revision: int
    worker_id: str
    artifact_ref: str
    summary: str
    supersedes: str | None
    created_at: str
    git_base: str | None = None


class SubmissionResult(BaseModel):
    submission: Submission
    review: Responsibility


class ReviewDeliverable(ResponsibilityMutation):
    submission_id: Identifier
    verdict: Literal["accept", "correct"]
    feedback: Text


class GrantCorrectionRevision(Mutation):
    task_id: Identifier
    submission_id: Identifier
    reason: Text


class Decision(BaseModel):
    submission_id: str
    responsibility_id: str
    reviewer_id: str
    verdict: Literal["accept", "correct"]
    feedback: str
    created_at: str


class ReviewResult(BaseModel):
    decision: Decision
    next_responsibility: Responsibility | None


class QueueQuery(ProjectQuery):
    after: Identifier | None = None
    limit: int = Field(default=20, ge=1, le=50)


class QueueItem(BaseModel):
    responsibility: Responsibility
    task: Task | None = None
    submission: Submission | None = None
    feedback: Decision | None = None


class QueueResult(BaseModel):
    items: list[QueueItem]
    next_cursor: str | None


class ConsolidationQuery(ProjectQuery):
    milestone_id: Identifier


class ConsolidateDeliverables(ResponsibilityMutation):
    accepted_submission_ids: list[Identifier] = Field(min_length=1, max_length=64)
    accepted_decision_ids: list[Identifier] = Field(min_length=1, max_length=64)
    scope_coverage: dict[str, list[Identifier]] = Field(default_factory=dict, max_length=64)
    known_limitations: list[Text] = Field(default_factory=list, max_length=32)
    proposed_verification: list[Text] = Field(default_factory=list, max_length=32)


class AcceptedDeliverable(BaseModel):
    submission: Submission
    decision: Decision


class ConsolidationResult(BaseModel):
    accepted: list[AcceptedDeliverable]
    cancelled_task_ids: list[str]


class ConsolidatedPackage(BaseModel):
    package_id: str
    project_id: str
    milestone_id: str
    package_revision: int
    submission_ids: list[str]
    decision_ids: list[str]
    scope_coverage: dict[str, list[str]]
    cancelled_task_ids: list[str]
    known_limitations: list[str]
    proposed_verification: list[str]
    created_at: str


class ConsolidationCommitResult(BaseModel):
    package: ConsolidatedPackage
    handoff: Responsibility


class PackageQuery(ProjectQuery):
    """Chief read of the package bound to an assigned review responsibility."""

    responsibility_id: Identifier
    expected_revision: Revision


class PackageReadResult(BaseModel):
    package: ConsolidatedPackage
    responsibility: Responsibility


class ReviewConsolidation(ResponsibilityMutation):
    package_id: Identifier
    package_revision: Revision
    verdict: Literal["approve", "correct"]
    feedback: Text


class PackageDecision(BaseModel):
    decision_id: str
    package_id: str
    package_revision: int
    responsibility_id: str
    reviewer_id: str
    verdict: Literal["approve", "correct"]
    feedback: str
    created_at: str


class ChiefReviewResult(BaseModel):
    decision: PackageDecision
    next_responsibility: Responsibility | None
    milestone: Milestone


class RequestIntegration(MilestoneMutation):
    package_id: Identifier
    package_revision: Revision
    package_decision_id: Identifier
    submission_id: Identifier
    target_tip: GitOID
    source_base: GitOID | None = None  # Explicit Chief binding for pre-v10 Git submissions.


class ConfigureIntegration(Mutation):
    target_branch: Identifier
    verification_command: Text
    autonomous_integration: bool | None = None


class IntegrationQuery(ProjectQuery):
    integration_id: Identifier


class RunIntegration(IntegrationQuery):
    abandon_unobserved: bool = False


class RetryDelivery(MilestoneMutation):
    failure_event_id: int = Field(ge=1)
    reason: Text


class DeliveryRetryReceipt(BaseModel):
    milestone_id: str
    retry_event_id: int
    status: Literal["requested"] = "requested"


class VerifiedIntegrationResult(BaseModel):
    integration: Integration
    package_decision_id: str
    submission_id: str
    milestone_revision: int
    repository: dict
    candidate_commit: str | None
    observed_tip: str | None
    observed_marker: str | None
    updated_at: str


class VerificationCheck(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    requirement: Identifier
    source: Literal["runtime", "chief_reported"] = "runtime"
    status: Literal["passed", "failed"]
    revision: GitOID
    command: Text
    exit_code: int | None = Field(default=None, ge=0, le=255)
    result: Text = ""


class ManualTestResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: Identifier
    status: Literal["passed", "failed"]
    revision: GitOID
    source: Literal["human"] = "human"
    result: Text = ""


class VerifyMilestone(MilestoneMutation):
    package_id: Identifier
    package_revision: Revision
    package_decision_id: Identifier
    product_owner_id: Identifier
    checks: list[VerificationCheck] = Field(default_factory=list, max_length=64)
    manual_tests: list[ManualTestResult] = Field(default_factory=list, max_length=64)


class MilestoneEvidence(BaseModel):
    evidence_id: str
    project_id: str
    milestone_id: str
    evidence_revision: int
    milestone_revision: int
    package_id: str
    package_revision: int
    package_decision_id: str
    submission_ids: list[str]
    submission_revisions: dict[str, int]
    integration_ids: list[str]
    repository: dict
    target_ref: str
    target_tip: str
    checks: list[dict]
    manual_tests: list[dict]
    created_at: str


class VerificationResult(BaseModel):
    evidence: MilestoneEvidence
    responsibility: Responsibility
    milestone: Milestone


class AcceptanceMutation(ResponsibilityMutation):
    evidence_id: Identifier
    evidence_revision: Revision
    verdict: Literal["accept", "correct"]
    feedback: Text
    reopen_task_ids: list[Identifier] = Field(default_factory=list, max_length=32)


class AcceptanceDecision(BaseModel):
    decision_id: str
    evidence_id: str
    evidence_revision: int
    responsibility_id: str
    project_id: str
    milestone_id: str
    reviewer_id: str
    verdict: Literal["accept", "correct"]
    feedback: str
    reopen_task_ids: list[str]
    created_at: str


class AcceptanceResult(BaseModel):
    decision: AcceptanceDecision
    responsibility: Responsibility | None
    milestone: Milestone


class Communication(BaseModel):
    communication_id: str
    project_id: str
    sender_id: str
    recipient_id: str
    milestone_id: str | None = None
    task_id: str | None = None
    communication_type: str
    content: str
    responsibility_id: str | None = None
    evidence_id: str | None = None
    related_event_id: int
    idempotency_key: str
    delivery_state: Literal["pending", "delivered", "unknown", "failed"]
    attempts: int
    last_error: str | None = None
    created_at: str
    delivered_at: str | None = None
    receipt_acknowledged_at: str | None = None
    receipt_acknowledged_by: str | None = None


class SendCommunication(Mutation):
    recipient_id: Identifier
    communication_type: Identifier
    content: Text
    related_event_id: int = Field(ge=1)
    idempotency_key: Identifier
    milestone_id: Identifier | None = None
    task_id: Identifier | None = None
    responsibility_id: Identifier | None = None
    evidence_id: Identifier | None = None


class ReferResponsibility(ResponsibilityMutation):
    intent: Literal["revision", "escalation", "cancellation"]
    instructions: Text


class CommunicationQuery(ProjectQuery):
    communication_id: Identifier


class CommunicationListQuery(ProjectQuery):
    after: Identifier | None = None
    limit: int = Field(default=50, ge=1, le=100)


class DeliverCommunication(Mutation):
    communication_id: Identifier
    outcome: Literal["delivered", "unknown", "failed"]
    error: Text | None = None


class AcknowledgeCommunication(Mutation):
    communication_id: Identifier


class CommunicationListResult(BaseModel):
    communications: list[Communication]
    next_cursor: str | None


class Organization:
    secure_execution = None

    def __init__(self, store, principals=(), on_commit=None):
        self._store = store
        self._conn = store.connection
        self._principals = {p.principal_id: p for p in principals}
        self._on_commit = on_commit

    def project_projection(self, principal, params):
        from .organization_projection import project_projection

        return project_projection(self, principal, params)

    def set_commit_hook(self, hook) -> None:
        """Install the runtime wakeup callback after service construction."""
        self._on_commit = hook

    def _authorize(self, principal, role, project_id, owner=None):
        from .runtime.identity import EngineeringPrincipal, authorize

        if (not isinstance(principal, EngineeringPrincipal)
                or self._principals.get(principal.principal_id) is not principal):
            raise PermissionError("unbound engineering principal")
        roles = {role} if isinstance(role, str) else role
        authorize(principal, roles=frozenset(roles), project_id=project_id, assignment_owner=owner)

    def _assignee(self, principal_id, role, project_id):
        principal = self._principals.get(principal_id)
        self._authorize(principal, role, project_id)
        return principal

    @contextmanager
    def _transaction(self, *, write):
        with self._store.lock:
            self._conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            with self._conn:
                yield

    def _mutate(self, op, principal, role, params, effect, *, allow_suspended=False, notify=True):
        self._authorize(principal, role, params.project_id)
        key = (principal.principal_id, params.project_id, params.request_id)
        payload = params.model_dump(mode="json")

        def digest(parts):
            return hashlib.sha256(json.dumps(parts, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

        fingerprint = digest([op, principal.role, payload])
        with self._transaction(write=True):
            project = self._project(params.project_id)
            previous = self._conn.execute(
                "SELECT fingerprint, result FROM organization_requests "
                "WHERE principal_id = ? AND project_id = ? AND request_id = ?", key,
            ).fetchone()
            if previous is not None:
                valid = {fingerprint}
                optional_legacy = {"submit_deliverable": "git_base", "configure_integration": "autonomous_integration"}.get(op)
                if optional_legacy and payload.get(optional_legacy) is None:
                    valid.add(digest([op, principal.role, {k: v for k, v in payload.items() if k != optional_legacy}]))
                # V6 had three fixed-role mutations and no planning assignee.
                if op in {"create_milestone", "advance_milestone", "set_suspension"} and payload.get("manager_id") is None:
                    valid.add(digest([op, {k: v for k, v in payload.items() if k != "manager_id"}]))
                if previous["fingerprint"] not in valid:
                    raise OrganizationConflict("request_id already used for a different mutation")
                return json.loads(previous["result"])
            if not allow_suspended and project.metadata.get("execution_suspended"):
                raise OrganizationConflict("project execution is suspended")
            result = effect(project)
            self._conn.execute(
                "INSERT INTO organization_requests VALUES (?, ?, ?, ?, ?)",
                (*key, fingerprint, result.model_dump_json()),
            )
            result_payload = result.model_dump(mode="json")
        if notify and self._on_commit is not None:
            self._on_commit(params.project_id)
        return result_payload

    def _project(self, project_id):
        row = self._conn.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,)).fetchone()
        if row is None:
            raise KeyError("unknown project")
        return TaskStore._row_to_project(row)

    def _milestone(self, project_id, milestone_id):
        row = self._conn.execute(
            "SELECT * FROM milestones WHERE project_id = ? AND milestone_id = ? AND lifecycle = 'v2'",
            (project_id, milestone_id),
        ).fetchone()
        if row is None:
            raise KeyError("unknown V2 milestone in project")
        return TaskStore._row_to_milestone(row)

    def _dependencies(self, milestone_id):
        return [row[0] for row in self._conn.execute(
            "SELECT depends_on FROM milestone_dependencies WHERE milestone_id = ? ORDER BY depends_on",
            (milestone_id,),
        )]

    def _audit(self, principal, params, kind, entity_type, entity_id, **payload):
        self._store._insert_event(
            kind=f"v2.{kind}", entity_type=entity_type, entity_id=entity_id,
            project_id=params.project_id, payload={"actor": principal.principal_id,
                "role": principal.role, "request_id": getattr(params, "request_id", None), **payload},
        )

    def create_milestone(self, principal, params: CreateMilestone):
        def effect(project):
            dependencies = sorted(set(params.depends_on))
            if len(dependencies) != len(params.depends_on):
                raise ValueError("duplicate milestone dependencies")
            # New IDs are server-generated; immutable edges to existing rows cannot create cycles.
            for dependency in dependencies:
                self._milestone(project.project_id, dependency)
            milestone_id = f"ms-{uuid.uuid4().hex}"
            now = utc_now()
            self._conn.execute(
                """INSERT INTO milestones (milestone_id, project_id, title, objective, scope,
                   exclusions, required_deliverables, verification_requirements, priority,
                   acceptance_policy, owner, status, lifecycle, revision, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'planned', 'v2', 1, ?, ?)""",
                (milestone_id, project.project_id, params.title, params.objective, json.dumps(params.scope),
                 json.dumps(params.exclusions), json.dumps(params.required_deliverables),
                 json.dumps(params.verification_requirements), params.priority, params.acceptance_policy,
                 principal.principal_id, now, now),
            )
            self._conn.executemany("INSERT INTO milestone_dependencies VALUES (?, ?)",
                                   [(milestone_id, dep) for dep in dependencies])
            self._audit(principal, params, "milestone.created", "milestone", milestone_id,
                        to="planned", revision=1, depends_on=dependencies)
            return MilestoneResult(milestone=self._milestone(project.project_id, milestone_id),
                                   depends_on=dependencies)

        return self._mutate("create_milestone", principal, "chief_engineer", params, effect)

    def advance_milestone(self, principal, params: AdvanceMilestone):
        def effect(project):
            milestone = self._milestone(project.project_id, params.milestone_id)
            if milestone.revision != params.expected_revision:
                raise OrganizationConflict("stale milestone revision")
            if (milestone.status, params.target) not in {("planned", "ready"), ("ready", "planning")}:
                raise OrganizationConflict("unsupported milestone transition")
            dependencies = self._dependencies(milestone.milestone_id)
            planning = None
            if params.target == "planning":
                if any(self._milestone(project.project_id, dep).status != "accepted" for dep in dependencies):
                    raise OrganizationConflict("milestone dependencies are not accepted")
                if self._conn.execute(
                    "SELECT 1 FROM milestones WHERE project_id = ? AND lifecycle = 'v2' "
                    "AND status NOT IN ('planned', 'ready', 'accepted', 'cancelled')",
                    (project.project_id,),
                ).fetchone():
                    raise OrganizationConflict("project already has an active V2 milestone")
                manager = self._assignee(params.manager_id, "engineering_manager", project.project_id)
                planning = self._assign(principal, params, milestone.milestone_id, "planning", manager.principal_id)
            elif params.manager_id is not None:
                raise ValueError("manager_id is only valid on initiation")
            self._conn.execute(
                "UPDATE milestones SET status = ?, revision = revision + 1, updated_at = ? WHERE milestone_id = ?",
                (params.target, utc_now(), milestone.milestone_id),
            )
            self._audit(principal, params, "milestone.transitioned", "milestone", milestone.milestone_id,
                        source=milestone.status, to=params.target, revision=milestone.revision + 1, reason=params.reason)
            return MilestoneResult(milestone=self._milestone(project.project_id, milestone.milestone_id),
                                   depends_on=dependencies, planning=planning)

        return self._mutate("advance_milestone", principal, "chief_engineer", params, effect)

    def set_suspension(self, principal, params: SetSuspension):
        def effect(project):
            revision = project.metadata.get("execution_revision", 0)
            if revision != params.expected_revision:
                raise OrganizationConflict("stale project execution revision")
            project.metadata.update(execution_suspended=params.suspended,
                                    execution_suspension_reason=params.reason, execution_revision=revision + 1)
            self._conn.execute("UPDATE projects SET metadata = ? WHERE project_id = ?",
                               (json.dumps(project.metadata), project.project_id))
            self._audit(principal, params, "project.execution_changed", "project", project.project_id,
                        suspended=params.suspended, revision=revision + 1, reason=params.reason)
            return project

        return self._mutate("set_suspension", principal, "product_owner", params, effect, allow_suspended=True)

    def recover_planning(self, principal, params: RecoverPlanning):
        """Explicit recovery of a schema-6 initiation that predates assignments."""
        def effect(project):
            m = self._milestone(project.project_id, params.milestone_id)
            if m.status != "planning" or m.revision != params.expected_revision:
                raise OrganizationConflict("expected current planning milestone revision")
            if self._conn.execute("SELECT 1 FROM engineering_responsibilities WHERE milestone_id = ? AND kind = 'planning'",
                                  (m.milestone_id,)).fetchone():
                raise OrganizationConflict("planning responsibility already exists; transfer it instead")
            manager = self._assignee(params.manager_id, "engineering_manager", project.project_id)
            planning = self._assign(principal, params, m.milestone_id, "planning", manager.principal_id)
            self._conn.execute("UPDATE milestones SET revision = revision + 1, updated_at = ? WHERE milestone_id = ?",
                               (utc_now(), m.milestone_id))
            self._audit(principal, params, "milestone.planning_recovered", "milestone", m.milestone_id,
                        revision=m.revision + 1, reason=params.reason, responsibility_id=planning.responsibility_id)
            return MilestoneResult(milestone=self._milestone(project.project_id, m.milestone_id),
                                   depends_on=self._dependencies(m.milestone_id), planning=planning)

        return self._mutate("recover_planning", principal, "chief_engineer", params, effect)

    def _responsibility(self, project_id, responsibility_id):
        row = self._conn.execute(
            "SELECT * FROM engineering_responsibilities WHERE project_id = ? AND responsibility_id = ?",
            (project_id, responsibility_id),
        ).fetchone()
        if row is None:
            raise KeyError("unknown responsibility in project")
        return Responsibility(**dict(row))

    def _current(self, principal, params, *, owner=True, state=None, kind=None):
        item = self._responsibility(params.project_id, params.responsibility_id)
        if owner:
            self._authorize(principal, item.owner_role, params.project_id, item.owner_id)
        if item.revision != params.expected_revision:
            raise OrganizationConflict("stale responsibility revision")
        if item.state not in {"assigned", "acknowledged"} or (state and item.state != state) or (kind and item.kind != kind):
            raise OrganizationConflict("responsibility is not in the required state or kind")
        milestone = self._milestone(item.project_id, item.milestone_id)
        required_status = "planning" if item.kind == "planning" else "executing"
        if item.kind == "consolidation" and item.owner_role == "chief_engineer":
            required_status = "engineering_review"
        if item.kind == "acceptance":
            required_status = "awaiting_operator_acceptance"
        if milestone.status != required_status:
            raise OrganizationConflict("milestone is not in the required state")
        return item

    def _assign(self, principal, params, milestone_id, kind, owner_id, *, task_id=None, submission_id=None,
                owner_role=None, package_id=None, package_revision=None, evidence_id=None, evidence_revision=None):
        role = owner_role or ("worker" if kind == "work" else "engineering_manager")
        rid = f"resp-{uuid.uuid4().hex}"
        now = utc_now()
        self._conn.execute(
            """INSERT INTO engineering_responsibilities (responsibility_id, project_id, milestone_id,
               task_id, owner_id, owner_role, kind, state, revision, submission_id, package_id,
               package_revision, evidence_id, evidence_revision, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'assigned', 1, ?, ?, ?, ?, ?, ?, ?)""",
            (rid, params.project_id, milestone_id, task_id, owner_id, role, kind, submission_id,
             package_id, package_revision, evidence_id, evidence_revision, now, now),
        )
        self._audit(principal, params, "responsibility.assigned", "responsibility", rid, kind_name=kind,
                    milestone_id=milestone_id, task_id=task_id, owner_id=owner_id, owner_role=role,
                    submission_id=submission_id, revision=1)
        return self._responsibility(params.project_id, rid)

    def _change_responsibility(self, principal, params, item, state, *, new_owner=None, reason=None):
        owner_id = new_owner or item.owner_id
        self._conn.execute(
            "UPDATE engineering_responsibilities SET state = ?, owner_id = ?, revision = revision + 1, "
            "updated_at = ? WHERE responsibility_id = ?", (state, owner_id, utc_now(), item.responsibility_id),
        )
        self._audit(principal, params, "responsibility.changed", "responsibility", item.responsibility_id,
                    milestone_id=item.milestone_id, task_id=item.task_id, source=item.state, to=state,
                    previous_owner=item.owner_id, owner_id=owner_id, revision=item.revision + 1, reason=reason)
        return self._responsibility(params.project_id, item.responsibility_id)

    def _task(self, item):
        row = self._conn.execute("SELECT * FROM tasks WHERE task_id = ? AND project_id = ? AND milestone_id = ?",
                                 (item.task_id, item.project_id, item.milestone_id)).fetchone()
        if row is None:
            raise OrganizationConflict("responsibility has no matching task")
        return TaskStore._row_to_task(row)

    def _set_task(self, principal, params, item, source, target):
        task = self._task(item)
        if task.state not in source:
            raise OrganizationConflict("task is not in the required state")
        self._conn.execute("UPDATE tasks SET state = ?, updated_at = ? WHERE task_id = ?",
                           (target.value, utc_now(), task.task_id))
        self._audit(principal, params, "task.transitioned", "task", task.task_id,
                    source=task.state.value, to=target.value, milestone_id=item.milestone_id,
                    responsibility_id=item.responsibility_id)

    def acknowledge_responsibility(self, principal, params: ResponsibilityMutation):
        def effect(_):
            item = self._current(principal, params, state="assigned")
            if item.kind == "work":
                self._set_task(principal, params, item, {TaskState.READY, TaskState.CHANGES_REQUESTED}, TaskState.RUNNING)
            return self._change_responsibility(principal, params, item, "acknowledged")

        return self._mutate("acknowledge_responsibility", principal,
                            {"worker", "engineering_manager", "chief_engineer", "product_owner"}, params, effect)

    def transfer_responsibility(self, principal, params: TransferResponsibility):
        def effect(_):
            item = self._current(principal, params, owner=False)
            target = self._assignee(params.owner_id, item.owner_role, params.project_id)
            if target.principal_id == item.owner_id:
                raise OrganizationConflict("new owner must differ from the current owner")
            if item.kind == "work" and item.state == "acknowledged":
                waiting = TaskState.CHANGES_REQUESTED if self._latest_submission(item.task_id) else TaskState.READY
                self._set_task(principal, params, item, {TaskState.RUNNING}, waiting)
            return self._change_responsibility(principal, params, item, "assigned",
                                               new_owner=target.principal_id, reason=params.reason)

        return self._mutate("transfer_responsibility", principal, "chief_engineer", params, effect)

    def cancel_responsibility(self, principal, params: CancelResponsibility):
        def effect(_):
            item = self._current(principal, params, owner=False)
            if item.kind not in {"work", "review"}:
                raise OrganizationConflict("cancelling milestone-level responsibilities requires a milestone cancellation gate")
            self._set_task(principal, params, item, {TaskState.READY, TaskState.RUNNING,
                           TaskState.CHANGES_REQUESTED, TaskState.AWAITING_REVIEW}, TaskState.CANCELLED)
            cancelled = self._change_responsibility(principal, params, item, "cancelled", reason=params.reason)
            self._maybe_assign_consolidation(principal, params, item.milestone_id)
            return cancelled

        return self._mutate("cancel_responsibility", principal, "chief_engineer", params, effect)

    def start_execution(self, principal, params: StartExecution):
        def effect(project):
            planning = self._current(principal, params, state="acknowledged", kind="planning")
            milestone = self._milestone(project.project_id, planning.milestone_id)
            if milestone.status != "planning" or milestone.revision != params.expected_milestone_revision:
                raise OrganizationConflict("expected current planning milestone revision")
            assignments = []
            for assignment in params.assignments:
                worker = self._assignee(assignment.worker_id, "worker", project.project_id)
                files = assignment.authorized_files
                if len(set(files)) != len(files) or any(
                    any(part in {"", ".", "..", ".git"} for part in path.split("/"))
                    or any(char in path for char in "\\:\x00") for path in files
                ):
                    raise ValueError("authorized_files must be unique repository-relative paths")
                task_id = f"task-{uuid.uuid4().hex}"
                now = utc_now()
                self._conn.execute(
                    """INSERT INTO tasks (task_id, project_id, milestone_id, title, spec, repo_path,
                       acceptance_criteria, state, max_attempts, attempts_used, authorized_files,
                       metadata, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'READY', 1, 0, ?, ?, ?, ?)""",
                    (task_id, project.project_id, milestone.milestone_id, assignment.title, assignment.spec,
                     project.repo_path, json.dumps(assignment.acceptance_criteria), json.dumps(files),
                     json.dumps({"max_deliverable_revisions": assignment.max_revisions}), now, now),
                )
                self._audit(principal, params, "task.created", "task", task_id, milestone_id=milestone.milestone_id)
                assignments.append(self._assign(principal, params, milestone.milestone_id, "work",
                                                worker.principal_id, task_id=task_id))
            planning = self._change_responsibility(principal, params, planning, "completed")
            self._conn.execute("UPDATE milestones SET status = 'executing', revision = revision + 1, updated_at = ? "
                               "WHERE milestone_id = ?", (utc_now(), milestone.milestone_id))
            self._audit(principal, params, "milestone.transitioned", "milestone", milestone.milestone_id,
                        source="planning", to="executing", revision=milestone.revision + 1,
                        reason="acknowledged plan materialized", responsibility_id=planning.responsibility_id)
            return ExecutionResult(milestone=self._milestone(project.project_id, milestone.milestone_id),
                                   planning=planning, assignments=assignments)

        return self._mutate("start_execution", principal, "engineering_manager", params, effect)

    def _latest_submission(self, task_id):
        row = self._conn.execute("SELECT * FROM deliverable_submissions WHERE task_id = ? ORDER BY revision DESC LIMIT 1",
                                 (task_id,)).fetchone()
        return Submission(**dict(row)) if row else None

    def _decision(self, submission_id):
        row = self._conn.execute("SELECT * FROM deliverable_decisions WHERE submission_id = ?", (submission_id,)).fetchone()
        return Decision(**dict(row)) if row else None

    def _planning_owner(self, milestone_id):
        row = self._conn.execute("SELECT owner_id FROM engineering_responsibilities WHERE milestone_id = ? "
                                 "AND kind = 'planning' AND state = 'completed'", (milestone_id,)).fetchone()
        if row is None:
            raise OrganizationConflict("completed planning responsibility is missing")
        return row[0]

    def submit_deliverable(self, principal, params: SubmitDeliverable, *, secure_guard=None):
        def effect(_):
            if self.secure_execution is not None:
                if secure_guard is None:
                    raise OrganizationConflict("secure submissions require a validated activation transfer")
                secure_guard()
            if params.git_base is not None and not params.artifact_ref.startswith("git:"):
                raise ValueError("git_base requires a Git artifact")
            item = self._current(principal, params, state="acknowledged", kind="work")
            task = self._task(item)
            previous = self._latest_submission(task.task_id)
            manager_id = self._planning_owner(item.milestone_id)
            if previous:
                decision = self._decision(previous.submission_id)
                if decision is None or decision.verdict != "correct":
                    raise OrganizationConflict("previous submission has no correction decision")
                manager_id = decision.reviewer_id
            revision = previous.revision + 1 if previous else 1
            if revision > task.metadata["max_deliverable_revisions"]:
                raise OrganizationConflict("deliverable revision budget exhausted")
            submission = Submission(submission_id=f"sub-{uuid.uuid4().hex}", task_id=task.task_id,
                                    revision=revision, worker_id=principal.principal_id,
                                    artifact_ref=params.artifact_ref, summary=params.summary,
                                    supersedes=previous.submission_id if previous else None, created_at=utc_now(),
                                    git_base=params.git_base)
            self._conn.execute(
                """INSERT INTO deliverable_submissions (submission_id, task_id, revision, worker_id, artifact_ref,
                   summary, supersedes, created_at, git_base) VALUES (:submission_id, :task_id, :revision, :worker_id,
                    :artifact_ref, :summary, :supersedes, :created_at, :git_base)""", submission.model_dump(),
            )
            self._audit(principal, params, "deliverable.submitted", "submission", submission.submission_id,
                        task_id=task.task_id, revision=revision, supersedes=submission.supersedes)
            self._set_task(principal, params, item, {TaskState.RUNNING}, TaskState.AWAITING_REVIEW)
            self._change_responsibility(principal, params, item, "completed")
            review = self._assign(principal, params, item.milestone_id, "review", manager_id,
                                  task_id=task.task_id, submission_id=submission.submission_id)
            return SubmissionResult(submission=submission, review=review)

        return self._mutate("submit_deliverable", principal, "worker", params, effect)

    def _maybe_assign_consolidation(self, principal, params, milestone_id):
        if self._conn.execute("SELECT 1 FROM tasks WHERE project_id = ? AND milestone_id = ? "
                              "AND state NOT IN ('AWAITING_INTEGRATION', 'COMPLETED', 'CANCELLED') LIMIT 1",
                              (params.project_id, milestone_id)).fetchone():
            return None
        return self._assign(principal, params, milestone_id, "consolidation", self._planning_owner(milestone_id))

    def _accepted_projection(self, project_id, milestone_id):
        """Return the authoritative current accepted set for one milestone."""
        accepted, cancelled = [], []
        for task in self._conn.execute(
            "SELECT task_id, state FROM tasks WHERE project_id = ? AND milestone_id = ? ORDER BY task_id",
            (project_id, milestone_id),
        ):
            if task["state"] == "CANCELLED":
                cancelled.append(task["task_id"])
                continue
            submission = self._latest_submission(task["task_id"])
            decision = self._decision(submission.submission_id) if submission else None
            if not decision or decision.verdict != "accept":
                raise OrganizationConflict("non-cancelled task lacks accepted deliverable")
            accepted.append(AcceptedDeliverable(submission=submission, decision=decision))
        return accepted, cancelled

    def review_deliverable(self, principal, params: ReviewDeliverable):
        def effect(_):
            item = self._current(principal, params, state="acknowledged", kind="review")
            submission = self._latest_submission(item.task_id)
            if not submission or item.submission_id != params.submission_id or submission.submission_id != params.submission_id:
                raise OrganizationConflict("review must reference its exact current submission")
            if principal.principal_id == submission.worker_id:
                raise PermissionError("workers cannot review their own submissions")
            target = TaskState.AWAITING_INTEGRATION if params.verdict == "accept" else TaskState.CHANGES_REQUESTED
            if params.verdict == "correct" and submission.revision >= self._task(item).metadata["max_deliverable_revisions"]:
                raise OrganizationConflict("correction budget exhausted; accept or escalate to the Chief Engineer")
            decision = Decision(submission_id=submission.submission_id, responsibility_id=item.responsibility_id,
                                reviewer_id=principal.principal_id, verdict=params.verdict,
                                feedback=params.feedback, created_at=utc_now())
            self._conn.execute(
                """INSERT INTO deliverable_decisions (submission_id, responsibility_id, reviewer_id, verdict, feedback,
                   created_at) VALUES (:submission_id, :responsibility_id, :reviewer_id, :verdict, :feedback, :created_at)""",
                decision.model_dump(),
            )
            self._audit(principal, params, "deliverable.reviewed", "submission", submission.submission_id,
                        task_id=item.task_id, revision=submission.revision, verdict=params.verdict, feedback=params.feedback)
            self._set_task(principal, params, item, {TaskState.AWAITING_REVIEW}, target)
            self._change_responsibility(principal, params, item, "completed")
            if params.verdict == "correct":
                pending = self._assign(principal, params, item.milestone_id, "work", submission.worker_id, task_id=item.task_id)
            else:
                pending = self._maybe_assign_consolidation(principal, params, item.milestone_id)
            return ReviewResult(decision=decision, next_responsibility=pending)

        return self._mutate("review_deliverable", principal, "engineering_manager", params, effect)

    def grant_correction_revision(self, principal, params: GrantCorrectionRevision):
        """Authorize one extra revision without deciding the engineering review."""
        def effect(_):
            row = self._conn.execute("SELECT * FROM tasks WHERE project_id = ? AND task_id = ?",
                                     (params.project_id, params.task_id)).fetchone()
            if not row or row["state"] != TaskState.AWAITING_REVIEW.value or not row["milestone_id"]:
                raise OrganizationConflict("task is not awaiting a milestone review")
            task = TaskStore._row_to_task(row)
            if self._milestone(params.project_id, task.milestone_id).status != "executing":
                raise OrganizationConflict("milestone is not executing")
            current = self._latest_submission(task.task_id)
            limit = task.metadata["max_deliverable_revisions"]
            if (not current or current.submission_id != params.submission_id or current.revision != limit
                    or self._decision(current.submission_id) or task.metadata.get("operator_correction_granted")):
                raise OrganizationConflict("exact exhausted submission required; only one grant per task")
            task.metadata.update(max_deliverable_revisions=limit + 1, operator_correction_granted=True)
            self._conn.execute("UPDATE tasks SET metadata = ?, updated_at = ? WHERE task_id = ?",
                               (json.dumps(task.metadata), utc_now(), task.task_id))
            self._audit(principal, params, "correction.granted", "task", task.task_id,
                        submission_id=current.submission_id, previous_limit=limit, new_limit=limit + 1,
                        reason=params.reason)
            return task

        return self._mutate("grant_correction_revision", principal, "product_owner", params, effect)

    def responsibility_queue(self, principal, params: QueueQuery):
        self._authorize(principal, {"worker", "engineering_manager"}, params.project_id)
        with self._transaction(write=False):
            rows = self._conn.execute(
                "SELECT * FROM engineering_responsibilities WHERE project_id = ? AND owner_id = ? AND owner_role = ? "
                "AND state IN ('assigned', 'acknowledged') AND responsibility_id > ? ORDER BY responsibility_id LIMIT ?",
                (params.project_id, principal.principal_id, principal.role, params.after or "", params.limit + 1),
            ).fetchall()
            items = []
            for row in rows[:params.limit]:
                item = Responsibility(**dict(row))
                task = self._task(item) if item.task_id else None
                submission = self._latest_submission(item.task_id) if task else None
                feedback = self._decision(submission.submission_id) if submission and item.kind == "work" else None
                items.append(QueueItem(responsibility=item, task=task, submission=submission, feedback=feedback))
            return QueueResult(items=items, next_cursor=rows[params.limit - 1]["responsibility_id"]
                               if len(rows) > params.limit else None)

    def accepted_deliverables(self, principal, params: ConsolidationQuery):
        self._authorize(principal, "engineering_manager", params.project_id)
        with self._transaction(write=False):
            self._milestone(params.project_id, params.milestone_id)
            row = self._conn.execute("SELECT owner_id FROM engineering_responsibilities WHERE project_id = ? "
                                     "AND milestone_id = ? AND kind = 'consolidation'",
                                     (params.project_id, params.milestone_id)).fetchone()
            if row is None:
                raise OrganizationConflict("consolidation is not assigned")
            self._authorize(principal, "engineering_manager", params.project_id, row[0])
            accepted, cancelled = self._accepted_projection(params.project_id, params.milestone_id)
            return ConsolidationResult(accepted=accepted, cancelled_task_ids=cancelled)

    def role_context(self, principal, params: ContextQuery):
        """Build an authorized, read-only context snapshot from V2 records."""
        if principal.role not in {"chief_engineer", "engineering_manager", "worker"}:
            raise PermissionError("principal role has no engineering context")
        self._authorize(principal, principal.role, params.project_id)
        with self._transaction(write=False):
            project = self._project(params.project_id)
            milestone_id = params.milestone_id
            task_id = params.task_id
            responsibility_id = params.responsibility_id
            responsibility = None
            if responsibility_id:
                responsibility = self._responsibility(params.project_id, responsibility_id)
                self._authorize(principal, responsibility.owner_role, params.project_id,
                                responsibility.owner_id)
                if principal.role == "worker" and responsibility.kind != "work":
                    raise PermissionError("workers may only receive work context")
                milestone_id = milestone_id or responsibility.milestone_id
                task_id = task_id or responsibility.task_id
                if responsibility.milestone_id != milestone_id or (
                        task_id is not None and responsibility.task_id != task_id):
                    raise OrganizationConflict("context assignment does not match responsibility")
            if milestone_id is None:
                if principal.role == "worker":
                    raise ValueError("worker context requires responsibility_id")
                row = self._conn.execute(
                    "SELECT milestone_id FROM milestones WHERE project_id = ? AND lifecycle = 'v2' "
                    "ORDER BY updated_at DESC, milestone_id LIMIT 1", (params.project_id,)).fetchone()
                milestone_id = row[0] if row else None
            milestone = self._milestone(params.project_id, milestone_id) if milestone_id else None
            if principal.role == "engineering_manager" and milestone:
                planning = self._conn.execute(
                    "SELECT owner_id FROM engineering_responsibilities WHERE project_id = ? "
                    "AND milestone_id = ? AND kind = 'planning' ORDER BY created_at LIMIT 1",
                    (params.project_id, milestone.milestone_id),
                ).fetchone()
                if planning is None or planning[0] != principal.principal_id:
                    raise PermissionError("manager is not assigned to this milestone")
            if principal.role == "worker" and (responsibility is None or responsibility.task_id is None):
                raise PermissionError("worker context requires an assigned task")
            if task_id:
                task_row = self._conn.execute(
                    "SELECT * FROM tasks WHERE project_id = ? AND task_id = ? AND milestone_id = ?",
                    (params.project_id, task_id, milestone_id),
                ).fetchone()
                if task_row is None:
                    raise KeyError("unknown task in milestone")
            else:
                task_row = None

            references = [ContextReference(kind="repository", identifier=project.repo_path),
                          ContextReference(kind="document", identifier="docs/milestone-v2-implementation-handoff.md"),
                          ContextReference(kind="document", identifier="docs/cost-first-orchestration.md")]
            sections: dict[str, list[str]] = {}
            critical: list[str] = []
            if milestone:
                scope = milestone.scope
                sections["objective"] = [f"- title: {milestone.title}", f"- objective: {milestone.objective}",
                                          f"- status: {milestone.status} (revision {milestone.revision})",
                                          f"- scope: {', '.join(scope)}"]
                critical.extend(milestone.verification_requirements)
                critical.extend(milestone.required_deliverables)
                references.append(ContextReference(kind="milestone", identifier=milestone.milestone_id,
                                                   revision=milestone.revision, detail=milestone.title))
                dependencies = self._dependencies(milestone.milestone_id)
                if dependencies:
                    sections["decisions"] = [f"- dependency: `{item}`" for item in dependencies]
                    references.extend(ContextReference(kind="milestone", identifier=item) for item in dependencies)
            if task_row is not None:
                task = TaskStore._row_to_task(task_row)
                criteria = json.loads(task_row["acceptance_criteria"])
                files = json.loads(task_row["authorized_files"])
                sections["assignment"] = [f"- task: `{task.task_id}` {task.title}", f"- exact task: {task.spec}",
                                           f"- state: {task.state.value}", f"- authorized files: {', '.join(files)}",
                                           "- technical interfaces: `src/agent_bridge/organization.py`, "
                                           "`src/agent_bridge/runtime/protocol.py`, `src/agent_bridge/manager/context.py`"]
                sections["requirements"] = [f"- {item}" for item in criteria]
                critical.extend(criteria)
                references.append(ContextReference(kind="task", identifier=task.task_id, detail=task.title))
                if responsibility:
                    references.append(ContextReference(kind="responsibility", identifier=responsibility.responsibility_id,
                                                       revision=responsibility.revision))
                submission = self._latest_submission(task.task_id)
                if submission:
                    sections.setdefault("evidence", []).append(
                        f"- submission `{submission.submission_id}` revision {submission.revision}: {submission.summary}")
                    references.append(ContextReference(kind="submission", identifier=submission.submission_id,
                                                       revision=submission.revision, detail=submission.artifact_ref))
                    decision = self._decision(submission.submission_id)
                    if decision:
                        sections.setdefault("feedback", []).append(
                            f"- {decision.verdict}: {decision.feedback} (review `{decision.responsibility_id}`)")
                        references.append(ContextReference(kind="review", identifier=decision.responsibility_id,
                                                           detail=decision.verdict))
                corrections = self._conn.execute(
                    "SELECT decision_id, evidence_id, evidence_revision, feedback, reopen_task_ids "
                    "FROM milestone_acceptance_decisions WHERE project_id = ? AND milestone_id = ? "
                    "ORDER BY created_at DESC LIMIT 20", (params.project_id, milestone_id),
                ).fetchall()
                for correction in corrections:
                    if task_id in json.loads(correction["reopen_task_ids"]):
                        sections.setdefault("feedback", []).append(
                            f"- correction `{correction['decision_id']}`: {correction['feedback']}")
                        references.append(ContextReference(kind="evidence", identifier=correction["evidence_id"],
                                                           revision=correction["evidence_revision"],
                                                           detail="correction instruction"))
            if principal.role == "chief_engineer" and milestone:
                package = self._conn.execute(
                    "SELECT package_id, package_revision, submission_ids FROM consolidated_packages "
                    "WHERE milestone_id = ? ORDER BY package_revision DESC LIMIT 1", (milestone.milestone_id,)).fetchone()
                if package:
                    sections.setdefault("evidence", []).append(
                        f"- consolidated package `{package['package_id']}` revision {package['package_revision']}")
                    references.append(ContextReference(kind="evidence", identifier=package["package_id"],
                                                       revision=package["package_revision"]))
                evidence = self._conn.execute(
                    "SELECT evidence_id, evidence_revision, target_tip FROM milestone_verification_evidence "
                    "WHERE milestone_id = ? ORDER BY evidence_revision DESC LIMIT 1", (milestone.milestone_id,)).fetchone()
                if evidence:
                    sections.setdefault("evidence", []).append(
                        f"- verification `{evidence['evidence_id']}` revision {evidence['evidence_revision']} "
                        f"at `{evidence['target_tip']}`")
                    references.append(ContextReference(kind="evidence", identifier=evidence["evidence_id"],
                                                       revision=evidence["evidence_revision"], detail=evidence["target_tip"]))
            if principal.role == "engineering_manager":
                rows = self._conn.execute(
                    "SELECT * FROM tasks WHERE project_id = ? AND milestone_id = ? ORDER BY task_id",
                    (params.project_id, milestone_id),
                ).fetchall() if milestone_id else []
                sections["assignment"] = []
                for row in rows:
                    criteria = json.loads(row["acceptance_criteria"])
                    sections["assignment"].append(
                        f"- `{row['task_id']}` [{row['state']}] {row['title']} "
                        f"acceptance={'; '.join(criteria)}")
                    submission = self._latest_submission(row["task_id"])
                    if submission:
                        decision = self._decision(submission.submission_id)
                        sections.setdefault("evidence", []).append(
                            f"- submission `{submission.submission_id}` revision {submission.revision} "
                            f"task=`{row['task_id']}`: {submission.summary}")
                        references.append(ContextReference(kind="submission", identifier=submission.submission_id,
                                                           revision=submission.revision, detail=submission.artifact_ref))
                        if decision:
                            sections.setdefault("feedback", []).append(
                                f"- task `{row['task_id']}` review {decision.verdict}: {decision.feedback}")
                            references.append(ContextReference(kind="review", identifier=decision.responsibility_id,
                                                               detail=decision.verdict))
                workers = sorted(p.principal_id for p in self._principals.values() if p.role == "worker")
                sections["availability"] = [f"- configured worker principal: `{worker}`" for worker in workers]
                open_rows = self._conn.execute(
                    "SELECT responsibility_id, owner_id, kind, state FROM engineering_responsibilities "
                    "WHERE project_id = ? AND milestone_id = ? AND state IN ('assigned', 'acknowledged') "
                    "ORDER BY responsibility_id", (params.project_id, milestone_id),
                ).fetchall() if milestone_id else []
                sections["feedback"] = [f"- outstanding `{row['responsibility_id']}` {row['kind']} "
                                        f"owner=`{row['owner_id']}` state={row['state']}" for row in open_rows]
                corrections = self._conn.execute(
                    "SELECT id, entity_id, payload FROM events WHERE project_id = ? AND kind IN "
                    "('v2.task.reopened', 'v2.deliverable.reviewed') ORDER BY id DESC LIMIT 20",
                    (params.project_id,),
                ).fetchall()
                if corrections:
                    sections["history"] = [f"- correction/history event `{row['id']}` on `{row['entity_id']}`"
                                            for row in corrections]
            events = self._conn.execute(
                "SELECT id, kind, entity_id, payload FROM events WHERE project_id = ? "
                "AND kind LIKE 'v2.%' ORDER BY id DESC LIMIT 25", (params.project_id,)).fetchall()
            if events:
                sections["history"] = [f"- event `{row['id']}` {row['kind']} `{row['entity_id']}`" for row in events]
                references.extend(ContextReference(kind="event", identifier=str(row["id"])) for row in events[:10])
            return render_context(role=principal.role, project_id=params.project_id, milestone_id=milestone_id,
                                  task_id=task_id, responsibility_id=responsibility_id, sections=sections,
                                  critical=critical, references=references, budget_bytes=params.budget_bytes)

    def consolidate_deliverables(self, principal, params: ConsolidateDeliverables):
        """Commit the exact accepted set and hand it to the Chief Engineer."""
        def effect(_):
            item = self._current(principal, params, state="acknowledged", kind="consolidation")
            milestone = self._milestone(params.project_id, item.milestone_id)
            accepted, cancelled = self._accepted_projection(params.project_id, milestone.milestone_id)
            if not accepted:
                raise OrganizationConflict("consolidation requires accepted deliverables")

            submission_ids = [item.submission.submission_id for item in accepted]
            decision_ids = [item.decision.submission_id for item in accepted]
            if (len(set(params.accepted_submission_ids)) != len(params.accepted_submission_ids)
                    or len(set(params.accepted_decision_ids)) != len(params.accepted_decision_ids)):
                raise OrganizationConflict("accepted submission or decision set contains duplicates")
            if set(params.accepted_submission_ids) != set(submission_ids):
                raise OrganizationConflict("accepted submission set is stale or foreign")
            if set(params.accepted_decision_ids) != set(decision_ids):
                raise OrganizationConflict("accepted decision set is stale or foreign")

            coverage = {key: list(value) for key, value in params.scope_coverage.items()}
            if not coverage:
                raise OrganizationConflict("consolidation scope coverage is empty")
            covered_ids = []
            for refs in coverage.values():
                if len(set(refs)) != len(refs):
                    raise OrganizationConflict("scope coverage contains duplicate references")
                covered_ids.extend(refs)
            if set(covered_ids) != set(submission_ids):
                raise OrganizationConflict("scope coverage must reference the exact accepted submissions")
            missing = [required for required in milestone.required_deliverables if not coverage.get(required)]
            if missing:
                raise OrganizationConflict("required deliverable scope is not covered by accepted submissions")

            previous = self._conn.execute(
                "SELECT COALESCE(MAX(package_revision), 0) FROM consolidated_packages WHERE milestone_id = ?",
                (milestone.milestone_id,),
            ).fetchone()[0]
            package = ConsolidatedPackage(
                package_id=f"pkg-{uuid.uuid4().hex}", project_id=params.project_id,
                milestone_id=milestone.milestone_id, package_revision=previous + 1,
                submission_ids=submission_ids, decision_ids=decision_ids,
                scope_coverage=coverage, cancelled_task_ids=cancelled,
                known_limitations=params.known_limitations,
                proposed_verification=params.proposed_verification, created_at=utc_now(),
            )
            self._conn.execute(
                """INSERT INTO consolidated_packages
                   (package_id, project_id, milestone_id, package_revision, submission_ids,
                    decision_ids, scope_coverage, cancelled_task_ids, known_limitations,
                    proposed_verification, created_at)
                   VALUES (:package_id, :project_id, :milestone_id, :package_revision,
                    :submission_ids, :decision_ids, :scope_coverage, :cancelled_task_ids,
                    :known_limitations, :proposed_verification, :created_at)""",
                {**package.model_dump(), **{
                    key: json.dumps(package.model_dump()[key])
                    for key in ("submission_ids", "decision_ids", "scope_coverage",
                                "cancelled_task_ids", "known_limitations", "proposed_verification")
                }},
            )
            self._conn.execute(
                "UPDATE engineering_responsibilities SET package_id = ?, package_revision = ? "
                "WHERE responsibility_id = ?", (package.package_id, package.package_revision, item.responsibility_id),
            )
            completed = self._change_responsibility(principal, params, item, "completed")
            chief = self._assignee(milestone.owner, "chief_engineer", params.project_id)
            self._conn.execute(
                "UPDATE milestones SET status = 'engineering_review', revision = revision + 1, updated_at = ? "
                "WHERE milestone_id = ?", (utc_now(), milestone.milestone_id),
            )
            handoff = self._assign(principal, params, milestone.milestone_id, "consolidation",
                                   chief.principal_id, owner_role="chief_engineer",
                                   package_id=package.package_id, package_revision=package.package_revision)
            self._audit(principal, params, "consolidation.committed", "package", package.package_id,
                        milestone_id=milestone.milestone_id, package_revision=package.package_revision,
                        submission_ids=package.submission_ids, decision_ids=package.decision_ids,
                        cancelled_task_ids=cancelled, scope_coverage=coverage,
                        responsibility_id=completed.responsibility_id,
                        handoff_responsibility_id=handoff.responsibility_id)
            self._audit(principal, params, "milestone.transitioned", "milestone", milestone.milestone_id,
                        source="executing", to="engineering_review", revision=milestone.revision + 1,
                        package_id=package.package_id)
            return ConsolidationCommitResult(package=package, handoff=handoff)

        return self._mutate("consolidate_deliverables", principal, "engineering_manager", params, effect)

    def _package(self, project_id, package_id, package_revision=None):
        row = self._conn.execute(
            "SELECT * FROM consolidated_packages WHERE project_id = ? AND package_id = ?",
            (project_id, package_id),
        ).fetchone()
        if row is None or (package_revision is not None and row["package_revision"] != package_revision):
            raise OrganizationConflict("unknown or stale consolidation package")
        return ConsolidatedPackage(
            package_id=row["package_id"], project_id=row["project_id"], milestone_id=row["milestone_id"],
            package_revision=row["package_revision"], submission_ids=json.loads(row["submission_ids"]),
            decision_ids=json.loads(row["decision_ids"]), scope_coverage=json.loads(row["scope_coverage"]),
            cancelled_task_ids=json.loads(row["cancelled_task_ids"]),
            known_limitations=json.loads(row["known_limitations"]),
            proposed_verification=json.loads(row["proposed_verification"]), created_at=row["created_at"],
        )

    def chief_review_package(self, principal, params: PackageQuery):
        self._authorize(principal, "chief_engineer", params.project_id)
        with self._transaction(write=False):
            item = self._responsibility(params.project_id, params.responsibility_id)
            self._authorize(principal, "chief_engineer", params.project_id, item.owner_id)
            if item.owner_role != "chief_engineer" or item.kind != "consolidation":
                raise OrganizationConflict("responsibility is not a Chief package review")
            if item.revision != params.expected_revision or item.state not in {"assigned", "acknowledged"}:
                raise OrganizationConflict("stale or closed Chief package review")
            if item.package_id is None or item.package_revision is None:
                raise OrganizationConflict("Chief responsibility has no package binding")
            milestone = self._milestone(params.project_id, item.milestone_id)
            if milestone.status != "engineering_review":
                raise OrganizationConflict("milestone is not in Chief review")
            return PackageReadResult(package=self._package(params.project_id, item.package_id, item.package_revision),
                                     responsibility=item)

    def review_consolidation(self, principal, params: ReviewConsolidation):
        def effect(_):
            item = self._current(principal, params, state="acknowledged", kind="consolidation")
            if item.owner_role != "chief_engineer" or item.package_id != params.package_id \
                    or item.package_revision != params.package_revision:
                raise OrganizationConflict("review does not reference the assigned package")
            package = self._package(params.project_id, params.package_id, params.package_revision)
            latest = self._conn.execute(
                "SELECT MAX(package_revision) FROM consolidated_packages WHERE milestone_id = ?",
                (package.milestone_id,),
            ).fetchone()[0]
            if latest != package.package_revision:
                raise OrganizationConflict("package review is not for the latest revision")
            if self._conn.execute(
                "SELECT 1 FROM package_review_decisions WHERE responsibility_id = ?", (item.responsibility_id,)
            ).fetchone():
                raise OrganizationConflict("package review decision already exists")
            decision = PackageDecision(
                decision_id=f"pkgdec-{uuid.uuid4().hex}", package_id=package.package_id,
                package_revision=package.package_revision, responsibility_id=item.responsibility_id,
                reviewer_id=principal.principal_id, verdict=params.verdict,
                feedback=params.feedback, created_at=utc_now(),
            )
            self._conn.execute(
                """INSERT INTO package_review_decisions
                   (decision_id, package_id, package_revision, responsibility_id, reviewer_id, verdict, feedback, created_at)
                   VALUES (:decision_id, :package_id, :package_revision, :responsibility_id, :reviewer_id,
                           :verdict, :feedback, :created_at)""", decision.model_dump(),
            )
            self._change_responsibility(principal, params, item, "completed")
            if params.verdict == "approve":
                self._conn.execute(
                    "UPDATE milestones SET status = 'verification', revision = revision + 1, updated_at = ? "
                    "WHERE milestone_id = ?", (utc_now(), package.milestone_id),
                )
                next_responsibility = None
                target = "verification"
            else:
                manager_row = self._conn.execute(
                    "SELECT owner_id FROM engineering_responsibilities WHERE milestone_id = ? "
                    "AND package_id = ? AND owner_role = 'engineering_manager' ORDER BY updated_at DESC LIMIT 1",
                    (package.milestone_id, package.package_id),
                ).fetchone()
                if manager_row is None:
                    raise OrganizationConflict("consolidation Manager owner is missing")
                manager = self._assignee(manager_row[0], "engineering_manager", params.project_id)
                self._conn.execute(
                    "UPDATE milestones SET status = 'executing', revision = revision + 1, updated_at = ? "
                    "WHERE milestone_id = ?", (utc_now(), package.milestone_id),
                )
                next_responsibility = self._assign(
                    principal, params, package.milestone_id, "consolidation", manager.principal_id,
                    owner_role="engineering_manager", package_id=package.package_id,
                    package_revision=package.package_revision,
                )
                target = "executing"
            self._audit(principal, params, "package.reviewed", "package", package.package_id,
                        package_revision=package.package_revision, verdict=params.verdict,
                        decision_id=decision.decision_id, target=target,
                        next_responsibility_id=next_responsibility.responsibility_id
                        if next_responsibility else None)
            self._audit(principal, params, "milestone.transitioned", "milestone", package.milestone_id,
                        source="engineering_review", to=target,
                        revision=self._milestone(params.project_id, package.milestone_id).revision,
                        package_id=package.package_id, decision_id=decision.decision_id)
            return ChiefReviewResult(
                decision=decision, next_responsibility=next_responsibility,
                milestone=self._milestone(params.project_id, package.milestone_id),
            )

        return self._mutate("review_consolidation", principal, "chief_engineer", params, effect)

    def _evidence(self, project_id, evidence_id, revision=None):
        row = self._conn.execute(
            "SELECT * FROM milestone_verification_evidence WHERE project_id = ? AND evidence_id = ?",
            (project_id, evidence_id),
        ).fetchone()
        if row is None or (revision is not None and row["evidence_revision"] != revision):
            raise OrganizationConflict("unknown or stale milestone evidence")
        return MilestoneEvidence(
            evidence_id=row["evidence_id"], project_id=row["project_id"], milestone_id=row["milestone_id"],
            evidence_revision=row["evidence_revision"], milestone_revision=row["milestone_revision"],
            package_id=row["package_id"], package_revision=row["package_revision"],
            package_decision_id=row["package_decision_id"], submission_ids=json.loads(row["submission_ids"]),
            submission_revisions=json.loads(row["submission_revisions"] or "{}"),
            integration_ids=json.loads(row["integration_ids"]), repository=json.loads(row["repository"]),
            target_ref=row["target_ref"], target_tip=row["target_tip"], checks=json.loads(row["checks"]),
            manual_tests=json.loads(row["manual_tests"]), created_at=row["created_at"],
        )

    def verify_milestone(self, principal, params: VerifyMilestone):
        """Re-observe every approved landing and commit one immutable snapshot."""
        def effect(project):
            milestone = self._milestone(params.project_id, params.milestone_id)
            if milestone.status != "verification" or milestone.revision != params.expected_revision:
                raise OrganizationConflict("milestone is not at the current verification revision")
            package = self._package(params.project_id, params.package_id, params.package_revision)
            if package.milestone_id != milestone.milestone_id:
                raise OrganizationConflict("verification package belongs to a different milestone")
            approval = self._conn.execute(
                "SELECT * FROM package_review_decisions WHERE decision_id = ? AND package_id = ? "
                "AND package_revision = ? AND verdict = 'approve'",
                (params.package_decision_id, package.package_id, package.package_revision),
            ).fetchone()
            if approval is None:
                raise OrganizationConflict("exact Chief package approval is required")
            if self._conn.execute(
                "SELECT 1 FROM package_review_decisions WHERE package_id = ? AND package_revision = ? "
                "AND verdict = 'correct'", (package.package_id, package.package_revision)
            ).fetchone():
                raise OrganizationConflict("package was corrected and is stale")
            required = set(milestone.verification_requirements)
            supplied = {check.requirement for check in params.checks}
            if supplied != required or any(
                    check.source != "runtime" or not check.command for check in params.checks):
                raise OrganizationConflict("all declared verification requirements must pass at this revision")
            if len(supplied) != len(params.checks):
                raise OrganizationConflict("verification requirements must be unique")
            for test in params.manual_tests:
                if test.status != "passed":
                    raise OrganizationConflict("manual verification test failed")
            if set(package.submission_ids) == set() or package.cancelled_task_ids:
                raise OrganizationConflict("cancelled or empty required scope cannot be verified")

            integration_ids, target_tip, repository = [], None, None
            git = VerifiedGit(project.repo_path, executor=self.secure_execution)
            repository = git.identity()
            target_ref = project.metadata.get("integration_target_branch")
            if not isinstance(target_ref, str) or not target_ref.startswith("refs/heads/"):
                raise OrganizationConflict("integration target is not configured")
            target_tip = git.ref(target_ref)
            if not target_tip:
                raise OrganizationConflict("integration target has no tip")
            if any(check.revision != target_tip for check in params.checks):
                raise OrganizationConflict("verification checks are stale for the current target")
            if any(test.revision != target_tip for test in params.manual_tests):
                raise OrganizationConflict("manual tests are stale for the current target")
            runtime_checks = []
            for check in params.checks:
                if self.secure_execution is not None:
                    if check.command != project.metadata.get("verification_command"):
                        raise OrganizationConflict("verification command differs from the configured command")
                    result = git.verify_revision(check.command, target_tip, binding={
                        "operation": "milestone", "params": params.model_dump(mode="json"),
                        "requirement": check.requirement, "submissions": sorted(package.submission_ids),
                    })
                else:
                    result = git.verify_revision(check.command, target_tip)
                if result.get("status") != "passed" or result.get("exit_code") != 0:
                    raise OrganizationConflict(f"runtime verification failed for {check.requirement}")
                runtime_checks.append({**check.model_dump(), "status": "passed", "runtime": result})
            if any(test.source != "human" or test.status != "passed" for test in params.manual_tests):
                raise OrganizationConflict("manual verification attestations must be human and passing")
            accepted, cancelled = self._accepted_projection(params.project_id, milestone.milestone_id)
            if ({item.submission.submission_id for item in accepted} != set(package.submission_ids)
                    or set(cancelled) != set(package.cancelled_task_ids)):
                raise OrganizationConflict("approved package no longer matches current accepted scope")
            for submission_id in package.submission_ids:
                row = self._conn.execute(
                    "SELECT v.*, i.status, i.worker_commit, i.merged_commit, i.target_branch, "
                    "i.verification, i.authorization, i.rollback_ref FROM v2_integration_intents v "
                    "JOIN integrations i USING(integration_id) WHERE v.project_id = ? AND v.submission_id = ?",
                    (params.project_id, submission_id),
                ).fetchone()
                if row is None or row["status"] != "merged":
                    raise OrganizationConflict("every accepted submission needs verified Git landing evidence")
                if row["milestone_revision"] > params.expected_revision or row["target_branch"] != target_ref:
                    raise OrganizationConflict("integration evidence is stale")
                if row["merged_commit"] != row["candidate_commit"] or not row["candidate_commit"]:
                    raise OrganizationConflict("integration candidate evidence is invalid")
                marker = git.ref(f"refs/agent-bridge/verified/{row['integration_id']}")
                if row["candidate_commit"] != row["observed_marker"] or marker != row["candidate_commit"] or not row["observed_tip"]:
                    raise OrganizationConflict("integration target or marker changed since landing")
                verification = json.loads(row["verification"] or "{}")
                if verification.get("status") != "passed" or verification.get("exit_code") != 0:
                    raise OrganizationConflict("integration verification evidence is not passing")
                if self.secure_execution is not None and verification.get("executor") != self.secure_execution.config.backend:
                    raise OrganizationConflict("integration lacks confined verification evidence")
                authorization = json.loads(row["authorization"] or "{}")
                if (authorization.get("package_id") != package.package_id
                        or authorization.get("package_revision") != package.package_revision
                        or authorization.get("submission_revision") != self._conn.execute(
                            "SELECT revision FROM deliverable_submissions WHERE submission_id = ?", (submission_id,)
                        ).fetchone()[0]):
                    raise OrganizationConflict("integration package or submission revision binding is invalid")
                if not git.ancestor(row["candidate_commit"], row["observed_tip"]):
                    raise OrganizationConflict("integrated candidate is not reachable from target")
                if not git.ancestor(row["candidate_commit"], target_tip):
                    raise OrganizationConflict("integrated candidate is not reachable from current target")
                integration_ids.append(row["integration_id"])

            if git.ref(target_ref) != target_tip:
                raise OrganizationConflict("delivery revision changed during verification")

            revision = (self._conn.execute(
                "SELECT COALESCE(MAX(evidence_revision), 0) FROM milestone_verification_evidence WHERE milestone_id = ?",
                (milestone.milestone_id,)).fetchone()[0] + 1)
            submission_revisions = {}
            for submission_id in package.submission_ids:
                submission_row = self._conn.execute(
                    "SELECT revision FROM deliverable_submissions WHERE submission_id = ?", (submission_id,)
                ).fetchone()
                submission_revisions[submission_id] = submission_row[0]
            evidence = MilestoneEvidence(
                evidence_id=f"evidence-{uuid.uuid4().hex}", project_id=params.project_id,
                milestone_id=milestone.milestone_id, evidence_revision=revision,
                milestone_revision=params.expected_revision, package_id=package.package_id,
                package_revision=package.package_revision, package_decision_id=params.package_decision_id,
                submission_ids=list(package.submission_ids), integration_ids=integration_ids,
                submission_revisions=submission_revisions,
                repository=repository, target_ref=target_ref, target_tip=target_tip,
                checks=runtime_checks,
                manual_tests=[test.model_dump() for test in params.manual_tests], created_at=utc_now(),
            )
            self._conn.execute(
                """INSERT INTO milestone_verification_evidence
                   (evidence_id, project_id, milestone_id, evidence_revision, milestone_revision,
                    package_id, package_revision, package_decision_id, submission_ids, integration_ids,
                    repository, target_ref, target_tip, checks, manual_tests, created_at, submission_revisions)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (evidence.evidence_id, evidence.project_id, evidence.milestone_id, evidence.evidence_revision,
                 evidence.milestone_revision, evidence.package_id, evidence.package_revision,
                  evidence.package_decision_id, json.dumps(evidence.submission_ids), json.dumps(evidence.integration_ids),
                  json.dumps(evidence.repository), evidence.target_ref, evidence.target_tip, json.dumps(evidence.checks),
                  json.dumps(evidence.manual_tests), evidence.created_at, json.dumps(evidence.submission_revisions)),
            )
            po = self._assignee(params.product_owner_id, "product_owner", params.project_id)
            self._conn.execute("UPDATE milestones SET status = 'awaiting_operator_acceptance', revision = revision + 1, updated_at = ? WHERE milestone_id = ?",
                               (utc_now(), milestone.milestone_id))
            responsibility = self._assign(principal, params, milestone.milestone_id, "acceptance", po.principal_id,
                                          owner_role="product_owner", evidence_id=evidence.evidence_id,
                                          evidence_revision=evidence.evidence_revision)
            self._audit(principal, params, "milestone.verified", "evidence", evidence.evidence_id,
                        evidence_revision=revision, package_id=package.package_id,
                        package_decision_id=params.package_decision_id, integration_ids=integration_ids)
            self._audit(principal, params, "milestone.transitioned", "milestone", milestone.milestone_id,
                        source="verification", to="awaiting_operator_acceptance", revision=milestone.revision + 1,
                        evidence_id=evidence.evidence_id)
            return VerificationResult(evidence=evidence, responsibility=responsibility,
                                      milestone=self._milestone(params.project_id, milestone.milestone_id))

        return self._mutate("verify_milestone", principal, "chief_engineer", params, effect)

    def _revalidate_evidence(self, evidence):
        project = self._project(evidence.project_id)
        package = self._package(evidence.project_id, evidence.package_id, evidence.package_revision)
        approval = self._conn.execute(
            "SELECT 1 FROM package_review_decisions WHERE decision_id = ? AND package_id = ? "
            "AND package_revision = ? AND verdict = 'approve'",
            (evidence.package_decision_id, package.package_id, package.package_revision),
        ).fetchone()
        if approval is None:
            raise OrganizationConflict("evidence package approval is no longer valid")
        latest = self._conn.execute(
            "SELECT MAX(package_revision) FROM consolidated_packages WHERE milestone_id = ?",
            (evidence.milestone_id,),
        ).fetchone()[0]
        if latest != evidence.package_revision:
            raise OrganizationConflict("evidence package is stale")
        git = VerifiedGit(project.repo_path)
        if git.identity() != evidence.repository:
            raise OrganizationConflict("repository identity changed since verification")
        current_tip = git.ref(evidence.target_ref)
        if current_tip != evidence.target_tip:
            raise OrganizationConflict("target revision changed since verification")
        accepted, cancelled = self._accepted_projection(evidence.project_id, evidence.milestone_id)
        if ({item.submission.submission_id for item in accepted} != set(evidence.submission_ids)
                or cancelled):
            raise OrganizationConflict("accepted scope changed since verification")
        for submission_id in evidence.submission_ids:
            row = self._conn.execute(
                "SELECT v.*, i.status, i.merged_commit, i.target_branch, i.verification, i.authorization "
                "FROM v2_integration_intents v JOIN integrations i USING(integration_id) "
                "WHERE v.project_id = ? AND v.submission_id = ?", (evidence.project_id, submission_id)
            ).fetchone()
            if row is None or row["status"] != "merged" or row["package_decision_id"] != evidence.package_decision_id:
                raise OrganizationConflict("integration evidence binding changed")
            try:
                authorization = json.loads(row["authorization"] or "{}")
            except (TypeError, ValueError) as exc:
                raise OrganizationConflict(f"integration authorization evidence is malformed: {row['authorization']!r}") from exc
            if (authorization.get("package_id") != package.package_id
                    or authorization.get("package_revision") != package.package_revision
                    or authorization.get("submission_revision") != evidence.submission_revisions.get(submission_id)):
                raise OrganizationConflict("integration package or submission revision binding changed")
            if row["milestone_revision"] > evidence.milestone_revision \
                    or row["target_branch"] != evidence.target_ref \
                    or row["candidate_commit"] != row["merged_commit"]:
                raise OrganizationConflict("integration evidence revision is stale")
            submission = self._conn.execute(
                "SELECT revision FROM deliverable_submissions WHERE submission_id = ?", (submission_id,)
            ).fetchone()
            if submission is None or evidence.submission_revisions.get(submission_id) != submission[0]:
                raise OrganizationConflict("submission revision changed since verification")
            marker = git.ref(f"refs/agent-bridge/verified/{row['integration_id']}")
            if marker != row["candidate_commit"] or not git.ancestor(row["candidate_commit"], current_tip):
                raise OrganizationConflict("Git marker or reachability changed since verification")
        if any(check.get("source") != "runtime" or check.get("runtime", {}).get("status") != "passed"
               for check in evidence.checks):
            raise OrganizationConflict("evidence contains no executable passing checks")
        if self.secure_execution is not None and any(
                check.get("runtime", {}).get("executor") != self.secure_execution.config.backend
                or check.get("command") != project.metadata.get("verification_command") for check in evidence.checks):
            raise OrganizationConflict("evidence does not match the current confined verification policy")
        if any(test.get("source") != "human" or test.get("status") != "passed"
               for test in evidence.manual_tests):
            raise OrganizationConflict("manual test attestation is not passing")

    def _accept_milestone(self, principal, params: AcceptanceMutation):
        def effect(_):
            item = self._current(principal, params, kind="acceptance", state="acknowledged")
            evidence = self._evidence(params.project_id, params.evidence_id, params.evidence_revision)
            milestone = self._milestone(params.project_id, item.milestone_id)
            if (evidence.milestone_id != milestone.milestone_id
                    or item.evidence_id != evidence.evidence_id
                    or item.evidence_revision != evidence.evidence_revision):
                raise OrganizationConflict("evidence is not the current milestone revision")
            self._revalidate_evidence(evidence)
            if params.verdict == "correct" and not params.reopen_task_ids:
                raise OrganizationConflict("correction must name authorized work to reopen")
            decision = AcceptanceDecision(
                decision_id=f"accept-{uuid.uuid4().hex}", evidence_id=evidence.evidence_id,
                evidence_revision=evidence.evidence_revision, responsibility_id=item.responsibility_id,
                project_id=params.project_id, milestone_id=milestone.milestone_id, reviewer_id=principal.principal_id,
                verdict=params.verdict, feedback=params.feedback, reopen_task_ids=[], created_at=utc_now(),
            )
            self._conn.execute(
                "INSERT INTO milestone_acceptance_decisions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (decision.decision_id, decision.evidence_id, decision.evidence_revision,
                 decision.responsibility_id, decision.project_id, decision.milestone_id, decision.reviewer_id,
                 decision.verdict, decision.feedback, json.dumps([]), decision.created_at),
            )
            self._change_responsibility(principal, params, item, "completed")
            target = "accepted" if params.verdict == "accept" else "executing"
            self._conn.execute("UPDATE milestones SET status = ?, revision = revision + 1, updated_at = ? WHERE milestone_id = ?",
                               (target, utc_now(), milestone.milestone_id))
            next_item = None
            if params.verdict == "correct":
                allowed = set()
                for submission_id in evidence.submission_ids:
                    row = self._conn.execute(
                        "SELECT task_id FROM deliverable_submissions WHERE submission_id = ?", (submission_id,)
                    ).fetchone()
                    if row:
                        allowed.add(row[0])
                if not set(params.reopen_task_ids) <= allowed or len(set(params.reopen_task_ids)) != len(params.reopen_task_ids):
                    raise OrganizationConflict("correction names work outside the verified evidence package")
                for task_id in params.reopen_task_ids:
                    task = self._conn.execute(
                        "SELECT state FROM tasks WHERE task_id = ? AND project_id = ? AND milestone_id = ?",
                        (task_id, params.project_id, milestone.milestone_id),
                    ).fetchone()
                    if task is None or task[0] != TaskState.COMPLETED.value:
                        raise OrganizationConflict("only completed evidence-backed work can be reopened")
                    submission = self._conn.execute(
                        "SELECT worker_id FROM deliverable_submissions WHERE task_id = ? ORDER BY revision DESC LIMIT 1",
                        (task_id,),
                    ).fetchone()
                    self._conn.execute("UPDATE tasks SET state = 'CHANGES_REQUESTED', updated_at = ? WHERE task_id = ?",
                                       (utc_now(), task_id))
                    self._audit(principal, params, "task.reopened", "task", task_id,
                                source="COMPLETED", to="CHANGES_REQUESTED", evidence_id=evidence.evidence_id)
                    work = self._assign(principal, params, milestone.milestone_id, "work", submission[0], task_id=task_id)
                    next_item = next_item or work
            self._audit(principal, params, "milestone.acceptance_decided", "evidence", evidence.evidence_id,
                        decision_id=decision.decision_id, verdict=params.verdict, target=target)
            self._audit(principal, params, "milestone.transitioned", "milestone", milestone.milestone_id,
                        source="verification", to=target, revision=milestone.revision + 1,
                        evidence_id=evidence.evidence_id, decision_id=decision.decision_id)
            return AcceptanceResult(decision=decision, responsibility=next_item,
                                    milestone=self._milestone(params.project_id, milestone.milestone_id))
        return self._mutate("accept_milestone" if params.verdict == "accept" else "correct_milestone",
                            principal, "product_owner", params, effect)

    def accept_milestone(self, principal, params: AcceptanceMutation):
        if params.verdict != "accept":
            raise ValueError("accept_milestone only accepts")
        return self._accept_milestone(principal, params)

    def correct_milestone(self, principal, params: AcceptanceMutation):
        if params.verdict != "correct":
            raise ValueError("correct_milestone only corrects")
        return self._accept_milestone(principal, params)

    def _communication(self, project_id, communication_id):
        row = self._conn.execute(
            "SELECT c.*, r.acknowledged_at AS receipt_acknowledged_at, "
            "r.acknowledged_by AS receipt_acknowledged_by FROM communications c "
            "LEFT JOIN communication_receipts r USING(communication_id) "
            "WHERE c.project_id = ? AND c.communication_id = ?", (project_id, communication_id)
        ).fetchone()
        if row is None:
            raise KeyError("unknown communication in project")
        return Communication(**dict(row))

    def _intervention_supervisor(self, item, intent):
        if item.owner_role not in {"worker", "engineering_manager"} or item.state not in {"assigned", "acknowledged"}:
            return None
        role = "engineering_manager" if item.owner_role == "worker" and intent == "escalation" else "chief_engineer"
        if role == "engineering_manager":
            row = self._conn.execute("SELECT owner_id FROM engineering_responsibilities WHERE project_id=? AND milestone_id=? "
                                     "AND kind='planning' ORDER BY created_at DESC LIMIT 1",
                                     (item.project_id, item.milestone_id)).fetchone()
            target = self._principals.get(row[0]) if row else None
            return target if target and target.role == role and item.project_id in target.projects else None
        matches = [p for p in self._principals.values() if p.role == role and item.project_id in p.projects]
        return matches[0] if len(matches) == 1 else None

    def refer_responsibility(self, principal, params: ReferResponsibility):
        def effect(_):
            item = self._current(principal, params, owner=False)
            target = self._intervention_supervisor(item, params.intent)
            if target is None:
                raise OrganizationConflict("no unambiguous supervising principal for this intervention")
            event = self._store._insert_event(
                kind="v2.responsibility.referred", entity_type="responsibility", entity_id=item.responsibility_id,
                project_id=item.project_id, payload={"actor": principal.principal_id, "request_id": params.request_id,
                    "intent": params.intent, "revision": item.revision, "recipient_id": target.principal_id,
                    "instructions": params.instructions})
            return self.send_communication(principal, SendCommunication(
                project_id=item.project_id, request_id=params.request_id, related_event_id=event,
                idempotency_key=f"referral:{event}", recipient_id=target.principal_id,
                communication_type=f"operator_{params.intent}", content=params.instructions,
                milestone_id=item.milestone_id, task_id=item.task_id, responsibility_id=item.responsibility_id,
            ), _within_mutation=True)
        return self._mutate("refer_responsibility", principal, "product_owner", params, effect, allow_suspended=True, notify=False)

    def send_communication(self, principal, params: SendCommunication, *, _within_mutation=False):
        def effect(_):
            recipient = self._principals.get(params.recipient_id)
            self._authorize(recipient, recipient.role if recipient else "", params.project_id)
            event = self._conn.execute(
                "SELECT id FROM events WHERE id = ? AND project_id = ? AND kind LIKE 'v2.%'",
                (params.related_event_id, params.project_id),
            ).fetchone()
            if event is None:
                raise OrganizationConflict("communication must reference an actual V2 engineering event")
            if params.milestone_id is not None:
                self._milestone(params.project_id, params.milestone_id)
            if params.task_id is not None and self._conn.execute(
                    "SELECT 1 FROM tasks WHERE project_id = ? AND task_id = ?", (params.project_id, params.task_id)
            ).fetchone() is None:
                raise OrganizationConflict("communication task is outside the project")
            if params.responsibility_id is not None:
                self._responsibility(params.project_id, params.responsibility_id)
            if params.evidence_id is not None:
                self._evidence(params.project_id, params.evidence_id)
            existing = self._conn.execute(
                "SELECT communication_id FROM communications WHERE project_id = ? AND sender_id = ? AND idempotency_key = ?",
                (params.project_id, principal.principal_id, params.idempotency_key),
            ).fetchone()
            if existing is not None:
                return self._communication(params.project_id, existing[0])
            now = utc_now()
            communication = Communication(
                communication_id=f"comm-{uuid.uuid4().hex}", project_id=params.project_id,
                sender_id=principal.principal_id, recipient_id=recipient.principal_id,
                milestone_id=params.milestone_id, task_id=params.task_id,
                communication_type=params.communication_type, content=params.content,
                responsibility_id=params.responsibility_id, evidence_id=params.evidence_id,
                related_event_id=params.related_event_id, idempotency_key=params.idempotency_key,
                delivery_state="pending", attempts=0, created_at=now,
            )
            self._conn.execute(
                """INSERT INTO communications
                   (communication_id, project_id, sender_id, recipient_id, milestone_id, task_id,
                    communication_type, content, responsibility_id, evidence_id, related_event_id,
                    idempotency_key, delivery_state, attempts, last_error, created_at, delivered_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0, NULL, ?, NULL)""",
                (communication.communication_id, communication.project_id, communication.sender_id,
                 communication.recipient_id, communication.milestone_id, communication.task_id,
                 communication.communication_type, communication.content, communication.responsibility_id,
                 communication.evidence_id, communication.related_event_id, communication.idempotency_key, now),
            )
            self._conn.execute(
                "INSERT INTO communication_receipts (receipt_id, communication_id, recipient_id, created_at) VALUES (?, ?, ?, ?)",
                (f"receipt-{uuid.uuid4().hex}", communication.communication_id, recipient.principal_id, now),
            )
            self._audit(principal, params, "communication.created", "communication", communication.communication_id,
                        recipient_id=recipient.principal_id, related_event_id=params.related_event_id)
            return communication
        if _within_mutation:
            return effect(None)
        return self._mutate("send_communication", principal,
                            {"chief_engineer", "engineering_manager", "worker", "product_owner", "runtime_service"},
                            params, effect)

    def deliver_communication(self, principal, params: DeliverCommunication):
        def effect(_):
            communication = self._communication(params.project_id, params.communication_id)
            if communication.delivery_state == "delivered":
                return communication
            if params.outcome == "delivered":
                self._conn.execute(
                    "UPDATE communications SET delivery_state = 'delivered', attempts = attempts + 1, "
                    "last_error = NULL, delivered_at = ? WHERE communication_id = ?",
                    (utc_now(), communication.communication_id),
                )
            else:
                self._conn.execute(
                    "UPDATE communications SET delivery_state = ?, attempts = attempts + 1, last_error = ? "
                    "WHERE communication_id = ?",
                    (params.outcome, params.error, communication.communication_id),
                )
            self._audit(principal, params, "communication.delivery", "communication", communication.communication_id,
                        outcome=params.outcome, error=params.error)
            return self._communication(params.project_id, communication.communication_id)
        return self._mutate("deliver_communication", principal, "runtime_service", params, effect,
                            allow_suspended=True)

    def acknowledge_communication(self, principal, params: AcknowledgeCommunication):
        def effect(_):
            communication = self._communication(params.project_id, params.communication_id)
            if communication.recipient_id != principal.principal_id:
                raise PermissionError("only the actual recipient can acknowledge delivery")
            if communication.delivery_state != "delivered":
                raise OrganizationConflict("communication delivery is not acknowledged by the runtime")
            now = utc_now()
            self._conn.execute(
                "UPDATE communication_receipts SET acknowledged_at = COALESCE(acknowledged_at, ?), "
                "acknowledged_by = COALESCE(acknowledged_by, ?) WHERE communication_id = ?",
                (now, principal.principal_id, communication.communication_id),
            )
            self._audit(principal, params, "communication.acknowledged", "communication",
                        communication.communication_id)
            return self._communication(params.project_id, communication.communication_id)
        return self._mutate("acknowledge_communication", principal,
                            {"chief_engineer", "engineering_manager", "worker", "product_owner"}, params, effect)

    def communication_list(self, principal, params: CommunicationListQuery):
        self._authorize(principal, {"chief_engineer", "engineering_manager", "worker", "product_owner", "runtime_service"},
                        params.project_id)
        with self._transaction(write=False):
            rows = self._conn.execute(
                "SELECT communication_id FROM communications WHERE project_id = ? "
                "AND (sender_id = ? OR recipient_id = ? OR ? = 'runtime_service') "
                "AND communication_id > ? ORDER BY communication_id LIMIT ?",
                (params.project_id, principal.principal_id, principal.principal_id, principal.role,
                 params.after or "", params.limit + 1),
            ).fetchall()
            communications = [self._communication(params.project_id, row[0]) for row in rows[:params.limit]]
            return CommunicationListResult(
                communications=communications,
                next_cursor=rows[params.limit - 1][0] if len(rows) > params.limit else None,
            )

    def _integration_binding(self, principal, params, decision_id, submission_id, milestone_revision):
        decision = self._conn.execute(
            "SELECT d.*, p.milestone_id FROM package_review_decisions d JOIN consolidated_packages p "
            "ON p.package_id = d.package_id WHERE d.decision_id = ? AND p.project_id = ?",
            (decision_id, params.project_id),
        ).fetchone()
        if decision is None or decision["verdict"] != "approve":
            raise OrganizationConflict("an exact Chief package approval is required")
        self._authorize(principal, "chief_engineer", params.project_id, decision["reviewer_id"])
        package = self._package(params.project_id, decision["package_id"], decision["package_revision"])
        milestone = self._milestone(params.project_id, package.milestone_id)
        latest = self._conn.execute(
            "SELECT MAX(package_revision) FROM consolidated_packages WHERE milestone_id = ?", (milestone.milestone_id,),
        ).fetchone()[0]
        if (milestone.status != "verification" or milestone.revision != milestone_revision
                or package.package_revision != latest):
            raise OrganizationConflict("stale milestone or package approval")
        accepted, cancelled = self._accepted_projection(params.project_id, milestone.milestone_id)
        ids = {item.submission.submission_id for item in accepted}
        if (ids != set(package.submission_ids) or ids != set(package.decision_ids)
                or set(cancelled) != set(package.cancelled_task_ids) or submission_id not in ids):
            raise OrganizationConflict("submission is not in the exact current approved set")
        submission = next(item.submission for item in accepted if item.submission.submission_id == submission_id)
        task = self._conn.execute("SELECT * FROM tasks WHERE task_id = ?", (submission.task_id,)).fetchone()
        if task["state"] != TaskState.AWAITING_INTEGRATION.value:
            raise OrganizationConflict("task is not awaiting integration")
        if self._conn.execute(
            "SELECT 1 FROM task_deps d JOIN tasks t ON t.task_id = d.depends_on "
            "WHERE d.task_id = ? AND t.state != 'COMPLETED'", (submission.task_id,),
        ).fetchone():
            raise OrganizationConflict("task dependencies are not integrated")
        return package, submission, TaskStore._row_to_task(task)

    def request_integration(self, principal, params: RequestIntegration):
        def effect(project):
            package, submission, task = self._integration_binding(
                principal, params, params.package_decision_id, params.submission_id, params.expected_revision,
            )
            if (package.package_id, package.package_revision, package.milestone_id) != (
                    params.package_id, params.package_revision, params.milestone_id):
                raise OrganizationConflict("approval does not bind the requested package")
            base = submission.git_base or params.source_base
            if not submission.artifact_ref.startswith("git:") or not base:
                raise OrganizationConflict("submission has no exact Git source and base")
            if params.source_base is not None and params.source_base != base:
                raise OrganizationConflict("requested base does not match immutable submission")
            if self._conn.execute(
                "SELECT 1 FROM v2_integration_intents v JOIN integrations i USING(integration_id) "
                "WHERE v.submission_id = ? AND i.status IN ('v2_requested', 'v2_landing', 'v2_unknown', 'merged')",
                (submission.submission_id,),
            ).fetchone():
                raise OrganizationConflict("task already has an integration intent or outcome to reconcile")
            branch = project.metadata.get("integration_target_branch")
            command = project.metadata.get("verification_command")
            if not isinstance(branch, str) or not branch.startswith("refs/heads/"):
                raise OrganizationConflict("configure an operator-owned full integration target branch")
            if not IntegrationExecutor._verification_configured(project.metadata):
                raise OrganizationConflict("configure an operator-owned verification command")
            git = VerifiedGit(project.repo_path)
            if git.path != VerifiedGit(task.repo_path).path:
                raise OrganizationConflict("task repository does not match its project")
            try:
                git.run("check-ref-format", branch)
                identity = git.identity()
            except IntegrationPrecheckError as exc:
                raise OrganizationConflict(exc.reason) from exc
            iid = f"v2int-{uuid.uuid4().hex}"
            self._conn.execute(
                """INSERT INTO integrations (integration_id, task_id, status, base, decided_by, created_at,
                   worker_commit, target_branch, review_ref, authorization, rollback_ref)
                   VALUES (?, ?, 'v2_requested', ?, ?, ?, ?, ?, ?, ?, ?)""",
                (iid, task.task_id, base, principal.principal_id, utc_now(),
                 submission.artifact_ref[4:], branch, params.package_decision_id,
                 json.dumps({"mode": "v2_chief", "package_id": package.package_id,
                             "package_revision": package.package_revision, "milestone_id": package.milestone_id,
                             "submission_revision": submission.revision, "authorized_files": task.authorized_files}),
                 params.target_tip),
            )
            self._conn.execute(
                """INSERT INTO v2_integration_intents (integration_id, project_id, task_id, package_decision_id,
                   submission_id, milestone_revision, repository, verification_command, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (iid, params.project_id, task.task_id, params.package_decision_id, submission.submission_id,
                 params.expected_revision, json.dumps(identity), command, utc_now()),
            )
            self._audit(principal, params, "integration.requested", "integration", iid,
                        package_decision_id=params.package_decision_id, submission_id=submission.submission_id)
            return self._integration_record(params.project_id, iid)[0]

        return self._mutate("request_integration", principal, "chief_engineer", params, effect)

    def configure_integration(self, principal, params: ConfigureIntegration):
        def effect(project):
            if project.metadata.get("activation_enabled") is not True and not self._conn.execute(
                    "SELECT 1 FROM milestones WHERE project_id = ? AND lifecycle = 'v2'", (params.project_id,)).fetchone():
                raise OrganizationConflict("integration configuration requires a V2 milestone or project activation opt-in")
            if not params.target_branch.startswith("refs/heads/"):
                raise ValueError("target_branch must be a full refs/heads/ name")
            try:
                git = VerifiedGit(project.repo_path)
                git.run("check-ref-format", params.target_branch)
            except IntegrationPrecheckError as exc:
                raise ValueError("invalid Git target branch") from exc
            if not git.ref(params.target_branch):
                raise ValueError("delivery branch does not exist")
            metadata = project.metadata | {"integration_target_branch": params.target_branch,
                                            "verification_command": params.verification_command}
            if params.autonomous_integration is not None:
                metadata["autonomous_integration"] = params.autonomous_integration
            if not IntegrationExecutor._verification_configured(metadata):
                raise ValueError("verification_command must parse as a command")
            if self._conn.execute("SELECT 1 FROM v2_integration_intents WHERE project_id = ?", (params.project_id,)).fetchone():
                raise OrganizationConflict("integration policy is fixed once an intent exists")
            self._conn.execute("UPDATE projects SET metadata = ? WHERE project_id = ?",
                               (json.dumps(metadata), params.project_id))
            self._audit(principal, params, "integration.configured", "project", params.project_id,
                        target_branch=params.target_branch, autonomous_integration=metadata.get("autonomous_integration", False))
            return self._project(params.project_id)

        return self._mutate("configure_integration", principal, "runtime_service", params, effect)

    def _integration_record(self, project_id, iid):
        row = self._conn.execute(
            "SELECT * FROM v2_integration_intents WHERE project_id = ? AND integration_id = ?", (project_id, iid),
        ).fetchone()
        if row is None:
            raise KeyError("unknown V2 integration in project")
        integration = self._conn.execute("SELECT * FROM integrations WHERE integration_id = ?", (iid,)).fetchone()
        record = VerifiedIntegrationResult(
            integration=TaskStore._row_to_integration(integration), package_decision_id=row["package_decision_id"],
            submission_id=row["submission_id"], milestone_revision=row["milestone_revision"],
            repository=json.loads(row["repository"]), candidate_commit=row["candidate_commit"],
            observed_tip=row["observed_tip"], observed_marker=row["observed_marker"], updated_at=row["updated_at"],
        )
        return record, row["verification_command"]

    def integration_status(self, principal, params: IntegrationQuery):
        self._authorize(principal, {"chief_engineer", "product_owner"}, params.project_id)
        with self._transaction(write=False):
            return self._integration_record(params.project_id, params.integration_id)[0]

    def _integration_gate(self, principal, params, record, command, *, landing):
        project = self._project(params.project_id)
        integration = record.integration
        _, submission, task = self._integration_binding(
            principal, params, record.package_decision_id, record.submission_id, record.milestone_revision,
        )
        if (task.task_id != integration.task_id or submission.git_base not in {None, integration.base}
                or submission.artifact_ref != f"git:{integration.worker_commit}"):
            raise OrganizationConflict("integration source binding changed")
        if landing and project.metadata.get("execution_suspended"):
            raise OrganizationConflict("project execution is suspended")
        if not landing:
            return
        if (project.metadata.get("integration_target_branch") != integration.target_branch
                or project.metadata.get("verification_command") != command
                or str(VerifiedGit(project.repo_path).path) != record.repository["path"]
                or str(VerifiedGit(task.repo_path).path) != record.repository["path"]
                or task.authorized_files != integration.authorization["authorized_files"]):
            raise OrganizationConflict("integration policy or repository binding changed")

    def _integration_outcome(self, principal, params, status, *, candidate=None, verification=None,
                             failure=None, note=None, tip=None, marker=None):
        iid = params.integration_id
        self._conn.execute(
            """UPDATE integrations SET status = ?, merged_commit = ?, failure_class = ?, conflict_notes = ?,
               verification = COALESCE(?, verification) WHERE integration_id = ?""",
            (status, candidate if status == "merged" else None, failure, note,
             json.dumps(verification) if verification is not None else None, iid),
        )
        self._conn.execute(
            """UPDATE v2_integration_intents SET candidate_commit = COALESCE(?, candidate_commit),
               observed_tip = ?, observed_marker = ?, updated_at = ? WHERE integration_id = ?""",
            (candidate, tip, marker, utc_now(), iid),
        )
        result, _ = self._integration_record(params.project_id, iid)
        if status == "merged":
            changed = self._conn.execute(
                "UPDATE tasks SET state = 'COMPLETED', updated_at = ? WHERE task_id = ? AND state = 'AWAITING_INTEGRATION'",
                (utc_now(), result.integration.task_id),
            ).rowcount
            if changed != 1:
                raise OrganizationConflict("task left integration gate")
            self._audit(principal, params, "task.transitioned", "task", result.integration.task_id,
                        source="AWAITING_INTEGRATION", to="COMPLETED", integration_id=iid)
        self._audit(principal, params, "integration." + status.removeprefix("v2_"), "integration", iid,
                    candidate_commit=result.candidate_commit, failure_class=failure, observed_tip=tip,
                    observed_marker=marker)
        return result

    def _package_records(self, project_id, package_id, package_revision):
        """Return every intent belonging to one approved package."""
        rows = self._conn.execute(
            "SELECT v.integration_id FROM v2_integration_intents v "
            "JOIN integrations i USING(integration_id) "
            "WHERE v.project_id = ? AND json_extract(i.authorization, '$.package_id') = ? "
            "AND json_extract(i.authorization, '$.package_revision') = ? "
            "ORDER BY v.submission_id", (project_id, package_id, package_revision),
        ).fetchall()
        return [self._integration_record(project_id, row[0])[0] for row in rows]

    def _run_package_integration(self, principal, params, fd, ownership_guard, record, command):
        """Integrate all exact sources in an approved package as one candidate."""
        integration = record.integration
        package_id = integration.authorization["package_id"]
        package_revision = integration.authorization["package_revision"]
        package = self._package(params.project_id, package_id, package_revision)
        records = self._package_records(params.project_id, package_id, package_revision)
        if {r.submission_id for r in records} != set(package.submission_ids):
            raise OrganizationConflict("approved package does not have one integration intent per submission")
        if any(r.integration.status not in {"v2_requested", "merged"} for r in records):
            return record
        if any(r.integration.target_branch != integration.target_branch
               or (r.integration.status == "v2_requested" and
                   r.integration.rollback_ref != integration.rollback_ref) for r in records):
            raise OrganizationConflict("package integration intents do not share one delivery tip")

        git = VerifiedGit(record.repository["path"], executor=self.secure_execution)
        if git.identity() != record.repository:
            raise IntegrationPrecheckError("repository identity changed")
        git.require_target(integration.target_branch, integration.rollback_ref)
        sources, authorized = [], set()
        for item in records:
            source = item.integration.worker_commit
            files = item.integration.authorization["authorized_files"]
            if git.ancestor(source, integration.rollback_ref):
                paths = git.check_candidate_paths(item.integration.base, source, files)
            else:
                paths = git.validate_source(source, item.integration.base, integration.rollback_ref, files)
                sources.append(source)
            authorized.update(paths)
        with git.staged_package(
            sources, integration.rollback_ref, sorted(authorized),
            f"Agent Bridge V2 verified package integration {package_id}",
        ) as staged:
            staging, candidate, landed_paths = staged
            binding = {"operation": "package_integration", "project": params.project_id,
                       "package": package_id, "package_revision": package_revision,
                       "submissions": sorted(package.submission_ids)}
            verification = git.verify(command, staging, candidate, binding=binding) \
                if self.secure_execution is not None else git.verify(command, staging, candidate)
            verification.update(source_paths=sorted(authorized), landed_paths=landed_paths,
                                package_id=package_id, package_revision=package_revision)
            with self._transaction(write=True):
                if verification.get("status") != "passed":
                    return self._integration_outcome(
                        principal, params, "verification_failed", candidate=candidate,
                        failure="verification", verification=verification)
                for item in records:
                    if item.integration.status != "v2_requested":
                        continue
                    self._integration_outcome(
                        principal, params.model_copy(update={"integration_id": item.integration.integration_id}),
                        "v2_landing", candidate=candidate, verification=verification)
            if not ownership_guard():
                raise OrganizationConflict("runtime ownership lost")
            git.require_target(integration.target_branch, integration.rollback_ref)
            markers = [f"refs/agent-bridge/verified/{item.integration.integration_id}" for item in records]
            landed = git.land_package(integration.target_branch, integration.rollback_ref, candidate, markers, fd)
            if landed.returncode != 0:
                with self._transaction(write=True):
                    return self._integration_outcome(principal, params, "v2_unknown",
                                                     failure="landing_unknown", note="package landing CAS failed")
            with self._transaction(write=True):
                results = []
                for item in records:
                    if item.integration.status != "v2_requested":
                        continue
                    results.append(self._integration_outcome(
                        principal, params.model_copy(update={"integration_id": item.integration.integration_id}),
                        "merged", candidate=candidate, verification=verification,
                        tip=candidate, marker=candidate))
                return next(result for result in results if result.integration.integration_id == integration.integration_id)

    def retry_failed_integration(self, principal, project_id, integration_id):
        """Reopen one failed package intent without creating a duplicate intent."""
        self._authorize(principal, "chief_engineer", project_id)
        with self._transaction(write=True):
            record, _ = self._integration_record(project_id, integration_id)
            if record.integration.status != "verification_failed":
                return record
            history = record.integration.verification or {}
            history = {"previous": history, "reason": "package recovery"}
            target = VerifiedGit(record.repository["path"]).ref(record.integration.target_branch)
            if not target:
                raise OrganizationConflict("delivery target has no tip for package recovery")
            self._conn.execute(
                "UPDATE integrations SET status='v2_requested', merged_commit=NULL, "
                "conflict_notes=NULL, failure_class=NULL, verification=?, rollback_ref=?, "
                "authorization=json_set(authorization, '$.package_recovery', 1) WHERE integration_id=?",
                (json.dumps(history), target, integration_id),
            )
            self._store._insert_event(
                kind="v2.integration.retried", entity_type="integration", entity_id=integration_id,
                project_id=project_id, payload={"actor": principal.principal_id,
                                                "reason": "recover approved package"},
            )
            return self._integration_record(project_id, integration_id)[0]

    def _delivery_failure(self, project, milestone):
        record = self._conn.execute(
            "SELECT id, payload FROM events WHERE project_id=? AND entity_id=? "
            "AND kind='v2.delivery.failed' ORDER BY id DESC LIMIT 1",
            (project.project_id, milestone.milestone_id),
        ).fetchone()
        if not record:
            return None
        failure = json.loads(record["payload"])
        if failure["milestone_revision"] != milestone.revision or milestone.status != "verification":
            return None
        retry = self._conn.execute(
            "SELECT id FROM events WHERE project_id=? AND entity_id=? AND kind='v2.delivery.retry_requested' "
            "AND json_extract(payload, '$.decision_id')=? LIMIT 1",
            (project.project_id, milestone.milestone_id, failure["decision_id"]),
        ).fetchone()
        retryable = failure["retryable"] and bool(project.metadata.get("autonomous_integration")) \
            and not project.metadata.get("execution_suspended") and not retry
        return {**failure, "failure_event_id": record["id"], "retry_available": bool(retryable),
                "retry_event_id": retry["id"] if retry else None}

    def retry_delivery(self, principal, params: RetryDelivery):
        def effect(project):
            milestone = self._milestone(params.project_id, params.milestone_id)
            failure = self._delivery_failure(project, milestone)
            if (milestone.revision != params.expected_revision or not failure
                    or failure["failure_event_id"] != params.failure_event_id or not failure["retry_available"]):
                raise OrganizationConflict("no current retryable delivery failure, or the one recovery attempt was already authorized")
            event_id = self._store._insert_event(kind="v2.delivery.retry_requested", entity_type="milestone",
                entity_id=milestone.milestone_id, project_id=project.project_id,
                payload={**failure, "actor": principal.principal_id, "request_id": params.request_id, "reason": params.reason})
            return DeliveryRetryReceipt(milestone_id=milestone.milestone_id, retry_event_id=event_id)
        return self._mutate("retry_delivery", principal, "product_owner", params, effect)

    def _observe_integration(self, principal, params, git, record):
        """Called only under the write transaction; never writes to Git."""
        integration = record.integration
        candidate = record.candidate_commit
        tip = marker = None
        try:
            if git.identity() != record.repository:
                raise IntegrationPrecheckError("repository identity changed")
            tip = git.ref(integration.target_branch)
            marker = git.ref(f"refs/agent-bridge/verified/{integration.integration_id}")
            evidence = integration.verification or {}
            if (candidate and marker == candidate and tip and git.ancestor(candidate, tip)
                    and evidence.get("exit_code") == 0 and evidence.get("status") == "passed"
                    and evidence.get("merge_commit") == candidate):
                return self._integration_outcome(principal, params, "merged", candidate=candidate, tip=tip, marker=marker)
            note = "target does not prove that the exact verified candidate landed"
        except IntegrationPrecheckError as exc:
            note = exc.reason
        else:
            if params.abandon_unobserved and tip == integration.rollback_ref and marker is None:
                if self._project(params.project_id).metadata.get("execution_suspended"):
                    raise OrganizationConflict("project execution is suspended")
                return self._integration_outcome(principal, params, "failed", failure="abandoned_unobserved",
                                                 note="Chief abandoned an unobserved attempt; no Git update repeated",
                                                 tip=tip)
        if integration.status == "v2_unknown" and (tip, marker, note) == (
                record.observed_tip, record.observed_marker, integration.conflict_notes):
            return record
        return self._integration_outcome(principal, params, "v2_unknown", failure="landing_unknown", note=note,
                                         tip=tip, marker=marker)

    def run_integration(self, principal, params: RunIntegration, *, ownership_guard=lambda: True):
        self._authorize(principal, "chief_engineer", params.project_id)
        # Cross-connection/process serialization. The landing child inherits this
        # lock, so recovery cannot race a surviving update-ref after parent death.
        lock_path = os.path.realpath(self._store.db_path) + ".v2-git.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise OrganizationConflict("a V2 integration is already running") from exc
            return self._run_integration_locked(principal, params, fd, ownership_guard)
        finally:
            os.close(fd)

    def _run_integration_locked(self, principal, params, fd, ownership_guard):
        package_integration = False
        with self._transaction(write=True):
            record, command = self._integration_record(params.project_id, params.integration_id)
            integration = record.integration
            self._authorize(principal, "chief_engineer", params.project_id, integration.decided_by)
            git = VerifiedGit(record.repository["path"], executor=self.secure_execution)
            if integration.status in {"v2_landing", "v2_unknown"}:
                self._integration_gate(principal, params, record, command, landing=False)
                return self._observe_integration(principal, params, git, record)
            if integration.status != "v2_requested":
                return record
            if params.abandon_unobserved:
                raise OrganizationConflict("only an ambiguous landing can be abandoned")
            self._integration_gate(principal, params, record, command, landing=True)
            if integration.authorization.get("package_id"):
                package_records = self._package_records(
                    params.project_id, integration.authorization["package_id"],
                    integration.authorization["package_revision"],
                )
                pending_package = all(item.integration.status == "v2_requested" for item in package_records)
                recovery_package = any(
                    item.integration.authorization.get("package_recovery")
                    for item in package_records
                )
                package_integration = (
                    len(package_records) > 1
                    and any(item.integration.status == "v2_requested" for item in package_records)
                    and all(item.integration.status in {"v2_requested", "merged"}
                            for item in package_records)
                    and (pending_package or recovery_package)
                )

        try:
            if package_integration:
                return self._run_package_integration(principal, params, fd, ownership_guard, record, command)
            if git.identity() != record.repository:
                raise IntegrationPrecheckError("repository identity changed")
            git.require_target(integration.target_branch, integration.rollback_ref)
            files = integration.authorization["authorized_files"]
            source_paths = git.validate_source(integration.worker_commit, integration.base, integration.rollback_ref, files)
            with git.staged(integration.worker_commit, integration.rollback_ref, files,
                            f"Agent Bridge V2 verified integration {integration.integration_id}") as staged:
                staging, candidate, landed_paths = staged
                if self.secure_execution is None:
                    verification = git.verify(command, staging, candidate)
                else:
                    verification = git.verify(command, staging, candidate, binding={
                        "operation": "integration", "project": params.project_id,
                        "integration": integration.integration_id, "approval": record.package_decision_id,
                        "submission": record.submission_id, "authorization": integration.authorization,
                        "milestone_revision": record.milestone_revision,
                    })
                verification.update(source_paths=source_paths, landed_paths=landed_paths)
                with self._transaction(write=True):
                    if verification["status"] != "passed":
                        return self._integration_outcome(principal, params, "verification_failed", candidate=candidate,
                                                         failure="verification", verification=verification)
                    self._integration_gate(principal, params, record, command, landing=True)
                    self._integration_outcome(principal, params, "v2_landing", candidate=candidate, verification=verification)

                # The checkpoint must commit before any target ref update. This
                # short second transaction orders live landing against suspension.
                return self._land_integration(principal, params, git, fd, ownership_guard)
        except IntegrationPrecheckError as exc:
            with self._transaction(write=True):
                current, _ = self._integration_record(params.project_id, params.integration_id)
                if current.integration.status != "v2_requested":
                    raise
                return self._integration_outcome(principal, params, "conflict" if exc.failure_class == "conflict" else "failed",
                                                 failure=exc.failure_class, note=exc.reason)

    def _land_integration(self, principal, params, git, fd, ownership_guard):
        with self._transaction(write=True):
            record, command = self._integration_record(params.project_id, params.integration_id)
            integration = record.integration
            try:
                self._integration_gate(principal, params, record, command, landing=True)
                if not ownership_guard():
                    raise OrganizationConflict("runtime ownership lost")
                if git.identity() != record.repository:
                    raise IntegrationPrecheckError("repository identity changed")
                git.require_target(integration.target_branch, integration.rollback_ref)
            except (OrganizationConflict, IntegrationPrecheckError) as exc:
                failure = exc.failure_class if isinstance(exc, IntegrationPrecheckError) else "authorization"
                return self._integration_outcome(principal, params, "failed", failure=failure, note=str(exc))
            try:
                git.land(integration.target_branch, integration.rollback_ref, record.candidate_commit,
                         f"refs/agent-bridge/verified/{integration.integration_id}", fd)
            except IntegrationPrecheckError:
                # A timeout or an unexpected exit is not evidence of non-landing.
                pass
            return self._observe_integration(principal, params, git, record)
