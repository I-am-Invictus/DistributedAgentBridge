"""Phase 4B: durable task-layer tests (TaskManager + TaskStore).

Covers task creation and dependency resolution, the atomic READY->QUEUED
claim, job-outcome mapping (including the infrastructure-failure budget
rule), review/integration gates, cancellation, and crash reconciliation.
"""

import pytest

from agent_bridge.jobs import JobManager, JobState
from agent_bridge.models import (
    ERROR_CLASS_INFRASTRUCTURE,
    ERROR_CLASS_WORKER,
    TaskState,
)
from agent_bridge.storage import InvalidTransitionError
from agent_bridge.taskstore import (
    InvalidTaskTransitionError,
    TaskConflictError,
    TaskNotFoundError,
    TaskStore,
)
from agent_bridge.tasks import DependencyCycleError, TaskManager


@pytest.fixture()
def task_store(store):
    return TaskStore(store)


@pytest.fixture()
def tasks(task_store, manager):
    return TaskManager(task_store, manager)


def _ready_task(tasks, title="t"):
    return tasks.create_task(title=title, spec=f"spec {title}", repo_path="/repo/x")


# ------------------------------------------------------------- creation


def test_create_task_without_deps_is_ready(tasks, store):
    task = _ready_task(tasks)
    assert task.state is TaskState.READY
    events = store.list_events(since_cursor=0)
    assert any(e.kind == "task.created" for e in events)


def test_create_task_with_deps_is_pending(tasks):
    first = _ready_task(tasks, "a")
    second = tasks.create_task(title="b", spec="sb", repo_path="/r", depends_on=[first.task_id])
    assert second.state is TaskState.PENDING_DEPS


def test_create_task_unknown_project_raises(tasks):
    with pytest.raises(KeyError):
        tasks.create_task(title="t", spec="s", repo_path="/r", project_id="proj-nope")


def test_legacy_task_creation_cannot_attach_to_milestones(tasks, legacy_milestone):
    first = tasks.create_project("first", "/r")
    second = tasks.create_project("second", "/r")
    milestone = legacy_milestone(tasks.store, first.project_id, "milestone")
    for project_id in (None, second.project_id):
        with pytest.raises(ValueError, match="milestone.*project"):
            tasks.create_task(title="t", spec="s", repo_path="/r",
                              project_id=project_id, milestone_id=milestone.milestone_id)
    with pytest.raises(KeyError, match="milestone"):
        tasks.create_task(title="t", spec="s", repo_path="/r",
                          project_id=first.project_id, milestone_id="missing")
    with pytest.raises(PermissionError, match="authenticated V2"):
        tasks.create_task(title="t", spec="s", repo_path="/r",
                          project_id=first.project_id, milestone_id=milestone.milestone_id)
    assert _ready_task(tasks).milestone_id is None


def test_add_dependency_rejects_cycles(tasks):
    a = _ready_task(tasks, "a")
    b = tasks.create_task(title="b", spec="sb", repo_path="/r", depends_on=[a.task_id])
    with pytest.raises(DependencyCycleError):
        tasks.add_dependency(a.task_id, b.task_id)
    with pytest.raises(DependencyCycleError):
        tasks.add_dependency(a.task_id, a.task_id)


def test_resolve_ready_when_dependency_completes(tasks, manager):
    a = _ready_task(tasks, "a")
    b = tasks.create_task(title="b", spec="sb", repo_path="/r", depends_on=[a.task_id])
    assert b.state is TaskState.PENDING_DEPS

    # Drive `a` to COMPLETED through the normal job path.
    _, _, job = tasks.submit_attempt(a.task_id)
    manager.assign_worker(job.job_id, "w1")
    manager.mark_running(job.job_id)
    manager.complete_job(job.job_id, {"summary": "done"})
    tasks.on_job_finished(job.job_id)
    # `a` is AWAITING_REVIEW, not COMPLETED yet; integration completes it.
    assert tasks.get_task(a.task_id).state is TaskState.AWAITING_REVIEW
    tasks.record_review(a.task_id, reviewer="r", verdict="approve")
    tasks.record_integration(a.task_id, status="merged", decided_by="r")
    assert tasks.get_task(a.task_id).state is TaskState.COMPLETED

    tasks.resolve_ready()
    assert tasks.get_task(b.task_id).state is TaskState.READY


