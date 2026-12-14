"""Phase 4D: unit tests for the manager components.

Covers the boundary models, packet rendering/parsing, the manager store
(escalation dedupe, batch/decision idempotency), the escalation tracker, the
metrics store, and the decision applier (including topological plan DAGs and
stale-reference handling).
"""

import json

import pytest
from pydantic import ValidationError

from agent_bridge.jobs import JobManager
from agent_bridge.manager.decisions import DecisionApplier
from agent_bridge.manager.escalation import (
    EscalationTracker,
    classify_severity,
    compute_fingerprint,
)
from agent_bridge.manager.metrics import MetricsStore
from agent_bridge.manager.models import (
    EscalationRequest,
    IntegrationDirective,
    ManagerDecision,
    ManagerPacket,
    ReviewItem,
    ReviewVerdict,
    TaskDelta,
    TaskSubmission,
)
from agent_bridge.manager.packet import (
    extract_decision_json,
    parse_decision,
    render_manager_packet,
)
from agent_bridge.manager.store import ManagerStore
from agent_bridge.models import TaskState
from agent_bridge.taskstore import TaskStore
from agent_bridge.tasks import TaskManager


@pytest.fixture()
def stack(store):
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


# ================================================================= models


def test_packet_milestone_context_is_bounded():
    with pytest.raises(ValidationError):
        ManagerPacket(batch_id="b", project_id="p", milestone_context="x" * 2049)


def test_review_item_summary_is_bounded():
    with pytest.raises(ValidationError):
        ReviewItem(task_id="t", summary="x" * 601)


def test_decision_rationale_is_bounded():
    with pytest.raises(ValidationError):
        ManagerDecision(batch_id="b", rationale="x" * 1001)


def test_review_verdict_is_closed_set():
    with pytest.raises(ValidationError):
        ReviewVerdict(task_id="t", verdict="maybe")


def test_integration_status_is_closed_set():
    with pytest.raises(ValidationError):
        IntegrationDirective(task_id="t", status="force-push")


def test_task_submission_budget_positive():
    with pytest.raises(ValidationError):
        TaskSubmission(title="t", spec="s", max_attempts=0)


def test_decision_is_empty():
    assert ManagerDecision(batch_id="b").is_empty is True
    assert ManagerDecision(
        batch_id="b", review_verdicts=[ReviewVerdict(task_id="t", verdict="approve")]
    ).is_empty is False


# ================================================================= packet


def test_render_is_within_budget_even_with_large_input():
    packet = ManagerPacket(
        batch_id="b",
        project_id="p",
        milestone_context="c" * 2000,
        review_items=[
            ReviewItem(task_id=f"t{i}", summary="s" * 600, files_changed=[f"f{i}.py"])
            for i in range(50)
        ],
        task_deltas=[
            TaskDelta(task_id=f"d{i}", state="READY", title=f"t{i}")
            for i in range(50)
        ],
    )
    rendered = render_manager_packet(packet, budget_bytes=4096)
    assert len(rendered) <= 4096
    # The decision template is always present and intact.
    assert "## Required decision JSON" in rendered


def test_render_truncates_oversized_sections():
    packet = ManagerPacket(
        batch_id="b",
        project_id="p",
        review_items=[ReviewItem(task_id=f"t{i}", summary="s" * 100) for i in range(100)],
    )
    rendered = render_manager_packet(packet, max_items_per_section=10)
    assert "more review items omitted" in rendered


def test_extract_decision_json_variants():
    payload = {"a": 1}
    assert extract_decision_json(json.dumps(payload)) == payload
    assert extract_decision_json(f"```json\n{json.dumps(payload)}\n```") == payload
    assert extract_decision_json(f"prose {json.dumps(payload)} tail") == payload
    with pytest.raises(ValueError):
        extract_decision_json("no json here")


def test_parse_decision_binds_batch_id():
    reply = json.dumps({"batch_id": "wrong", "rationale": "r"})
    decision = parse_decision(reply, "right")
    assert decision.batch_id == "right"


def test_parse_decision_rejects_invalid_schema():
    with pytest.raises(ValidationError):
        parse_decision(json.dumps({"review_verdicts": [{"task_id": "t", "verdict": "nope"}]}), "b")


# ================================================================= store


