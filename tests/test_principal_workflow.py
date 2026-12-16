"""Phase 4E: unit tests for the principal-engineer workflow boundary.

Covers packet export (all kinds, error paths), response submission (the
closed set of boundary rejections: unknown packet, duplicate, stale
fingerprint, unauthorized action, contradiction), element-level failures,
persistence, and the escalation-linked packet flow.
"""

import pytest

from agent_bridge.jobs import JobManager
from agent_bridge.manager.cost import BudgetStore, BudgetTracker
from agent_bridge.manager.decisions import DecisionApplier
from agent_bridge.manager.escalation import EscalationTracker
from agent_bridge.manager.integration_auth import IntegrationAuthPolicy
from agent_bridge.manager.metrics import MetricsStore
from agent_bridge.manager.models import ManagerDecision
from agent_bridge.manager.principal_models import KIND_DEFAULT_ACTIONS
from agent_bridge.manager.principal_service import PrincipalWorkflow
from agent_bridge.manager.principal_store import PrincipalStore
from agent_bridge.manager.store import ManagerStore
from agent_bridge.models import Review, TaskAttempt, TaskState
from agent_bridge.taskstore import TaskStore
from agent_bridge.tasks import TaskManager


@pytest.fixture()
def stack(store):
    """Wire the full Phase 4E stack over a fresh JobStore (mirrors what
    BridgeService.__init__ builds)."""
    task_store = TaskStore(store)
    job_manager = JobManager(store)
    task_manager = TaskManager(task_store, job_manager)
    manager_store = ManagerStore(store)
    metrics = MetricsStore(store)
    budget = BudgetTracker(BudgetStore(store), _default_policy(), metrics=metrics)
    integration_auth = IntegrationAuthPolicy()
    escalation = EscalationTracker(
        manager_store, store, metrics,
        task_store=task_store, budget_tracker=budget,
    )
    applier = DecisionApplier(
        task_manager, task_store, escalation,
        job_store=store, integration_auth=integration_auth,
    )
    principal_store = PrincipalStore(store)
    workflow = PrincipalWorkflow(
        job_store=store,
        task_store=task_store,
        task_manager=task_manager,
        manager_store=manager_store,
        principal_store=principal_store,
        metrics=metrics,
        applier=applier,
        escalation_tracker=escalation,
    )
    return {
        "store": store,
        "task_store": task_store,
        "job_manager": job_manager,
        "task_manager": task_manager,
        "tasks": task_manager,
        "manager_store": manager_store,
        "metrics": metrics,
        "budget": budget,
        "escalation": escalation,
        "applier": applier,
        "principal_store": principal_store,
        "workflow": workflow,
    }


def _default_policy():
    from agent_bridge.config import CostPolicyConfig

    return CostPolicyConfig()


@pytest.fixture()
def project(stack):
    return stack["task_manager"].create_project("P", "/repo")


@pytest.fixture()
def milestone(stack, project):
    return stack["task_manager"].create_milestone(project.project_id, "M1")


@pytest.fixture()
def task(stack, project):
    return stack["task_manager"].create_task(
        "t", "spec", "/repo", project_id=project.project_id
    )


# ------------------------------------------------------------------- export


def test_export_project_init(stack, project):
    result = stack["workflow"].export_packet(
        "project_init", project.project_id, objective="Initialize."
    )
    assert result.packet.kind == "project_init"
    assert result.packet.permitted_actions == list(KIND_DEFAULT_ACTIONS["project_init"])
    assert not result.omitted
    assert "## Required response JSON" in result.markdown