# ---------------------------------------------------------- claiming


def test_submit_attempt_claims_atomically(tasks, manager):
    task = _ready_task(tasks)
    claimed, attempt, job = tasks.submit_attempt(task.task_id)
    assert claimed.state is TaskState.QUEUED
    assert attempt.attempt_no == 1
    assert attempt.state == "submitted"
    assert job.task_id == task.task_id
    # The attempt is linked back to the job.
    linked = tasks.store.latest_attempt(task.task_id)
    assert linked.job_id == job.job_id

    # A second submission finds the task no longer READY.
    with pytest.raises((TaskConflictError, InvalidTaskTransitionError)):
        tasks.submit_attempt(task.task_id)


def test_submit_attempt_unknown_task_raises(tasks):
    with pytest.raises(TaskNotFoundError):
        tasks.submit_attempt("task-nope")


def test_submit_attempt_without_worker_stays_queued(tasks):
    task = _ready_task(tasks)
    _, _, job = tasks.submit_attempt(task.task_id)
    assert job.state is JobState.QUEUED
    assert job.worker_id is None


# ------------------------------------------------------ outcome mapping


def _submit_and_finish(tasks, manager, error=None, error_class=None, cancelled=False):
    task = _ready_task(tasks)
    _, _, job = tasks.submit_attempt(task.task_id)
    manager.assign_worker(job.job_id, "w1")
    manager.mark_running(job.job_id)
    if cancelled:
        manager.request_cancel(job.job_id)
        manager.confirm_cancel(job.job_id)
    elif error is not None:
        manager.fail_job(job.job_id, error, error_class=error_class)
    else:
        manager.complete_job(job.job_id, {"summary": "done"})
    tasks.on_job_finished(job.job_id)
    return tasks.get_task(task.task_id)


def test_completed_job_yields_awaiting_review(tasks, manager):
    task = _submit_and_finish(tasks, manager)
    assert task.state is TaskState.AWAITING_REVIEW


def test_infrastructure_failure_does_not_consume_budget(tasks, manager):
    task = _submit_and_finish(
        tasks, manager,
        error="interrupted by server restart; re-submit",
        error_class=ERROR_CLASS_INFRASTRUCTURE,
    )
    assert task.state is TaskState.READY
    assert task.attempts_used == 0


def test_worker_failure_consumes_budget_until_exhausted(tasks, manager):
    task = tasks.create_task(
        title="t", spec="s", repo_path="/r", max_attempts=2
    )
    # First worker failure: budget 1 of 2 consumed, task ready again.
    _, _, job = tasks.submit_attempt(task.task_id)
    manager.assign_worker(job.job_id, "w1")
    manager.mark_running(job.job_id)
    manager.fail_job(job.job_id, "made no progress", error_class=ERROR_CLASS_WORKER)
    tasks.on_job_finished(job.job_id)
    task = tasks.get_task(task.task_id)
    assert task.state is TaskState.READY
    assert task.attempts_used == 1

    # Second worker failure: budget exhausted.
    _, _, job = tasks.submit_attempt(task.task_id)
    manager.assign_worker(job.job_id, "w1")
    manager.mark_running(job.job_id)
    manager.fail_job(job.job_id, "made no progress", error_class=ERROR_CLASS_WORKER)
    tasks.on_job_finished(job.job_id)
    task = tasks.get_task(task.task_id)
    assert task.state is TaskState.FAILED_ATTEMPTS
    assert task.attempts_used == 2


def test_cancelled_job_cancels_task(tasks, manager):
    task = _submit_and_finish(tasks, manager, cancelled=True)
    assert task.state is TaskState.CANCELLED


def test_on_job_finished_is_idempotent(tasks, manager):
    task = _submit_and_finish(tasks, manager)
    before = tasks.get_task(task.task_id)
    # Re-applying the same outcome must not change anything.
    job_id = tasks.store.latest_attempt(task.task_id).job_id
    tasks.on_job_finished(job_id)
    assert tasks.get_task(task.task_id).state is before.state


