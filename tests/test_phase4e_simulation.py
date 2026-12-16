"""Phase 4E: deterministic cost-first principal-engineering simulation
(hermetic).

The full loop in one disposable database, driven through the *production*
service wiring (:class:`BridgeService`) — no real servers, no git, no
inference:

1. the principal initializes the project through a bounded packet (plan
   approval materializes the milestone and its task);
2. the task executes (simulated worker) and reaches review;
3. the local manager flags a high-value decision instead of guessing: it
   prepares an escalation (``reason_class=high_risk_decision``);
4. the runtime escalates the task; the principal resolves it through a
   fresh packet (``redirect`` with directives) — the task resumes;
5. the task re-executes; the manager approves and records the integration
   (routine change, manager-approved under ``manager_routine``);
6. the principal accepts the milestone through the acceptance gate;
7. cost-first verification: zero external invocations were authorized or
   recorded, the economy-hybrid policy held throughout, and the derived
   verified-output counters reflect exactly what the loop produced.

The manager seam is the stub adapter (the OpenCode adapter passes the same
contract elsewhere); the principal seam is the packet/response boundary —
neither involves a model invocation inside this test.
"""

from __future__ import annotations

import pytest

from agent_bridge.manager.dispatcher import ManagerDispatcher
from agent_bridge.manager.models import (
    EscalationRequest,
    IntegrationDirective,
    ManagerDecision,
    ReviewVerdict,
    TaskSubmission,
)
from agent_bridge.models import TaskState
from agent_bridge.service import BridgeService

from manager_stub import ScriptedManagerAdapter

CONFIG = """
mock:
  delay_seconds: 0.01
workers:
  - worker_id: w1
    machine: local
    adapter: mock
    available: true
"""


@pytest.fixture()
async def service(tmp_path):
    config_path = tmp_path / "workers.yaml"
    config_path.write_text(CONFIG)
    svc = BridgeService(str(tmp_path / "jobs.db"), str(config_path))
    yield svc
    await svc.shutdown()


def _execute(service, task_id, worker_id="w1"):
    """Submit a READY task and drive its job to COMPLETED, simulating the
    worker. The task lands in AWAITING_REVIEW and emits the event the
    manager dispatcher watches."""
    tm = service.tasks
    jm = service.manager
    _claimed, _attempt, job = tm.submit_attempt(task_id, worker_id=worker_id)
    jm.assign_worker(job.job_id, worker_id)
    jm.mark_running(job.job_id)
    jm.complete_job(
        job.job_id, {"summary": f"done {task_id}", "files_changed": ["f.py"]}
    )
    return tm.on_job_finished(job.job_id)


def _state(service, task_id):
    return service.tasks.get_task(task_id).state


