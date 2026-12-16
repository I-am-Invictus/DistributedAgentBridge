"""Phase A: additive milestone-domain model and store tests.

Covers the extended ``Milestone`` record (objective, scope, exclusions, owner,
acceptance policy, priority, required deliverables, verification requirements)
at the model and persistence layers: safe legacy defaults, full-field
round-trip, empty-list-as-NULL storage, preservation across status updates and
listing, and defensive conversion of a pre-migration raw row. The extension is
strictly additive — every new field has a safe default and no existing field or
behavior changes.
"""

import sqlite3

import pytest

from agent_bridge.jobs import JobManager
from agent_bridge.models import Milestone
from agent_bridge.taskstore import TaskStore
from agent_bridge.tasks import TaskManager


@pytest.fixture()
def task_store(store):
    return TaskStore(store)


@pytest.fixture()
def tasks(task_store, manager):
    return TaskManager(task_store, manager)


@pytest.fixture()
def project(tasks):
    return tasks.create_project("phase-a", "/repo/phase-a")


# ------------------------------------------------------------- model defaults


def test_milestone_model_defaults_are_safe():
    """A minimally-constructed Milestone carries the safe legacy defaults and
    fabricates nothing."""
    m = Milestone(milestone_id="m1", project_id="p1", title="t")
    assert m.status == "draft"
    assert m.plan_ref is None
    assert m.objective is None
    assert m.scope == []
    assert m.exclusions == []
    assert m.owner is None
    assert m.acceptance_policy == "manual"
    assert m.priority is None
    assert m.required_deliverables == []
    assert m.verification_requirements == []
    assert m.created_at  # populated by default factory


def test_milestone_list_defaults_are_independent():
    """Two milestones do not share mutable list defaults."""
    a = Milestone(milestone_id="a", project_id="p", title="a")
    b = Milestone(milestone_id="b", project_id="p", title="b")
    a.scope.append("x")
    assert b.scope == []


def test_milestone_requirements_fail_closed_until_gates_exist(tasks, project, legacy_milestone):
    milestone = legacy_milestone(tasks.store, project.project_id, "guarded", required_deliverables=["code"])
    with pytest.raises(ValueError, match="evidence gates"):
        tasks.set_milestone_status(milestone.milestone_id, "done")
    assert tasks.store.get_milestone(milestone.milestone_id).status == "draft"
    with pytest.raises(ValueError, match="only manual"):
        tasks.create_milestone(project.project_id, "automatic", acceptance_policy="automatic")


def test_milestone_rejects_string_as_list(tasks, project):
    with pytest.raises(ValueError):
        tasks.create_milestone(project.project_id, "invalid", scope="schema")


def test_direct_status_write_cannot_bypass_evidence_guard(project, task_store, tmp_path, legacy_milestone):
    milestone = legacy_milestone(
        task_store, project.project_id, "guarded", verification_requirements=["tests pass"]
    )
    with pytest.raises(ValueError, match="evidence gates"):
        task_store.update_milestone_status(milestone.milestone_id, "done")
    assert task_store.get_milestone(milestone.milestone_id).status == "draft"
    with sqlite3.connect(tmp_path / "jobs.db", timeout=0.1) as other:
        other.execute("UPDATE projects SET name = 'still writable' WHERE project_id = ?", (project.project_id,))


# ------------------------------------------------------- create + round-trip


def test_legacy_milestone_minimal_gets_safe_defaults(task_store, project, legacy_milestone):
    row = legacy_milestone(task_store, project.project_id, "M1")
    m = task_store.get_milestone(row.milestone_id)
    assert m.objective is None
    assert m.scope == []
    assert m.exclusions == []
    assert m.owner is None
    assert m.acceptance_policy == "manual"
    assert m.priority is None
    assert m.required_deliverables == []
    assert m.verification_requirements == []
    # Existing behavior is unchanged.
    assert m.status == "draft"
    assert m.plan_ref is None


