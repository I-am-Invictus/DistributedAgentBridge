"""Phase 4E: unit tests for the escalation workflow extensions — reason
classification/eligibility, dedupe accounting, the escalation budget, and
task resolution side effects."""

import pytest

from agent_bridge.jobs import JobManager
from agent_bridge.manager.cost import (
    BudgetExceededError,
    BudgetStore,
    BudgetTracker,
)
from agent_bridge.manager.escalation import (
    ESCALATION_REASON_CLASSES,
    NON_ESCALATABLE_REASONS,
    EscalationNotEligibleError,
    EscalationTracker,
    is_escalation_eligible,
)
from agent_bridge.manager.metrics import MetricsStore
from agent_bridge.manager.models import EscalationRequest
from agent_bridge.manager.store import ManagerStore
from agent_bridge.models import TaskState
from agent_bridge.taskstore import TaskStore
from agent_bridge.tasks import TaskManager

from agent_bridge.config import CostBudgetConfig, CostPolicyConfig


@pytest.fixture()
def stack(store):
    task_store = TaskStore(store)
    job_manager = JobManager(store)
    task_manager = TaskManager(task_store, job_manager)
    manager_store = ManagerStore(store)
    metrics = MetricsStore(store)
    return {
        "store": store,
        "task_store": task_store,
        "task_manager": task_manager,
        "manager_store": manager_store,
        "metrics": metrics,
    }


def _tracker(stack, **policy_kwargs):
    policy = CostPolicyConfig(**policy_kwargs)
    budget = BudgetTracker(BudgetStore(stack["store"]), policy)
    return EscalationTracker(
        stack["manager_store"],
        stack["store"],
        stack["metrics"],
        task_store=stack["task_store"],
        budget_tracker=budget,
    ), budget


# ------------------------------------------------------------- eligibility


def test_eligible_reason_classes():
    for reason_class in ESCALATION_REASON_CLASSES:
        assert is_escalation_eligible(reason_class)


def test_non_escalatable_reasons():
    assert NON_ESCALATABLE_REASONS, "the non-escalatable set is non-empty"
    for reason_class in NON_ESCALATABLE_REASONS:
        assert not is_escalation_eligible(reason_class)


def test_unclassified_manager_judgment_is_eligible():
    assert is_escalation_eligible(None)


def test_prepare_rejects_non_escalatable_reason(stack):
    tracker, _ = _tracker(stack)
    with pytest.raises(EscalationNotEligibleError):
        tracker.prepare(
            "proj-1", reason="the model is slow", reason_class="slow_local_inference"
        )


def test_prepare_rejects_unknown_reason_class(stack):
    tracker, _ = _tracker(stack)
    with pytest.raises(ValueError, match="unknown escalation reason_class"):
        tracker.prepare("proj-1", reason="r", reason_class="vibes")


def test_prepare_accepts_eligible_reason_class(stack):
    tracker, _ = _tracker(stack)
    record, created = tracker.prepare(
        "proj-1", reason="ambiguous spec", reason_class="architectural_ambiguity"
    )
    assert created
    assert record.detail["reason_class"] == "architectural_ambiguity"


def test_prepare_from_request_carries_reason_class(stack):
    tracker, _ = _tracker(stack)
    request = EscalationRequest(
        reason="scope changed", reason_class="scope_change"
    )
    record, created = tracker.prepare_from_request("proj-1", request)
    assert created
    assert record.detail["reason_class"] == "scope_change"


def test_prepare_from_request_rejects_non_escalatable(stack):
    tracker, _ = _tracker(stack)
    request = EscalationRequest(
        reason="worker hiccup", reason_class="worker_temporarily_unavailable"
    )
    with pytest.raises(EscalationNotEligibleError):
        tracker.prepare_from_request("proj-1", request)


# ---------------------------------------------------------- dedupe accounting