def test_upsert_open_escalation_dedupes(stack):
    ms = stack["manager_store"]
    first, created1 = ms.upsert_open_escalation(
        project_id="p", fingerprint="fp", task_id="t", severity="warning"
    )
    second, created2 = ms.upsert_open_escalation(
        project_id="p", fingerprint="fp", task_id="t", severity="warning"
    )
    assert created1 is True
    assert created2 is False
    assert first.escalation_id == second.escalation_id
    assert second.occurrences == 2


def test_insert_decision_idempotent_by_batch(stack):
    ms = stack["manager_store"]
    ok1, id1 = ms.insert_decision(batch_id="b", project_id="p", decision={"a": 1})
    ok2, id2 = ms.insert_decision(batch_id="b", project_id="p", decision={"a": 2})
    assert (ok1, ok2) == (True, False)
    assert id1 == id2
    # The first decision is the one persisted.
    stored = ms.get_decision_by_batch("b")
    assert stored["decision"] == {"a": 1}


def test_insert_batch_idempotent(stack):
    ms = stack["manager_store"]
    assert ms.insert_batch(batch_id="b", project_id="p", cursor_start=1, cursor_end=2) is True
    assert ms.insert_batch(batch_id="b", project_id="p", cursor_start=1, cursor_end=2) is False


# ================================================================= escalation


def test_fingerprint_is_normalizing_and_deterministic():
    a = compute_fingerprint("p", "t", "worker", "Test Failed")
    b = compute_fingerprint("p", "t", "worker", "test   failed")
    c = compute_fingerprint("p", "t", "worker", "other")
    assert a == b
    assert a != c


def test_classify_severity():
    assert classify_severity({"attempt_budget_exhausted": True}) == "critical"
    assert classify_severity({"identical_failure_count": 3}) == "critical"
    assert classify_severity({"deadline_exceeded": True}) == "warning"
    assert classify_severity({"irrelevant": True}) is None
    assert classify_severity(None) is None


def test_tracker_prepare_dedupes_and_emits(stack):
    et = stack["escalation"]
    tm = stack["task_manager"]
    proj = tm.create_project("p", "/repo")
    r1, c1 = et.prepare(proj.project_id, task_id="t1", failure_class="worker",
                        error_message="boom")
    r2, c2 = et.prepare(proj.project_id, task_id="t1", failure_class="worker",
                        error_message="BOOM")
    assert (c1, c2) == (True, False)
    assert r2.occurrences == 2
    events = stack["store"].list_events(since_cursor=0)
    assert sum(1 for e in events if e.kind == "escalation.created") == 1
    assert stack["metrics"].get("escalations.prepared") == 1


def test_tracker_severity_takes_higher_of_request_and_signals(stack):
    et = stack["escalation"]
    tm = stack["task_manager"]
    proj = tm.create_project("p", "/repo")
    # Manager requests warning, but a critical signal is present -> critical.
    record, _ = et.prepare(
        proj.project_id, task_id="t", severity="warning", reason="r",
        signals={"attempt_budget_exhausted": True},
    )
    assert record.severity == "critical"


# ================================================================= metrics


def test_metrics_increment_and_snapshot(stack):
    m = stack["metrics"]
    m.increment("manager.invocations")
    m.increment("manager.invocations", by=2)
    m.set("tasks.completed", 5)
    snap = m.snapshot()
    assert snap["manager.invocations"] == 3
    assert snap["tasks.completed"] == 5


def test_metrics_derived_from_events_and_jobs(stack):
    tm = stack["task_manager"]
    jm = stack["job_manager"]
    proj = tm.create_project("p", "/repo")
    task = tm.create_task(title="t", spec="s", repo_path="/r", project_id=proj.project_id)
    _, _, job = tm.submit_attempt(task.task_id)
    jm.assign_worker(job.job_id, "w1")
    jm.mark_running(job.job_id)
    jm.complete_job(job.job_id, {"summary": "ok", "input_tokens": 10, "output_tokens": 5})
    tm.on_job_finished(job.job_id)
    derived = stack["metrics"].derived()
    assert derived["worker.attempts"] == 1
    assert derived["worker.tokens_in"] == 10
    assert derived["worker.tokens_out"] == 5
    assert derived["events.total"] > 0


# ================================================================= applier


def test_applier_creates_simple_task(stack):
    tm = stack["task_manager"]
    proj = tm.create_project("p", "/repo/demo")
    decision = ManagerDecision(
        batch_id="b",
        task_submissions=[TaskSubmission(title="new", spec="s", acceptance_criteria=["c"])],
    )
    result = stack["applier"].apply(decision, proj.project_id)
    assert len(result.created_tasks) == 1
    task = tm.get_task(result.created_tasks[0])
    assert task.title == "new"
    assert task.state is TaskState.READY


