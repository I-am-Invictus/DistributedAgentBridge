"""Phase 4D: ManagerDispatcher tests (hermetic, scripted stub adapter).

Covers the event-driven manager loop: burst collapsing, exactly-once decision
application under forced redelivery, orchestration-mode gating, consumption
without invocation, adapter-unavailable retry, post-decision submission,
debounce, and deterministic project selection.
"""

import sqlite3

import pytest

from agent_bridge.jobs import JobManager
from agent_bridge.manager.decisions import DecisionApplier
from agent_bridge.manager.dispatcher import ManagerDispatcher
from agent_bridge.manager.escalation import EscalationTracker
from agent_bridge.manager.metrics import MetricsStore
from agent_bridge.manager.models import ManagerDecision, ReviewVerdict, TaskSubmission
from agent_bridge.manager.store import ManagerStore
from agent_bridge.taskstore import TaskStore
from agent_bridge.tasks import TaskManager

from manager_stub import ScriptedManagerAdapter


@pytest.fixture()
def stack(store):
    """Wire the full manager stack over a fresh JobStore."""
    task_store = TaskStore(store)
    job_manager = JobManager(store)
    task_manager = TaskManager(task_store, job_manager)
    manager_store = ManagerStore(store)
    metrics = MetricsStore(store)
    escalation = EscalationTracker(manager_store, store, metrics)
    applier = DecisionApplier(task_manager, task_store, escalation)
    return {
        "store": store,
        "task_store": task_store,
        "job_manager": job_manager,
        "task_manager": task_manager,
        "manager_store": manager_store,
        "metrics": metrics,
        "escalation": escalation,
        "applier": applier,
    }


def _dispatcher(stack, adapter, **kwargs):
    return ManagerDispatcher(
        job_store=stack["store"],
        task_store=stack["task_store"],
        task_manager=stack["task_manager"],
        manager_store=stack["manager_store"],
        metrics=stack["metrics"],
        applier=stack["applier"],
        adapter=adapter,
        **kwargs,
    )


def _hierarchical_project(stack, name="proj", mode="hierarchical"):
    return stack["task_manager"].create_project(
        name, "/repo/demo", metadata={"orchestration_mode": mode}
    )


def _task_in_review(stack, project_id, title="t"):
    """Create a task and drive it to AWAITING_REVIEW (emits task.review_requested)."""
    tm = stack["task_manager"]
    jm = stack["job_manager"]
    task = tm.create_task(title=title, spec=f"spec {title}", repo_path="/repo/demo",
                          project_id=project_id)
    _, _, job = tm.submit_attempt(task.task_id)
    jm.assign_worker(job.job_id, "w1")
    jm.mark_running(job.job_id)
    jm.complete_job(job.job_id, {"summary": f"done {title}", "files_changed": [f"{title}.py"]})
    tm.on_job_finished(job.job_id)
    return task


def _rewind_cursor(stack, project_id, target):
    """Simulate a crash before the cursor ack: set manager_state directly,
    bypassing the monotonic guard (a crash leaves the cursor at its old value,
    it is never rewound by the guard)."""
    consumer = f"manager:{project_id}"
    with stack["store"].lock:
        stack["store"].connection.execute(
            "UPDATE manager_state SET cursor = ? WHERE consumer = ?",
            (target, consumer),
        )
        stack["store"].connection.commit()


# ---------------------------------------------------------------- gating


async def test_direct_mode_project_is_never_managed(stack):
    project = _hierarchical_project(stack, mode="direct")
    _task_in_review(stack, project.project_id)
    stub = ScriptedManagerAdapter()
    disp = _dispatcher(stack, stub)
    out = await disp.poll_once()
    assert out.invoked is False
    assert stub.call_count == 0


async def test_no_hierarchical_project_no_invocation(stack):
    stub = ScriptedManagerAdapter()
    disp = _dispatcher(stack, stub)
    out = await disp.poll_once()
    assert out.consumed_without_invocation is True
    assert stub.call_count == 0


# ---------------------------------------------------------------- burst


async def test_burst_of_completions_produces_one_invocation(stack):
    project = _hierarchical_project(stack)
    for i in range(5):
        _task_in_review(stack, project.project_id, title=f"t{i}")
    stub = ScriptedManagerAdapter(
        decisions=[ManagerDecision(batch_id="x", rationale="review all")]
    )
    disp = _dispatcher(stack, stub)
    out = await disp.poll_once()
    assert out.invoked is True
    assert stub.call_count == 1  # one invocation for the whole burst
    assert out.qualifying_count == 5
    # The single packet carried all five review items.
    assert len(stub.calls[0].review_items) == 5


