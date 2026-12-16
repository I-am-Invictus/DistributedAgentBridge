"""Authoritative deterministic milestone workflow on the runtime database."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import uuid
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from .models import Milestone, Project, utc_now
from .taskstore import TaskStore


class OrganizationConflict(ValueError):
    """A well-formed operation conflicts with current durable state."""


Identifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
Revision = Annotated[int, Field(ge=1, le=2**63 - 1)]


class ProjectQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    project_id: Identifier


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


class SetSuspension(Mutation):
    suspended: bool
    reason: Text
    expected_revision: int = Field(ge=0, le=2**63 - 1)


class MilestoneResult(BaseModel):
    milestone: Milestone
    depends_on: list[str]


class Organization:
    def __init__(self, store, principals=()):
        self._store = store
        self._conn = store.connection
        self._principals = {p.principal_id: p for p in principals}

    def _authorize(self, principal, role, project_id, owner=None):
        from .runtime.identity import EngineeringPrincipal, authorize

        if (not isinstance(principal, EngineeringPrincipal)
                or self._principals.get(principal.principal_id) is not principal):
            raise PermissionError("unbound engineering principal")
        authorize(principal, roles=frozenset({role}), project_id=project_id, assignment_owner=owner)

    @contextmanager
    def _transaction(self, *, write):
        with self._store.lock:
            self._conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            with self._conn:
                yield

    def _mutate(self, op, principal, role, params, effect, *, allow_suspended=False):
        self._authorize(principal, role, params.project_id)
        key = (principal.principal_id, params.project_id, params.request_id)
        fingerprint = hashlib.sha256(json.dumps(
            [op, params.model_dump(mode="json")], sort_keys=True, separators=(",", ":")
        ).encode()).hexdigest()
        with self._transaction(write=True):
            project = self._project(params.project_id)
            previous = self._conn.execute(
                "SELECT fingerprint, result FROM organization_requests "
                "WHERE principal_id = ? AND project_id = ? AND request_id = ?", key,
            ).fetchone()
            if previous is not None:
                if fingerprint != previous["fingerprint"]:
                    raise OrganizationConflict("request_id already used for a different mutation")
                return json.loads(previous["result"])
            if not allow_suspended and project.metadata.get("execution_suspended"):
                raise OrganizationConflict("project execution is suspended")
            result = effect(project)
            self._conn.execute(
                "INSERT INTO organization_requests VALUES (?, ?, ?, ?, ?)",
                (*key, fingerprint, result.model_dump_json()),
            )
            return result.model_dump(mode="json")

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
                "role": principal.role, "request_id": params.request_id, **payload},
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
            if params.target == "planning":
                if any(self._milestone(project.project_id, dep).status != "accepted" for dep in dependencies):
                    raise OrganizationConflict("milestone dependencies are not accepted")
                if self._conn.execute(
                    "SELECT 1 FROM milestones WHERE project_id = ? AND lifecycle = 'v2' "
                    "AND status NOT IN ('planned', 'ready', 'accepted', 'cancelled')",
                    (project.project_id,),
                ).fetchone():
                    raise OrganizationConflict("project already has an active V2 milestone")
            self._conn.execute(
                "UPDATE milestones SET status = ?, revision = revision + 1, updated_at = ? WHERE milestone_id = ?",
                (params.target, utc_now(), milestone.milestone_id),
            )
            self._audit(principal, params, "milestone.transitioned", "milestone", milestone.milestone_id,
                        source=milestone.status, to=params.target, revision=milestone.revision + 1, reason=params.reason)
            return MilestoneResult(milestone=self._milestone(project.project_id, milestone.milestone_id),
                                   depends_on=dependencies)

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