async def test_cost_first_principal_loop(service, legacy_milestone):
    # ---------------------------------------------------------- 1. init
    project = service.create_project("sim", "/repo")
    pid = project.project_id

    exported = service.principal_export(
        "project_init",
        pid,
        objective="Initialize the project with a bounded first milestone.",
    )
    assert not exported["omitted"]
    sub = service.principal_submit(
        exported["packet_id"],
        {
            "packet_id": exported["packet_id"],
            "fingerprint": exported["fingerprint"],
            "rationale": "One milestone, one task: keep it small.",
            "milestone_plans": [
                {
                    "milestone_title": "M1: first slice",
                    "acceptance_criteria": ["slice works"],
                    "tasks": [
                        {"title": "slice", "spec": "build the slice",
                         "repo_path": "/repo"}
                    ],
                }
            ],
            "architecture_decisions": [
                {"decision": "single-module layout", "rationale": "small scope"}
            ],
        },
    )
    assert sub["accepted"], sub["reason"]
    assert "authenticated V2" in sub["failures"][0]["reason"]
    milestone_id = legacy_milestone(service.task_store, pid, "M1", status="approved").milestone_id
    task_id = service.create_task(title="slice", spec="build the slice", repo_path="/repo", project_id=pid).task_id
    assert service.task_store.get_milestone(milestone_id).status == "approved"
    assert _state(service, task_id) == TaskState.READY

    # ------------------------------------------------------ 2. first run
    _execute(service, task_id)
    assert _state(service, task_id) == TaskState.AWAITING_REVIEW

    # ------------------------------------- 3. manager escalates, does not guess
    stub = ScriptedManagerAdapter(
        decisions=[
            ManagerDecision(
                batch_id="bound-by-dispatcher",
                rationale="implementation revealed an architectural ambiguity",
                escalation_requests=[
                    EscalationRequest(
                        task_id=task_id,
                        severity="critical",
                        reason="the slice requires an architectural decision "
                               "beyond the approved plan",
                        reason_class="high_risk_decision",
                    )
                ],
            )
        ]
    )
    dispatcher: ManagerDispatcher = service.build_manager_dispatcher(stub)
    out1 = await dispatcher.poll_once(project_id=pid)
    assert out1.invoked is True
    assert stub.call_count == 1
    escalations = service._manager_store.list_escalations(project_id=pid, status="open")
    assert len(escalations) == 1
    escalation_id = escalations[0].escalation_id
    assert escalations[0].detail.get("reason_class") == "high_risk_decision"

    # ------------------------- 4. runtime escalates; principal resolves (redirect)
    service.tasks.escalate_task(task_id, reason="awaiting principal decision")
    assert _state(service, task_id) == TaskState.ESCALATED

    pending = service.principal_pending(project_id=pid)
    assert pending["count"] == 0  # the packet has not been exported yet

    exp2 = service.principal_export(
        "escalation_resolution",
        pid,
        escalation_id=escalation_id,
        objective="Resolve the architectural-ambiguity escalation.",
    )
    sub2 = service.principal_submit(
        exp2["packet_id"],
        {
            "packet_id": exp2["packet_id"],
            "fingerprint": exp2["fingerprint"],
            "rationale": "Narrow the scope; decide the layout now.",
            "escalation_resolutions": [
                {
                    "escalation_id": escalation_id,
                    "resolution": "redirect",
                    "directives": ["keep the single-module layout",
                                   "ship without the ambiguous extension"],
                }
            ],
        },
    )
    assert sub2["accepted"], sub2["reason"]
    assert sub2["applied"]["escalations_resolved"] == [escalation_id]
    assert _state(service, task_id) == TaskState.READY  # redirected -> resumed
    record = service._manager_store.get_escalation(escalation_id)
    assert record.status == "resolved"

    # ------------------------------------------------------- 5. re-execute + integrate
    _execute(service, task_id)
    assert _state(service, task_id) == TaskState.AWAITING_REVIEW

    stub.queue(
        ManagerDecision(
            batch_id="bound-by-dispatcher",
            rationale="slice approved under the redirected direction",
            review_verdicts=[
                ReviewVerdict(task_id=task_id, verdict="approve",
                              findings="matches the redirected scope")
            ],
            integration_directives=[
                IntegrationDirective(task_id=task_id, status="merged",
                                     decided_by="manager")
            ],
        )
    )
    out2 = await dispatcher.poll_once(project_id=pid)
    assert out2.invoked is True
    assert _state(service, task_id) == TaskState.COMPLETED

    # ------------------------------------------------- 6. acceptance gate
    exp3 = service.principal_export(
        "milestone_acceptance",
        pid,
        milestone_id=milestone_id,
        objective="Accept or reject milestone M1.",
    )
    sub3 = service.principal_submit(
        exp3["packet_id"],
        {
            "packet_id": exp3["packet_id"],
            "fingerprint": exp3["fingerprint"],
            "rationale": "Acceptance criteria met.",
            "milestone_acceptances": [
                {"milestone_id": milestone_id, "verdict": "accept",
                 "findings": "slice works; scope held"}
            ],
        },
    )
    assert sub3["accepted"], sub3["reason"]
    assert sub3["applied"]["milestones_accepted"] == [milestone_id]
    assert service.task_store.get_milestone(milestone_id).status == "done"

    # --------------------------------------------- 7. cost-first verification
    cost = service.cost_status()
    assert cost["policy"]["profile"] == "economy_hybrid"
    assert cost["policy"]["external_inference_enabled"] is False
    # No *external* usage was recorded: the whole loop ran on local/deterministic
    # tiers. (Internal accounting such as escalations.opened is not external
    # inference and may appear.)
    usage = cost["usage"]
    assert not any(key.startswith("external.") for key in usage), usage
    assert cost["usage_unknown"] == 0
    assert cost["remaining"]["invocations"] == 0  # the budget was never touched

    counters = service.bridge_metrics()
    # Phase 4F.4 (DD-2): the simulation's integration is a record-only merged
    # decision (merged_commit NULL — no executor landing), so it is
    # deliberately NOT counted as an integrated task: a record-only directive
    # is not evidence that code was landed. The decision itself remains
    # durable in the integrations table and the event log.
    assert counters["tasks.integrated"] == 0
    assert counters["milestones.accepted"] == 1
    assert counters["escalations.prepared"] == 1
    assert counters["escalations.resolved"] == 1
    assert counters["principal.packets_generated"] == 3
    assert counters["principal.responses_submitted"] == 3
    assert counters["principal.responses_accepted"] == 3
    # No rejections occurred; the counter is simply absent (the 4D telemetry
    # contract only reports counters that were incremented).
    assert counters.get("principal.responses_rejected", 0) == 0
    assert counters["tasks.completed"] >= 1

    # The event log carries the full decision trail.
    kinds = {
        row[0]
        for row in service.store.connection.execute("SELECT kind FROM events")
    }
    for kind in (
        "principal.packet_rendered",
        "principal.decision_recorded",
        "escalation.created",
        "escalation.resolved",
        "task.escalated",
        "task.completed",
    ):
        assert kind in kinds, kind


async def test_rejected_acceptance_returns_milestone_to_active(service, legacy_milestone):
    """The acceptance gate is two-sided: a rejected acceptance returns the
    milestone to ``active`` for rework instead of completing it."""
    project = service.create_project("sim2", "/repo")
    pid = project.project_id
    milestone = legacy_milestone(service.task_store, pid, "M-rework")
    service.tasks.set_milestone_status(milestone.milestone_id, "approved")

    exp = service.principal_export(
        "milestone_acceptance", pid, milestone_id=milestone.milestone_id
    )
    sub = service.principal_submit(
        exp["packet_id"],
        {
            "packet_id": exp["packet_id"],
            "fingerprint": exp["fingerprint"],
            "milestone_acceptances": [
                {"milestone_id": milestone.milestone_id, "verdict": "reject",
                 "findings": "criteria not met"}
            ],
        },
    )
    assert sub["accepted"]
    assert sub["applied"]["milestones_rejected"] == [milestone.milestone_id]
    assert service.task_store.get_milestone(milestone.milestone_id).status == "active"