def test_export_all_kinds_with_fixtures(stack, project, milestone, task):
    """Every packet kind exports successfully with its required fixture."""
    wf = stack["workflow"]
    wf.export_packet("project_init", project.project_id)
    wf.export_packet("milestone_plan", project.project_id,
                     milestone_id=milestone.milestone_id)
    wf.export_packet("architecture_decision", project.project_id,
                     objective="Choose a storage layer.")
    escalation, _ = stack["escalation"].prepare(
        project.project_id, task_id=task.task_id, reason="ambiguous spec",
        reason_class="architectural_ambiguity",
    )
    wf.export_packet("escalation_resolution", project.project_id,
                     escalation_id=escalation.escalation_id)
    stack["task_store"].insert_review(Review(
        review_id="rev-1", task_id=task.task_id, reviewer="manager",
        verdict="changes", findings="needs work",
    ))
    wf.export_packet("critical_review", project.project_id)
    wf.export_packet("milestone_acceptance", project.project_id,
                     milestone_id=milestone.milestone_id)


def test_export_unknown_kind_raises(stack, project):
    with pytest.raises(ValueError, match="unknown principal packet kind"):
        stack["workflow"].export_packet("nonsense", project.project_id)


def test_export_unknown_project_raises(stack):
    with pytest.raises(KeyError):
        stack["workflow"].export_packet("project_init", "proj-nope")


def test_export_unknown_permitted_action_raises(stack, project):
    with pytest.raises(ValueError, match="unknown permitted actions"):
        stack["workflow"].export_packet(
            "project_init", project.project_id, permitted=["shell_exec"]
        )


def test_export_escalation_resolution_requires_escalation(stack, project):
    with pytest.raises(ValueError, match="require an escalation_id"):
        stack["workflow"].export_packet(
            "escalation_resolution", project.project_id
        )


def test_export_marks_escalation_packet_rendered(stack, project, task):
    escalation, _ = stack["escalation"].prepare(
        project.project_id, task_id=task.task_id, reason="r",
        reason_class="scope_change",
    )
    stack["workflow"].export_packet(
        "escalation_resolution", project.project_id,
        escalation_id=escalation.escalation_id,
    )
    record = stack["manager_store"].get_escalation(escalation.escalation_id)
    assert record.status == "packet_rendered"


# ------------------------------------------------------------------ submit


def _export_milestone_plan(stack, project):
    return stack["workflow"].export_packet(
        "milestone_plan", project.project_id, objective="Approve."
    )


def test_principal_cannot_accept_unverified_milestone_requirements(stack, project):
    milestone = stack["tasks"].create_milestone(
        project.project_id, "guarded", verification_requirements=["tests pass"]
    )
    workflow = stack["workflow"]
    packet = workflow.export_packet(
        "milestone_acceptance", project.project_id, milestone_id=milestone.milestone_id
    ).packet
    result = workflow.submit_response(packet.packet_id, {
        "packet_id": packet.packet_id,
        "fingerprint": packet.fingerprint,
        "milestone_acceptances": [{"milestone_id": milestone.milestone_id, "verdict": "accept"}],
    })
    assert result.accepted
    assert any("evidence gates" in item["reason"] for item in result.failures)
    assert stack["task_store"].get_milestone(milestone.milestone_id).status == "draft"


def test_submit_valid_plan_response(stack, project):
    exp = _export_milestone_plan(stack, project)
    sub = stack["workflow"].submit_response(
        exp.packet.packet_id,
        {
            "packet_id": exp.packet.packet_id,
            "fingerprint": exp.packet.fingerprint,
            "rationale": "Coherent.",
            "milestone_plans": [
                {"milestone_title": "M-approved", "acceptance_criteria": ["c1"],
                 "tasks": []}
            ],
        },
    )
    assert sub.accepted
    assert sub.response_id
    created = sub.applied["milestones_created"]
    assert len(created) == 1
    milestone = stack["task_store"].get_milestone(created[0])
    assert milestone.status == "approved"
    # The packet is answered and the response persisted as accepted.
    record = stack["principal_store"].get_packet(exp.packet.packet_id)
    assert record.status == "answered"
    response = stack["principal_store"].get_response_by_packet(exp.packet.packet_id)
    assert response["validation"] == "accepted"


