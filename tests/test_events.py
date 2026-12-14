"""Phase 4B: append-only event-log tests.

Covers event emission on job transitions (atomic with the state change),
cursor-ordered reads with kind filtering and limits, consumer cursors with
monotonic acknowledgement, and the guarantee that a rejected transition
never leaves an event behind.
"""

import pytest

from agent_bridge.jobs import JobManager
from agent_bridge.models import JobState
from agent_bridge.storage import InvalidTransitionError


def _kinds(store, since=0):
    return [e.kind for e in store.list_events(since_cursor=since)]


def test_create_job_emits_event(manager, store):
    job = manager.create_job("t", "/r")
    assert _kinds(store) == ["job.created"]


def test_transitions_emit_events_in_order(manager, store):
    job = manager.create_job("t", "/r", worker_id="w1")
    manager.assign_worker(job.job_id, "w1")
    manager.mark_running(job.job_id)
    manager.complete_job(job.job_id, {"summary": "done"})
    kinds = _kinds(store)
    assert kinds == [
        "job.created",
        "job.assigned",
        "job.running",
        "job.completed",
    ]


def test_failure_emits_classified_event(manager, store):
    job = manager.create_job("t", "/r", worker_id="w1")
    manager.assign_worker(job.job_id, "w1")
    manager.mark_running(job.job_id)
    manager.fail_job(
        job.job_id, "interrupted by server restart",
        error_class="infrastructure",
    )
    events = store.list_events(since_cursor=0)
    failed = [e for e in events if e.kind == "job.failed"]
    assert len(failed) == 1
    assert failed[0].payload.get("error_class") == "infrastructure"


def test_cancel_flow_emits_events(manager, store):
    job = manager.create_job("t", "/r", worker_id="w1")
    manager.assign_worker(job.job_id, "w1")
    manager.mark_running(job.job_id)
    manager.request_cancel(job.job_id)
    manager.confirm_cancel(job.job_id)
    kinds = _kinds(store)
    assert "job.cancel_requested" in kinds
    assert "job.cancelled" in kinds


def test_rejected_transition_leaves_no_event(manager, store):
    job = manager.create_job("t", "/r")
    before = store.last_event_id()
    # QUEUED -> COMPLETED is not a legal edge.
    with pytest.raises(InvalidTransitionError):
        manager.complete_job(job.job_id, {"summary": "x"})
    assert store.last_event_id() == before
    assert _kinds(store, since=before) == []


def test_events_are_cursor_ordered_and_filterable(manager, store):
    job = manager.create_job("t", "/r", worker_id="w1")
    manager.append_event = store.append_event  # (unused; keep linters calm)
    manager.assign_worker(job.job_id, "w1")
    manager.mark_running(job.job_id)
    other = manager.create_job("t2", "/r")

    all_events = store.list_events(since_cursor=0, limit=100)
    ids = [e.id for e in all_events]
    assert ids == sorted(ids)

    job_only = store.list_events(since_cursor=0, kinds=["job.created"], limit=100)
    assert {e.entity_id for e in job_only} == {job.job_id, other.job_id}

    # Cursor semantics: since_cursor=X returns strictly newer events.
    middle = all_events[1].id
    tail = store.list_events(since_cursor=middle, limit=100)
    assert all(e.id > middle for e in tail)
    assert [e.id for e in tail] == ids[2:]


def test_has_more_events(manager, store):
    for i in range(5):
        manager.create_job(f"t{i}", "/r")
    assert store.has_more_events(since_cursor=0, limit=3) is True
    assert store.has_more_events(since_cursor=0, limit=10) is False


def test_consumer_cursors_are_monotonic(store):
    assert store.get_consumer_cursor("mgr") == 0
    store.set_consumer_cursor("mgr", 10)
    assert store.get_consumer_cursor("mgr") == 10
    # A stale ack can never move the cursor backwards.
    store.set_consumer_cursor("mgr", 5)
    assert store.get_consumer_cursor("mgr") == 10
    store.set_consumer_cursor("mgr", 12)
    assert store.get_consumer_cursor("mgr") == 12


def test_event_payload_roundtrips(store):
    event_id = store.append_event(
        kind="task.review_requested",
        entity_type="task",
        entity_id="task-x",
        payload={"from": "RUNNING", "to": "AWAITING_REVIEW", "job_id": "job-x"},
        project_id="proj-x",
        severity="warning",
    )
    event = store.list_events(since_cursor=event_id - 1)[0]
    assert event.id == event_id
    assert event.kind == "task.review_requested"
    assert event.entity_id == "task-x"
    assert event.project_id == "proj-x"
    assert event.payload["job_id"] == "job-x"
    assert event.severity == "warning"
