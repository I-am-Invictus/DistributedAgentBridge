"""Focused R5 event-derived handoff and restart-replay checks."""

import asyncio
from types import SimpleNamespace

from agent_bridge.organization import Organization
from agent_bridge.organization_live_handoff import CONSUMER, EngineeringHandoffCoordinator
from agent_bridge.runtime.identity import EngineeringPrincipal
from agent_bridge.storage import JobStore
from agent_bridge.taskstore import TaskStore
from agent_bridge.models import Project


def test_assignment_event_creates_one_replay_safe_communication(tmp_path):
    store = JobStore(tmp_path / "runtime.db")
    principals = (
        EngineeringPrincipal("chief", "chief_engineer", frozenset({"p"})),
        EngineeringPrincipal("manager", "engineering_manager", frozenset({"p"})),
    )
    organization = Organization(store, principals)
    TaskStore(store).insert_project(Project(project_id="p", name="P", repo_path=str(tmp_path)))
    service = SimpleNamespace(
        store=store,
        organization=organization,
        live=SimpleNamespace(_bindings={"manager": object()}),
    )
    coordinator = EngineeringHandoffCoordinator(service)
    event_id = store.append_event(
        kind="v2.responsibility.assigned",
        entity_type="responsibility",
        entity_id="resp-1",
        project_id="p",
        payload={
            "actor": "chief",
            "owner_id": "manager",
            "owner_role": "engineering_manager",
            "milestone_id": "ms-1",
            "revision": 1,
        },
    )

    import asyncio

    assert asyncio.run(coordinator.reconcile()) == 1
    # The communication mutation appends its own durable event, which is
    # consumed on the next pass and then leaves the cursor caught up.
    assert asyncio.run(coordinator.reconcile()) == 1
    assert asyncio.run(coordinator.reconcile()) == 0
    communication = store.connection.execute(
        "SELECT * FROM communications WHERE related_event_id = ?", (event_id,)
    ).fetchone()
    assert communication is not None
    assert communication[3] == "manager"
    assert communication[12] == "pending"
    assert store.get_consumer_cursor(CONSUMER) == store.last_event_id()

    # Replaying after an interrupted cursor acknowledgement resolves the same
    # deterministic request, rather than creating another record.
    store.connection.execute("DELETE FROM manager_state WHERE consumer = ?", (CONSUMER,))
    store.connection.commit()
    assert asyncio.run(coordinator.reconcile()) == 2
    assert store.connection.execute("SELECT count(*) FROM communications").fetchone()[0] == 1
    store.close()


def test_failed_continuation_keeps_event_cursor_for_recovery(tmp_path):
    store = JobStore(tmp_path / "runtime.db")
    principal = EngineeringPrincipal("chief", "chief_engineer", frozenset({"p"}))
    organization = Organization(store, (principal,))
    TaskStore(store).insert_project(Project(project_id="p", name="P", repo_path=str(tmp_path)))
    service = SimpleNamespace(
        store=store, organization=organization,
        live=SimpleNamespace(_bindings={}),
    )
    coordinator = EngineeringHandoffCoordinator(service)
    event_id = store.append_event(
        kind="v2.action.processed", entity_type="activation", entity_id="activation-1",
        project_id="p", payload={"action_id": "action-1", "status": "applied"},
    )
    coordinator._schedule_chief_continuation = lambda event: asyncio.sleep(0, result=False)
    assert asyncio.run(coordinator.reconcile()) == 0
    assert store.get_consumer_cursor(CONSUMER) == 0
    coordinator._schedule_chief_continuation = lambda event: asyncio.sleep(0, result=True)
    assert asyncio.run(coordinator.reconcile()) == 1
    assert store.get_consumer_cursor(CONSUMER) == event_id
    store.close()