def test_submit_plan_materializes_tasks(stack, project):
    exp = _export_milestone_plan(stack, project)
    sub = stack["workflow"].submit_response(
        exp.packet.packet_id,
        {
            "packet_id": exp.packet.packet_id,
            "fingerprint": exp.packet.fingerprint,
            "milestone_plans": [
                {
                    "milestone_title": "M-with-tasks",
                    "tasks": [
                        {"title": "sub-1", "spec": "s", "repo_path": "/repo"}
                    ],
                }
            ],
        },
    )
    assert sub.accepted
    assert sub.applied["tasks_created"]
    created = stack["task_store"].list_tasks(project_id=project.project_id)
    titles = {t.title for t in created}
    assert "sub-1" in titles


def test_submit_unknown_packet_rejected_without_row(stack):
    sub = stack["workflow"].submit_response(
        "pkt-nope", {"packet_id": "pkt-nope", "fingerprint": "f"}
    )
    assert not sub.accepted
    assert sub.reason.startswith("unknown packet")
    assert sub.response_id == ""
    # No response row was persisted for an unknown packet.
    assert stack["principal_store"].get_response_by_packet("pkt-nope") is None


def test_submit_duplicate_rejected_and_reports_existing(stack, project):
    exp = _export_milestone_plan(stack, project)
    response = {
        "packet_id": exp.packet.packet_id,
        "fingerprint": exp.packet.fingerprint,
        "milestone_plans": [{"milestone_title": "M", "tasks": []}],
    }
    first = stack["workflow"].submit_response(exp.packet.packet_id, response)
    assert first.accepted
    second = stack["workflow"].submit_response(exp.packet.packet_id, response)
    assert not second.accepted
    assert second.reason.startswith("duplicate response")
    assert second.response_id == first.response_id


def test_submit_stale_fingerprint_rejected_and_consumes_slot(stack, project):
    exp = _export_milestone_plan(stack, project)
    stale = stack["workflow"].submit_response(
        exp.packet.packet_id,
        {"packet_id": exp.packet.packet_id, "fingerprint": "deadbeef"},
    )
    assert not stale.accepted
    assert stale.reason.startswith("stale response")
    # The rejected response consumed the packet's response slot: a corrected
    # decision requires re-exporting a fresh packet.
    corrected = stack["workflow"].submit_response(
        exp.packet.packet_id,
        {"packet_id": exp.packet.packet_id, "fingerprint": exp.packet.fingerprint,
         "milestone_plans": [{"milestone_title": "M", "tasks": []}]},
    )
    assert not corrected.accepted
    assert corrected.reason.startswith("duplicate response")


def test_submit_unauthorized_action_rejected(stack, project):
    exp = _export_milestone_plan(stack, project)
    # integration_directive is not permitted for a milestone_plan packet.
    sub = stack["workflow"].submit_response(
        exp.packet.packet_id,
        {
            "packet_id": exp.packet.packet_id,
            "fingerprint": exp.packet.fingerprint,
            "integration_directives": [
                {"task_id": "t", "status": "merged", "decided_by": "principal"}
            ],
        },
    )
    assert not sub.accepted
    assert sub.reason.startswith("unauthorized action")


def test_submit_contradictory_verdicts_rejected(stack, project, task):
    exp = stack["workflow"].export_packet("critical_review", project.project_id)
    sub = stack["workflow"].submit_response(
        exp.packet.packet_id,
        {
            "packet_id": exp.packet.packet_id,
            "fingerprint": exp.packet.fingerprint,
            "review_verdicts": [
                {"task_id": task.task_id, "verdict": "approve"},
                {"task_id": task.task_id, "verdict": "reject"},
            ],
        },
    )
    assert not sub.accepted
    assert sub.reason.startswith("contradictory decisions")