# ---------------------------------------------------------------- idempotency


async def test_decision_applied_exactly_once_under_forced_redelivery(stack):
    project = _hierarchical_project(stack)
    task = _task_in_review(stack, project.project_id)
    stub = ScriptedManagerAdapter(
        decisions=[
            ManagerDecision(
                batch_id="x",
                review_verdicts=[ReviewVerdict(task_id=task.task_id, verdict="reject",
                                               findings="nope")],
            )
        ]
    )
    disp = _dispatcher(stack, stub)
    first = await disp.poll_once()
    assert first.invoked is True
    assert stack["task_manager"].get_task(task.task_id).state.value == "CANCELLED"

    # Simulate a crash before the ack: the cursor was never advanced.
    _rewind_cursor(stack, project.project_id, first.cursor_start - 1)
    second = await disp.poll_once()
    assert second.redelivered is True
    assert second.invoked is False
    assert stub.call_count == 1  # the manager was NOT invoked again
    # The task was not re-processed (still CANCELLED from the first application).
    assert stack["task_manager"].get_task(task.task_id).state.value == "CANCELLED"
    # Exactly one decision row exists for the batch.
    decisions = stack["manager_store"].list_decisions(project_id=project.project_id)
    assert len(decisions) == 1


async def test_redelivery_increments_redelivered_metric(stack):
    project = _hierarchical_project(stack)
    task = _task_in_review(stack, project.project_id)
    stub = ScriptedManagerAdapter(
        decisions=[ManagerDecision(batch_id="x", review_verdicts=[
            ReviewVerdict(task_id=task.task_id, verdict="reject")])]
    )
    disp = _dispatcher(stack, stub)
    first = await disp.poll_once()
    _rewind_cursor(stack, project.project_id, first.cursor_start - 1)
    await disp.poll_once()
    assert stack["metrics"].get("manager.batches_redelivered") == 1


# ---------------------------------------------------------------- consumption


async def test_non_qualifying_events_consumed_without_invocation(stack):
    project = _hierarchical_project(stack)
    # A task created but never executed: only task.created/task.ready fire,
    # neither is a decision-relevant kind.
    stack["task_manager"].create_task(title="idle", spec="s", repo_path="/r",
                                      project_id=project.project_id)
    stub = ScriptedManagerAdapter()
    disp = _dispatcher(stack, stub)
    # Explicit project: the dispatcher fetches the project's events, finds
    # none decision-relevant, and consumes them without any inference.
    out = await disp.poll_once(project_id=project.project_id)
    assert out.invoked is False
    assert out.consumed_without_invocation is True
    assert stub.call_count == 0
    # The cursor advanced past the consumed events.
    assert disp.get_cursor(project.project_id) > 0


async def test_auto_select_ignores_projects_without_qualifying_events(stack):
    project = _hierarchical_project(stack)
    stack["task_manager"].create_task(title="idle", spec="s", repo_path="/r",
                                      project_id=project.project_id)
    stub = ScriptedManagerAdapter()
    disp = _dispatcher(stack, stub)
    # Auto-select finds no qualifying event anywhere -> early return, no invoke.
    out = await disp.poll_once()
    assert out.consumed_without_invocation is True
    assert stub.call_count == 0


# ---------------------------------------------------------------- availability


async def test_adapter_unavailable_leaves_batch_unacked(stack):
    project = _hierarchical_project(stack)
    _task_in_review(stack, project.project_id)
    stub = ScriptedManagerAdapter(available=False)
    disp = _dispatcher(stack, stub)
    out = await disp.poll_once()
    assert out.invoked is False
    assert out.error == "manager adapter unavailable"
    # Cursor not consumed; the batch will be redelivered.
    assert disp.get_cursor(project.project_id) == 0

    stub._available = True
    second = await disp.poll_once()
    assert second.invoked is True
    assert stub.call_count == 1


async def test_invoke_error_leaves_batch_for_redelivery(stack):
    project = _hierarchical_project(stack)
    _task_in_review(stack, project.project_id)
    stub = ScriptedManagerAdapter(invoke_error=RuntimeError("backend down"))
    disp = _dispatcher(stack, stub)
    out = await disp.poll_once()
    assert out.invoked is False
    assert "backend down" in (out.error or "")
    assert disp.get_cursor(project.project_id) == 0