def test_applier_resolves_intra_batch_dependency_dag(stack):
    tm = stack["task_manager"]
    proj = tm.create_project("p", "/repo/demo")
    # B depends on A via key; B is listed first (forward reference).
    decision = ManagerDecision(
        batch_id="b",
        task_submissions=[
            TaskSubmission(title="B", spec="sb", depends_on=["a"], key="b"),
            TaskSubmission(title="A", spec="sa", key="a"),
        ],
    )
    result = stack["applier"].apply(decision, proj.project_id)
    assert result.skipped == []
    by_title = {tm.get_task(tid).title: tm.get_task(tid) for tid in result.created_tasks}
    assert by_title["A"].state is TaskState.READY
    assert by_title["B"].state is TaskState.PENDING_DEPS
    assert stack["task_store"].list_dependencies(by_title["B"].task_id) == [
        by_title["A"].task_id
    ]


def test_applier_skips_unresolvable_dependency(stack):
    tm = stack["task_manager"]
    proj = tm.create_project("p", "/repo/demo")
    decision = ManagerDecision(
        batch_id="b",
        task_submissions=[TaskSubmission(title="X", spec="s", depends_on=["ghost"])],
    )
    result = stack["applier"].apply(decision, proj.project_id)
    assert result.created_tasks == []
    assert any("unresolvable" in s["reason"] for s in result.skipped)


def test_applier_stale_review_is_skipped_not_raised(stack):
    tm = stack["task_manager"]
    proj = tm.create_project("p", "/repo/demo")
    task = tm.create_task(title="t", spec="s", repo_path="/r", project_id=proj.project_id)
    # Task is READY, not AWAITING_REVIEW -> the review verdict is stale.
    decision = ManagerDecision(
        batch_id="b",
        review_verdicts=[ReviewVerdict(task_id=task.task_id, verdict="approve")],
    )
    result = stack["applier"].apply(decision, proj.project_id)
    assert result.reviews_recorded == []
    assert len(result.skipped) == 1
    assert tm.get_task(task.task_id).state is TaskState.READY


def test_applier_submit_flag_collects_ready_tasks(stack):
    tm = stack["task_manager"]
    proj = tm.create_project("p", "/repo/demo")
    decision = ManagerDecision(
        batch_id="b",
        task_submissions=[
            TaskSubmission(title="run", spec="s", submit=True, worker_id="w1"),
            TaskSubmission(title="wait", spec="s", submit=True),  # READY -> submitted
        ],
    )
    result = stack["applier"].apply(decision, proj.project_id)
    assert len(result.tasks_to_submit) == 2
    assert result.tasks_to_submit[0] == (result.created_tasks[0], "w1")


def test_applier_escalation_request_prepared(stack):
    tm = stack["task_manager"]
    proj = tm.create_project("p", "/repo/demo")
    decision = ManagerDecision(
        batch_id="b",
        escalation_requests=[
            EscalationRequest(task_id="t", severity="critical", reason="stuck")
        ],
    )
    result = stack["applier"].apply(decision, proj.project_id)
    assert len(result.escalations_prepared) == 1
    assert len(stack["manager_store"].list_escalations(project_id=proj.project_id)) == 1


def test_applier_principal_questions_recorded(stack):
    tm = stack["task_manager"]
    proj = tm.create_project("p", "/repo/demo")
    decision = ManagerDecision(batch_id="b", principal_questions=["should we?"])
    result = stack["applier"].apply(decision, proj.project_id)
    assert result.principal_questions == ["should we?"]

# ============================================ Phase 4F.2: applier integration routing


def _drive_to_integration_gate(stack, project_id, repo="/r"):
    """Create a task, run one attempt to completion, and approve it, so the
    task sits in AWAITING_INTEGRATION. Returns (task, attempt)."""
    tm = stack["task_manager"]
    jm = stack["job_manager"]
    task = tm.create_task(title="t", spec="s", repo_path=repo, project_id=project_id)
    claimed, att, job = tm.submit_attempt(task.task_id, "w1")
    jm.assign_worker(job.job_id, "w1")
    jm.mark_running(job.job_id)
    jm.complete_job(job.job_id, {"summary": "done"})
    tm.on_job_finished(job.job_id)
    tm.record_review(task.task_id, reviewer="manager", verdict="approve", attempt_id=att.attempt_id)
    return task, att