def test_submit_element_failure_does_not_abort_rest(stack, project, task):
    """An unknown task reference fails its element only; the valid elements
    still apply and the response is accepted."""
    exp = stack["workflow"].export_packet(
        "milestone_plan", project.project_id, objective="Approve."
    )
    # milestone_plan packets permit corrective_action; pair a valid plan with
    # a review-verdict-bearing response is unauthorized, so instead exercise
    # element failures through a task-bearing plan with a bad milestone ref.
    sub = stack["workflow"].submit_response(
        exp.packet.packet_id,
        {
            "packet_id": exp.packet.packet_id,
            "fingerprint": exp.packet.fingerprint,
            "milestone_plans": [
                {
                    "milestone_title": "M",
                    "tasks": [
                        {"title": "ok-task", "spec": "s", "repo_path": "/r"},
                        {"title": "bad-task", "spec": "s", "repo_path": "/r",
                         "milestone_id": "ms-doesnotexist"},
                    ],
                }
            ],
        },
    )
    assert sub.accepted
    assert sub.applied["tasks_created"]
    assert sub.failures, "expected an element failure for the bad milestone ref"
    assert any("ms-doesnotexist" in f["reason"] or "milestone" in f["reason"]
               for f in sub.failures)


# --------------------------------------------------------------- escalation


def test_escalation_resolution_proceed_resumes_task(stack, project, task):
    stack["task_manager"].escalate_task(task.task_id, reason="ambiguous")
    escalation, _ = stack["escalation"].prepare(
        project.project_id, task_id=task.task_id, reason="ambiguous spec",
        reason_class="architectural_ambiguity",
    )
    exp = stack["workflow"].export_packet(
        "escalation_resolution", project.project_id,
        escalation_id=escalation.escalation_id,
    )
    sub = stack["workflow"].submit_response(
        exp.packet.packet_id,
        {
            "packet_id": exp.packet.packet_id,
            "fingerprint": exp.packet.fingerprint,
            "escalation_resolutions": [
                {"escalation_id": escalation.escalation_id,
                 "resolution": "proceed", "directives": []}
            ],
        },
    )
    assert sub.accepted
    record = stack["manager_store"].get_escalation(escalation.escalation_id)
    assert record.status == "resolved"
    resumed = stack["task_store"].get_task(task.task_id)
    assert resumed.state == TaskState.READY


def test_escalation_resolution_cancel_cancels_task(stack, project, task):
    stack["task_manager"].escalate_task(task.task_id, reason="out of scope")
    escalation, _ = stack["escalation"].prepare(
        project.project_id, task_id=task.task_id, reason="scope change",
        reason_class="scope_change",
    )
    exp = stack["workflow"].export_packet(
        "escalation_resolution", project.project_id,
        escalation_id=escalation.escalation_id,
    )
    sub = stack["workflow"].submit_response(
        exp.packet.packet_id,
        {
            "packet_id": exp.packet.packet_id,
            "fingerprint": exp.packet.fingerprint,
            "escalation_resolutions": [
                {"escalation_id": escalation.escalation_id,
                 "resolution": "cancel"}
            ],
        },
    )
    assert sub.accepted
    cancelled = stack["task_store"].get_task(task.task_id)
    assert cancelled.state == TaskState.CANCELLED


# ------------------------------------------------- applier: integration auth


def _drive_to_awaiting_review(stack, task):
    ts = stack["task_store"]
    ts.set_task_state(task.task_id, TaskState.QUEUED, expected_state=TaskState.READY)
    ts.set_task_state(task.task_id, TaskState.RUNNING, expected_state=TaskState.QUEUED)
    ts.set_task_state(
        task.task_id, TaskState.AWAITING_REVIEW, expected_state=TaskState.RUNNING
    )


def test_applier_skips_merged_without_approving_review(stack, project, task):
    """A ``merged`` directive without an approving review record is refused
    by the applier's integration-authorization check (verification
    evidence is required before integration approval)."""
    _drive_to_awaiting_review(stack, task)
    # Move to AWAITING_INTEGRATION *without* recording a review.
    stack["task_store"].set_task_state(
        task.task_id, TaskState.AWAITING_INTEGRATION,
        expected_state=TaskState.AWAITING_REVIEW,
    )
    decision = ManagerDecision(
        batch_id="b1",
        integration_directives=[
            {"task_id": task.task_id, "status": "merged", "decided_by": "manager"}
        ],
    )
    outcome = stack["applier"].apply(decision, project.project_id)
    assert outcome.integrations_recorded == []
    assert outcome.skipped
    assert "verification evidence" in outcome.skipped[0]["reason"]
    # The task did not complete.
    assert stack["task_store"].get_task(task.task_id).state != TaskState.COMPLETED


