from concurrent.futures import ThreadPoolExecutor

import pytest

from agent_bridge.models import Milestone, Project
from agent_bridge.organization import AdvanceMilestone, CreateMilestone, Organization, OrganizationConflict, SetSuspension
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
    yield path, store, Organization(store, [chief, owner]), chief, owner
    store.close()


def create(org, chief, key, **extra):
    return org.create_milestone(chief, CreateMilestone(
        project_id=extra.pop("project_id", "p"), request_id=key, title="M", objective="Ship", scope=["tests"], **extra,
    ))["milestone"]


def transition(m, target, key):
    return AdvanceMilestone(project_id=m["project_id"], request_id=key, milestone_id=m["milestone_id"],
                            expected_revision=m["revision"], target=target, reason="verified scope")


def test_lifecycle_guards_and_atomic_rollback(org, monkeypatch):
    _, store, workflow, chief, owner = org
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
    path, store, workflow, chief, owner = org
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
            return Organization(connection, [chief]).advance_milestone(chief, transition(m, "planning", "start-" + m["milestone_id"]))
        except OrganizationConflict as exc:
            return str(exc)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(start, (first, second)))
    assert sum(isinstance(result, dict) for result in results) == 1
    assert "project already has an active V2 milestone" in results
    assert [m.status for m in TaskStore(store).list_milestones("p")].count("planning") == 1