def test_applier_review_verdict_binds_latest_attempt(stack):
    """Phase 4F.2: manager review verdicts are recorded bound to the exact
    attempt under review (the executor rejects unbound/stale approvals)."""
    tm = stack["task_manager"]
    jm = stack["job_manager"]
    proj = tm.create_project("p", "/repo/demo")
    task2 = tm.create_task(title="t2", spec="s", repo_path="/r", project_id=proj.project_id)
    claimed, att2, job2 = tm.submit_attempt(task2.task_id, "w1")
    jm.assign_worker(job2.job_id, "w1")
    jm.mark_running(job2.job_id)
    jm.complete_job(job2.job_id, {"summary": "done"})
    tm.on_job_finished(job2.job_id)
    assert tm.get_task(task2.task_id).state is TaskState.AWAITING_REVIEW

    decision = ManagerDecision(
        batch_id="b",
        review_verdicts=[ReviewVerdict(task_id=task2.task_id, verdict="approve")],
    )
    result = stack["applier"].apply(decision, proj.project_id)
    assert result.reviews_recorded == [task2.task_id]
    reviews = stack["task_store"].list_reviews(task2.task_id)
    assert len(reviews) == 1
    assert reviews[0].attempt_id == att2.attempt_id


def test_applier_autonomous_merged_directive_requests_integration(stack):
    """Phase 4F.2: on a project that opted into autonomous integration, a
    ``merged`` directive opens a durable request (task stays
    AWAITING_INTEGRATION) instead of recording the integration."""
    tm = stack["task_manager"]
    proj = tm.create_project(
        "p", "/repo/demo", metadata={"autonomous_integration": True}
    )
    task, att = _drive_to_integration_gate(stack, proj.project_id)

    decision = ManagerDecision(
        batch_id="b",
        integration_directives=[
            IntegrationDirective(
                task_id=task.task_id, status="merged", decided_by="manager"
            )
        ],
    )
    result = stack["applier"].apply(decision, proj.project_id)

    assert result.integrations_requested == [task.task_id]
    assert result.integrations_recorded == []
    assert (
        stack["task_store"].get_task_or_raise(task.task_id).state
        is TaskState.AWAITING_INTEGRATION
    )
    request = stack["task_store"].find_pending_integration(task.task_id)
    assert request is not None
    assert request.status == "requested"
    assert request.decided_by == "manager"


def test_applier_non_autonomous_merged_directive_records(stack):
    """Without the explicit opt-in, the record-only behavior is unchanged:
    the merged directive transitions the task immediately (the reviewer
    executes the git merge by hand)."""
    tm = stack["task_manager"]
    proj = tm.create_project("p", "/repo/demo")
    task, att = _drive_to_integration_gate(stack, proj.project_id)

    decision = ManagerDecision(
        batch_id="b",
        integration_directives=[
            IntegrationDirective(
                task_id=task.task_id, status="merged", decided_by="manager"
            )
        ],
    )
    result = stack["applier"].apply(decision, proj.project_id)

    assert result.integrations_recorded == [task.task_id]
    assert result.integrations_requested == []
    assert (
        stack["task_store"].get_task_or_raise(task.task_id).state
        is TaskState.COMPLETED
    )
    integration = stack["task_store"].get_integration(task.task_id)
    assert integration.status == "merged"


def test_applier_autonomous_non_merged_directive_still_records(stack):
    """Only ``merged`` directives route to the executor; conflict/rejected/
    skipped keep the record-only path even on autonomous projects."""
    tm = stack["task_manager"]
    proj = tm.create_project(
        "p", "/repo/demo", metadata={"autonomous_integration": True}
    )
    task, att = _drive_to_integration_gate(stack, proj.project_id)

    decision = ManagerDecision(
        batch_id="b",
        integration_directives=[
            IntegrationDirective(
                task_id=task.task_id,
                status="conflict",
                decided_by="manager",
                conflict_notes="diverged",
            )
        ],
    )
    result = stack["applier"].apply(decision, proj.project_id)

    assert result.integrations_recorded == [task.task_id]
    assert result.integrations_requested == []
    assert (
        stack["task_store"].get_task_or_raise(task.task_id).state
        is TaskState.ESCALATED
    )
