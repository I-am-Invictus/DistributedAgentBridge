from concurrent.futures import ThreadPoolExecutor
import hashlib
import json

import pytest

from agent_bridge.models import Milestone, Project
from agent_bridge.organization import AdvanceMilestone, CreateMilestone, Organization, OrganizationConflict, RecoverPlanning, SetSuspension
from agent_bridge.runtime.identity import EngineeringPrincipal
from agent_bridge.storage import JobStore
from agent_bridge.taskstore import TaskStore


@pytest.fixture
def org(tmp_path):
    path = tmp_path / "org.db"
    store = JobStore(path)
    TaskStore(store).insert_project(Project(project_id="p", name="P", repo_path=str(tmp_path)))
    TaskStore(store).insert_project(Project(project_id="q", name="Q", repo_path=str(tmp_path)))
    chief = EngineeringPrincipal("chief", "chief_engineer", frozenset({"p", "q"}))
    owner = EngineeringPrincipal("owner", "product_owner", frozenset({"p"}))
    manager = EngineeringPrincipal("manager", "engineering_manager", frozenset({"p"}))
    yield path, store, Organization(store, [chief, owner, manager]), chief, owner, manager
    store.close()


def create(org, chief, key, **extra):
    return org.create_milestone(chief, CreateMilestone(
        project_id=extra.pop("project_id", "p"), request_id=key, title="M", objective="Ship", scope=["tests"], **extra,
    ))["milestone"]


def transition(m, target, key):
    return AdvanceMilestone(project_id=m["project_id"], request_id=key, milestone_id=m["milestone_id"],
                            expected_revision=m["revision"], target=target, reason="verified scope",
                            manager_id="manager" if target == "planning" else None)


def test_lifecycle_guards_and_atomic_rollback(org, monkeypatch):
    _, store, workflow, chief, owner, _ = org
    with pytest.raises(PermissionError):
        create(workflow, owner, "create")
    with pytest.raises(PermissionError):
        create(workflow, EngineeringPrincipal(chief.principal_id, chief.role, chief.projects), "create")
    m = create(workflow, chief, "create")
    assert m["lifecycle"] == "v2" and m["revision"] == 1 and m["status"] == "planned"
    assert create(workflow, chief, "create") == m
    with pytest.raises(OrganizationConflict, match="different mutation"):
        create(workflow, chief, "create", priority=5)
    with pytest.raises(OrganizationConflict, match="transition"):
        workflow.advance_milestone(chief, transition(m, "planning", "skip"))
    with pytest.raises(KeyError):
        workflow.advance_milestone(chief, transition({**m, "project_id": "q"}, "ready", "scope"))
    for status in ("done", "active"):
        with pytest.raises(PermissionError):
            TaskStore(store).update_milestone_status(m["milestone_id"], status)
    with pytest.raises(PermissionError):
        TaskStore(store).insert_milestone(Milestone(milestone_id="bad", project_id="p", title="bad"))

    params = transition(m, "ready", "ready")
    with monkeypatch.context() as patch:
        def fail(**_):
            raise RuntimeError("test rollback")
        patch.setattr(store, "_insert_event", fail)
        with pytest.raises(RuntimeError, match="test rollback"):
            workflow.advance_milestone(chief, params)
    assert TaskStore(store).get_milestone(m["milestone_id"]).status == "planned"
    assert not store.connection.in_transaction
    ready = workflow.advance_milestone(chief, params)
    assert ready["milestone"]["revision"] == 2
    assert workflow.advance_milestone(chief, params) == ready
    with pytest.raises(OrganizationConflict, match="stale"):
        workflow.advance_milestone(chief, transition(m, "ready", "stale"))
    assert [(e.kind, e.payload["actor"]) for e in store.list_events()] == [
        ("v2.milestone.created", "chief"), ("v2.milestone.transitioned", "chief"),
    ]


def test_dependencies_suspension_and_concurrent_initiation(org):
    path, store, workflow, chief, owner, manager = org
    def ready(key, **kw):
        m = create(workflow, chief, key, **kw)
        return workflow.advance_milestone(chief, transition(m, "ready", f"ready-{key}"))["milestone"]

    first, second = ready("first"), ready("second")
    dep = ready("dependent", depends_on=[first["milestone_id"]])
    with pytest.raises(KeyError):
        create(workflow, chief, "other", project_id="q", depends_on=[first["milestone_id"]])
    with pytest.raises(OrganizationConflict, match="dependencies"):
        workflow.advance_milestone(chief, transition(dep, "planning", "blocked"))
    workflow.set_suspension(owner, SetSuspension(project_id="p", request_id="stop", suspended=True,
                                                 expected_revision=0, reason="maintenance"))
    with pytest.raises(OrganizationConflict, match="suspended"):
        workflow.advance_milestone(chief, transition(first, "planning", "start"))
    with pytest.raises(PermissionError):
        TaskStore(store).update_project_metadata("p", {"execution_suspended": False})
    workflow.set_suspension(owner, SetSuspension(project_id="p", request_id="resume", suspended=False,
                                                 expected_revision=1, reason="maintenance finished"))

    def start(m):
        connection = JobStore(path)
        try:
            return Organization(connection, [chief, manager]).advance_milestone(chief, transition(m, "planning", "start-" + m["milestone_id"]))
        except OrganizationConflict as exc:
            return str(exc)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(start, (first, second)))
    assert sum(isinstance(result, dict) for result in results) == 1
    assert "project already has an active V2 milestone" in results
    assert [m.status for m in TaskStore(store).list_milestones("p")].count("planning") == 1


def test_recover_v6_planning_without_fabricating_an_assignment(org, legacy_milestone):
    _, store, workflow, chief, _, _ = org
    legacy = legacy_milestone(TaskStore(store), "p", "historical", status="done")
    with pytest.raises(KeyError):
        create(workflow, chief, "legacy-dep", depends_on=[legacy.milestone_id])

    m = create(workflow, chief, "create")
    old_request = transition({**m, "revision": 2}, "planning", "start").model_dump(exclude={"manager_id"})
    historical_response = {"milestone": {**m, "status": "planning", "revision": 3}, "depends_on": []}
    fingerprint = hashlib.sha256(json.dumps(["advance_milestone", old_request], sort_keys=True,
                                            separators=(",", ":")).encode()).hexdigest()
    with store.connection:
        store.connection.execute("UPDATE milestones SET status = 'planning', revision = 3 WHERE milestone_id = ?",
                                 (m["milestone_id"],))
        store.connection.execute("INSERT INTO organization_requests VALUES (?, ?, ?, ?, ?)",
                                 ("chief", "p", "start", fingerprint, json.dumps(historical_response)))
    assert workflow.advance_milestone(chief, AdvanceMilestone(**old_request)) == historical_response
    assert store.connection.execute("SELECT count(*) FROM engineering_responsibilities").fetchone()[0] == 0
    params = RecoverPlanning(project_id="p", milestone_id=m["milestone_id"], request_id="recover",
                             expected_revision=3, manager_id="manager", reason="recover pre-assignment row")
    result = workflow.recover_planning(chief, params)
    assert result["milestone"]["revision"] == 4
    assert result["planning"]["owner_id"] == "manager"
    assert workflow.recover_planning(chief, params) == result
    with pytest.raises(OrganizationConflict, match="already exists"):
        workflow.recover_planning(chief, params.model_copy(update={"request_id": "again", "expected_revision": 4}))
    assert TaskStore(store).get_milestone(legacy.milestone_id).status == "done"