def test_dedupe_increments_counter_and_skips_budget(stack):
    tracker, _ = _tracker(stack, budget=CostBudgetConfig(escalations_per_period=1))
    first, created = tracker.prepare("proj-1", reason="r", error_message="boom")
    assert created
    # A second occurrence of the same fingerprint dedupes: no new escalation,
    # no budget consumption, and the dedupe counter advances.
    second, created2 = tracker.prepare("proj-1", reason="r", error_message="BOOM\n")
    assert not created2
    assert second.escalation_id == first.escalation_id
    counters = stack["metrics"].all()
    assert counters["escalations.prepared"] == 1
    assert counters["escalations.deduplicated"] == 1


def test_budget_enforced_for_new_escalations(stack):
    tracker, budget = _tracker(
        stack, budget=CostBudgetConfig(escalations_per_period=1)
    )
    tracker.prepare("proj-1", reason="first")
    with pytest.raises(BudgetExceededError, match="escalation budget"):
        tracker.prepare("proj-2", reason="second")
    # The budget accounting sees the opened escalation.
    assert budget.status()["usage"]


# --------------------------------------------------------------- resolution


def test_resolve_counts_and_resumes_task(stack):
    tracker, _ = _tracker(stack)
    project = stack["task_manager"].create_project("P", "/r")
    task = stack["task_manager"].create_task("t", "s", "/r", project_id=project.project_id)
    stack["task_manager"].escalate_task(task.task_id, reason="blocked")
    record, _ = tracker.prepare(
        project.project_id, task_id=task.task_id, reason="ambiguous"
    )
    resolved = tracker.resolve(record.escalation_id, resolution="proceed")
    assert resolved is not None
    assert resolved.status == "resolved"
    assert stack["task_store"].get_task(task.task_id).state == TaskState.READY
    assert stack["metrics"].all()["escalations.resolved"] == 1


def test_resolve_cancel_cancels_task(stack):
    tracker, _ = _tracker(stack)
    project = stack["task_manager"].create_project("P", "/r")
    task = stack["task_manager"].create_task("t", "s", "/r", project_id=project.project_id)
    stack["task_manager"].escalate_task(task.task_id, reason="out of scope")
    record, _ = tracker.prepare(
        project.project_id, task_id=task.task_id, reason="scope"
    )
    tracker.resolve(record.escalation_id, resolution="cancel")
    assert stack["task_store"].get_task(task.task_id).state == TaskState.CANCELLED


def test_resolve_unknown_is_no_op(stack):
    tracker, _ = _tracker(stack)
    assert tracker.resolve("esc-nope") is None


def test_resolve_rejects_unknown_resolution(stack):
    tracker, _ = _tracker(stack)
    record, _ = tracker.prepare("proj-1", reason="r")
    with pytest.raises(ValueError, match="unknown escalation resolution"):
        tracker.resolve(record.escalation_id, resolution="shrug")


def test_resolve_without_task_store_is_safe(stack):
    """The 4D-compatible constructor (no task store) still resolves."""
    manager_store = ManagerStore(stack["store"])
    tracker = EscalationTracker(manager_store, stack["store"], stack["metrics"])
    record, _ = tracker.prepare("proj-1", reason="r")
    assert tracker.resolve(record.escalation_id) is not None


def test_escalate_and_resume_task_helpers(stack):
    tasks = stack["task_manager"]
    task = tasks.create_task("t", "s", "/r")
    assert task.state == TaskState.READY
    escalated = tasks.escalate_task(task.task_id, reason="needs a decision")
    assert escalated.state == TaskState.ESCALATED
    resumed = tasks.resume_task(task.task_id)
    assert resumed.state == TaskState.READY


def test_resume_task_requires_escalated_state(stack):
    from agent_bridge.taskstore import TaskConflictError

    tasks = stack["task_manager"]
    task = tasks.create_task("t", "s", "/r")
    # READY != expected ESCALATED -> a conflict, not a transition error.
    with pytest.raises(TaskConflictError):
        tasks.resume_task(task.task_id)