def test_applier_records_routine_integration_by_manager(stack, project, task):
    _drive_to_awaiting_review(stack, task)
    stack["tasks"].record_review(task.task_id, reviewer="manager", verdict="approve")
    assert (
        stack["task_store"].get_task(task.task_id).state
        == TaskState.AWAITING_INTEGRATION
    )
    decision = ManagerDecision(
        batch_id="b2",
        integration_directives=[
            {"task_id": task.task_id, "status": "merged", "decided_by": "manager"}
        ],
    )
    outcome = stack["applier"].apply(decision, project.project_id)
    assert outcome.integrations_recorded == [task.task_id]
    assert stack["task_store"].get_task(task.task_id).state == TaskState.COMPLETED


def test_applier_blocks_high_risk_for_non_privileged(stack, project):
    high_risk = stack["task_manager"].create_task(
        "hr", "spec", "/repo", project_id=project.project_id,
        metadata={"high_risk": True},
    )
    _drive_to_awaiting_review(stack, high_risk)
    stack["tasks"].record_review(high_risk.task_id, reviewer="manager", verdict="approve")
    decision = ManagerDecision(
        batch_id="b3",
        integration_directives=[
            {
                "task_id": high_risk.task_id,
                "status": "merged",
                "decided_by": "manager",
            }
        ],
    )
    outcome = stack["applier"].apply(decision, project.project_id)
    assert outcome.integrations_recorded == []
    assert "high-risk" in outcome.skipped[0]["reason"]
    # A principal may approve the same high-risk integration.
    decision2 = ManagerDecision(
        batch_id="b4",
        integration_directives=[
            {
                "task_id": high_risk.task_id,
                "status": "merged",
                "decided_by": "principal",
            }
        ],
    )
    outcome2 = stack["applier"].apply(decision2, project.project_id)
    assert outcome2.integrations_recorded == [high_risk.task_id]


def test_applier_blocks_worker_self_approval(stack, project, task):
    """A worker never approves its own integration, in any mode — the
    applier enforces this via the attempt's job worker id."""
    _drive_to_awaiting_review(stack, task)
    stack["tasks"].record_review(task.task_id, reviewer="manager", verdict="approve")
    job = stack["job_manager"].create_job("t", "/repo", worker_id="w1")
    stack["task_store"].insert_attempt(
        TaskAttempt(
            attempt_id="att-1", task_id=task.task_id, attempt_no=1,
            job_id=job.job_id,
        )
    )
    decision = ManagerDecision(
        batch_id="b5",
        integration_directives=[
            {"task_id": task.task_id, "status": "merged", "decided_by": "w1"}
        ],
    )
    outcome = stack["applier"].apply(decision, project.project_id)
    assert outcome.integrations_recorded == []
    assert "never approve" in outcome.skipped[0]["reason"]


# ------------------------------------------------------------- metrics/events


def test_submission_counters(stack, project):
    exp = _export_milestone_plan(stack, project)
    stack["workflow"].submit_response(
        exp.packet.packet_id,
        {"packet_id": exp.packet.packet_id, "fingerprint": exp.packet.fingerprint},
    )
    counters = stack["metrics"].all()
    assert counters["principal.packets_generated"] >= 1
    assert counters["principal.responses_submitted"] >= 1
    # The empty response is accepted (a valid "no action" decision).
    assert counters["principal.responses_accepted"] >= 1


def test_decision_recorded_event_emitted(stack, project):
    exp = _export_milestone_plan(stack, project)
    stack["workflow"].submit_response(
        exp.packet.packet_id,
        {"packet_id": exp.packet.packet_id, "fingerprint": exp.packet.fingerprint},
    )
    kinds = {
        row[0]
        for row in stack["store"].connection.execute("SELECT kind FROM events")
    }
    assert "principal.packet_rendered" in kinds
    assert "principal.decision_recorded" in kinds