# ---------------------------------------------------------------- submission


async def test_submit_task_called_for_submitted_tasks(stack):
    project = _hierarchical_project(stack)
    submitted = []

    async def _submit(task_id, worker_id):
        submitted.append((task_id, worker_id))

    stub = ScriptedManagerAdapter(
        decisions=[
            ManagerDecision(
                batch_id="x",
                task_submissions=[
                    TaskSubmission(title="new", spec="s", submit=True, worker_id="w1")
                ],
            )
        ]
    )
    disp = _dispatcher(stack, stub, submit_task=_submit)
    out = await disp.poll_once()
    # No qualifying events yet (no task in review), so the submission decision
    # only runs once something triggers a batch. Drive one.
    assert out.invoked is False  # nothing to decide yet
    _task_in_review(stack, project.project_id)
    out2 = await disp.poll_once()
    assert out2.invoked is True
    assert len(submitted) == 1
    task_id, worker_id = submitted[0]
    assert worker_id == "w1"
    assert stack["task_manager"].get_task(task_id).title == "new"


# ---------------------------------------------------------------- debounce


async def test_debounce_sleeps_before_invoking(stack):
    project = _hierarchical_project(stack)
    _task_in_review(stack, project.project_id)
    delays = []

    async def _fake_sleep(seconds):
        delays.append(seconds)

    stub = ScriptedManagerAdapter(decisions=[ManagerDecision(batch_id="x")])
    disp = _dispatcher(stack, stub, debounce_seconds=7.5, sleep=_fake_sleep)
    out = await disp.poll_once()
    assert out.invoked is True
    assert delays == [7.5]


# ---------------------------------------------------------------- batch id


def test_batch_id_is_deterministic():
    a = ManagerDispatcher.make_batch_id("p1", 5, 9)
    b = ManagerDispatcher.make_batch_id("p1", 5, 9)
    c = ManagerDispatcher.make_batch_id("p1", 5, 10)
    d = ManagerDispatcher.make_batch_id("p2", 5, 9)
    assert a == b
    assert a != c
    assert a != d


# ---------------------------------------------------------------- selection


async def test_selects_project_with_oldest_qualifying_event(stack):
    p1 = _hierarchical_project(stack, name="one")
    p2 = _hierarchical_project(stack, name="two")
    # p2 gets a qualifying event first (lower event id).
    t2 = _task_in_review(stack, p2.project_id, title="two")
    t1 = _task_in_review(stack, p1.project_id, title="one")
    stub = ScriptedManagerAdapter(
        decisions=[
            ManagerDecision(batch_id="x", review_verdicts=[
                ReviewVerdict(task_id=t2.task_id, verdict="reject")])
        ]
    )
    disp = _dispatcher(stack, stub)
    out = await disp.poll_once()
    assert out.project_id == p2.project_id  # oldest qualifying event wins


async def test_qualifying_event_beyond_event_window_is_not_stalled(stack):
    """Regression (Phase 4F.3 Checkpoint F, live production finding): when
    more than ``batch_event_limit`` non-qualifying events accumulate between a
    project's cursor and its next qualifying event, project selection must
    still find it. Otherwise selection returns None, the early return never
    consumes the non-qualifying prefix, the cursor never advances, and the
    manager is permanently stalled for that project.

    Live instance: production cursor stuck at event 20 while the qualifying
    ``task.review_requested`` sat at event 44 (window of 20)."""
    project = _hierarchical_project(stack)
    # A non-qualifying prefix longer than the default window (20).
    for i in range(25):
        stack["store"].append_event(
            kind="task.ready", entity_type="task", entity_id=f"noise-{i}",
            project_id=project.project_id,
        )
    # The qualifying event arrives beyond that window.
    _task_in_review(stack, project.project_id, title="late")
    stub = ScriptedManagerAdapter()
    # batch_event_limit=20 is the production value (registry max_batch_size);
    # the constructor default (200) would hide the regression.
    disp = _dispatcher(stack, stub, batch_event_limit=20)
    # Each poll consumes at most one window of non-qualifying events; the
    # qualifying event must be reached within a bounded number of polls.
    invoked = False
    for _ in range(6):
        out = await disp.poll_once()
        if out.invoked:
            invoked = True
            break
    assert invoked, (
        "manager stalled: qualifying event beyond the event window was never "
        "reached (cursor stuck at %s)" % disp.get_cursor(project.project_id)
    )
    assert stub.call_count == 1