def test_legacy_milestone_full_fields_roundtrip(project, task_store, legacy_milestone):
    m = legacy_milestone(
        task_store, project.project_id,
        "M-full",
        objective="ship the milestone domain",
        scope=["schema", "store", "tests"],
        exclusions=["dashboard", "workflow"],
        owner="nmc",
        acceptance_policy="manual",
        priority=2,
        required_deliverables=["migration", "regression tests"],
        verification_requirements=["pytest green"],
    )
    got = task_store.get_milestone(m.milestone_id)
    assert got.objective == "ship the milestone domain"
    assert got.scope == ["schema", "store", "tests"]
    assert got.exclusions == ["dashboard", "workflow"]
    assert got.owner == "nmc"
    assert got.acceptance_policy == "manual"
    assert got.priority == 2
    assert got.required_deliverables == ["migration", "regression tests"]
    assert got.verification_requirements == ["pytest green"]
    # Additive fields do not disturb the pre-existing ones.
    assert got.title == "M-full"
    assert got.project_id == project.project_id
    assert got.status == "draft"


def test_empty_lists_are_stored_as_null_and_read_back_empty(
    project, store, task_store, legacy_milestone
):
    """An omitted (empty) list is persisted as NULL — never fabricated — and
    reads back as an empty list."""
    m = legacy_milestone(task_store, project.project_id, "M-empty")
    raw = store.connection.execute(
        "SELECT scope, exclusions, required_deliverables, "
        "verification_requirements FROM milestones WHERE milestone_id = ?",
        (m.milestone_id,),
    ).fetchone()
    assert all(value is None for value in raw)
    got = task_store.get_milestone(m.milestone_id)
    assert got.scope == []
    assert got.exclusions == []
    assert got.required_deliverables == []
    assert got.verification_requirements == []


def test_list_milestones_preserves_domain_fields(project, task_store, legacy_milestone):
    legacy_milestone(
        task_store, project.project_id,
        "M-list",
        objective="listed",
        scope=["a"],
        priority=5,
    )
    legacy_milestone(task_store, project.project_id, "M-list2")
    listed = {m.milestone_id: m for m in task_store.list_milestones(project.project_id)}
    assert len(listed) == 2
    first = next(m for m in listed.values() if m.title == "M-list")
    assert first.objective == "listed"
    assert first.scope == ["a"]
    assert first.priority == 5
    second = next(m for m in listed.values() if m.title == "M-list2")
    assert second.objective is None
    assert second.scope == []
    assert second.priority is None


def test_update_milestone_status_preserves_domain_fields(project, task_store, legacy_milestone):
    m = legacy_milestone(
        task_store, project.project_id,
        "M-status",
        objective="status gate",
        scope=["x"],
        owner="ops",
        priority=1,
    )
    updated = task_store.update_milestone_status(m.milestone_id, "approved")
    assert updated.status == "approved"
    # Domain fields survive the status transition.
    assert updated.objective == "status gate"
    assert updated.scope == ["x"]
    assert updated.owner == "ops"
    assert updated.priority == 1
    assert updated.acceptance_policy == "manual"


# ------------------------------------------------------- legacy / defensive


def test_legacy_raw_row_reads_safe_defaults(tasks, project, store, task_store):
    """A row written without the new columns (pre-migration shape) reads the
    safe legacy defaults rather than raising."""
    store.connection.execute(
        "INSERT INTO milestones (milestone_id, project_id, title, plan_ref, "
        "status, created_at) VALUES ('ms-raw-legacy', ?, 'old', NULL, 'draft', "
        "'2020-01-01T00:00:00+00:00')",
        (project.project_id,),
    )
    store.connection.commit()
    got = task_store.get_milestone("ms-raw-legacy")
    assert got is not None
    assert got.objective is None
    assert got.scope == []
    assert got.exclusions == []
    assert got.owner is None
    assert got.acceptance_policy == "manual"
    assert got.priority is None
    assert got.required_deliverables == []
    assert got.verification_requirements == []
    assert got.status == "draft"