# ------------------------------------------------- review / integration


def test_review_approve_then_integrate_completes(tasks, manager):
    task = _submit_and_finish(tasks, manager)
    tasks.record_review(task.task_id, reviewer="r", verdict="approve")
    assert tasks.get_task(task.task_id).state is TaskState.AWAITING_INTEGRATION
    tasks.record_integration(task.task_id, status="merged", decided_by="r", branch="b")
    assert tasks.get_task(task.task_id).state is TaskState.COMPLETED


def test_review_changes_returns_to_ready(tasks, manager):
    task = _submit_and_finish(tasks, manager)
    tasks.record_review(task.task_id, reviewer="r", verdict="changes", findings="fix X")
    assert tasks.get_task(task.task_id).state is TaskState.READY


def test_review_reject_cancels(tasks, manager):
    task = _submit_and_finish(tasks, manager)
    tasks.record_review(task.task_id, reviewer="r", verdict="reject")
    assert tasks.get_task(task.task_id).state is TaskState.CANCELLED


def test_review_outside_awaiting_review_raises(tasks):
    task = _ready_task(tasks)
    with pytest.raises(InvalidTaskTransitionError):
        tasks.record_review(task.task_id, reviewer="r", verdict="approve")


def test_integration_conflict_escalates(tasks, manager):
    task = _submit_and_finish(tasks, manager)
    tasks.record_review(task.task_id, reviewer="r", verdict="approve")
    tasks.record_integration(
        task.task_id, status="conflict", decided_by="r", conflict_notes="merge conflict"
    )
    assert tasks.get_task(task.task_id).state is TaskState.ESCALATED


# ------------------------------------------------------------ blocking


def test_block_and_unblock(tasks):
    task = _ready_task(tasks)
    tasks.block_task(task.task_id, "waiting on decision")
    assert tasks.get_task(task.task_id).state is TaskState.BLOCKED
    tasks.unblock_task(task.task_id)
    assert tasks.get_task(task.task_id).state is TaskState.READY


def test_cancel_task(tasks):
    task = _ready_task(tasks)
    tasks.cancel_task(task.task_id, reason="no longer needed")
    assert tasks.get_task(task.task_id).state is TaskState.CANCELLED
    # Cancelling a terminal task is a no-op, not an error.
    tasks.cancel_task(task.task_id)
    assert tasks.get_task(task.task_id).state is TaskState.CANCELLED


# ------------------------------------------------------- reconciliation


def test_reconcile_releases_stranded_claim(tasks, manager):
    task = _ready_task(tasks)
    # Simulate a crash between the claim commit and job creation: the task
    # is QUEUED with an attempt that never received a job.
    tasks.store.set_task_state(task.task_id, TaskState.QUEUED, expected_state=TaskState.READY)
    counts = tasks.reconcile_tasks()
    assert counts["released"] == 1
    assert tasks.get_task(task.task_id).state is TaskState.READY


def test_reconcile_replays_finished_job(tasks, manager):
    task = _ready_task(tasks)
    _, _, job = tasks.submit_attempt(task.task_id)
    manager.assign_worker(job.job_id, "w1")
    manager.mark_running(job.job_id)
    manager.complete_job(job.job_id, {"summary": "done"})
    # Crash before the task hook ran: the job is COMPLETED but the task is
    # still QUEUED. Reconciliation re-applies the outcome.
    assert tasks.get_task(task.task_id).state is TaskState.QUEUED
    counts = tasks.reconcile_tasks()
    assert counts["replayed"] == 1
    assert tasks.get_task(task.task_id).state is TaskState.AWAITING_REVIEW


def test_direct_jobs_without_task_are_unaffected(tasks, manager):
    """Phase 4B is additive: a plain job with no task_id flows through
    on_job_finished as a no-op."""
    job = manager.create_job("t", "/r")
    manager.assign_worker(job.job_id, "w1")
    manager.mark_running(job.job_id)
    manager.complete_job(job.job_id, {"summary": "done"})
    assert tasks.on_job_finished(job.job_id) is None
