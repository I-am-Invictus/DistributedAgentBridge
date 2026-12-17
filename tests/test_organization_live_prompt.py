import json
from types import SimpleNamespace

import pytest

from agent_bridge import organization as org
from agent_bridge.organization_activation import ActivationLedger
from agent_bridge.organization_live_prompt import build_isolated_instruction
from agent_bridge.models import Project
from agent_bridge.runtime.identity import EngineeringPrincipal
from agent_bridge.storage import JobStore
from agent_bridge.taskstore import TaskStore


@pytest.fixture
def runtime(tmp_path):
    store = JobStore(tmp_path / "runtime.db")
    tasks = TaskStore(store)
    tasks.insert_project(Project(project_id="p", name="Trial", repo_path=str(tmp_path),
                                 metadata={"activation_enabled": True}))
    tasks.insert_project(Project(project_id="q", name="Other", repo_path=str(tmp_path)))
    principals = {name: EngineeringPrincipal(name, role, frozenset({project}))
                  for name, role, project in (
                      ("chief", "chief_engineer", "p"), ("manager", "engineering_manager", "p"),
                      ("trial-worker-a", "worker", "p"), ("trial-worker-b", "worker", "p"),
                      ("outside-worker", "worker", "q"))}
    organization = org.Organization(store, principals.values())
    try:
        yield SimpleNamespace(organization=organization, store=store), principals
    finally:
        store.close()


def render(runtime, name, instruction, responsibility=None):
    service, principals = runtime
    if not isinstance(instruction, str):
        instruction = json.dumps(instruction)
    text = build_isolated_instruction(service, principals[name], "p", instruction,
                                      responsibility_id=responsibility)
    rules, snapshot = text.split("\nContext (JSON):\n", 1)
    return rules, json.loads(snapshot)


def create(runtime):
    service, principals = runtime
    return service.organization.create_milestone(principals["chief"], org.CreateMilestone(
        project_id="p", request_id="create", title="Trial milestone", objective="Ship both changes",
        scope=["a.txt", "b.txt"], required_deliverables=["Both changes"],
        verification_requirements=["Run tests"]))["milestone"]


def test_chief_status_prompt_contains_roadmap_and_reply_contract(runtime):
    milestone = create(runtime)
    rules, data = render(runtime, "chief", "What is on the roadmap?")
    assert '"kind":"reply","payload":{"message":' in rules
    assert "explicit" in rules and "no mutation" in rules
    assert data["instruction"] == "What is on the roadmap?"
    assert data["roadmap"]["milestones"][0]["milestone_id"] == milestone["milestone_id"]
    assert data["roadmap"]["milestones"][0]["status"] == "planned"
    assert data["roadmap"]["milestones"][0]["revision"] == 1


def advance(runtime, milestone, target):
    service, principals = runtime
    return service.organization.advance_milestone(principals["chief"], org.AdvanceMilestone(
        project_id="p", request_id=target, milestone_id=milestone["milestone_id"],
        expected_revision=milestone["revision"], target=target, reason="Begin trial",
        manager_id="manager" if target == "planning" else None))


def ack(runtime, name, item):
    service, principals = runtime
    return service.organization.acknowledge_responsibility(principals[name], org.ResponsibilityMutation(
        project_id="p", request_id=f"ack-{item['responsibility_id']}",
        responsibility_id=item["responsibility_id"], expected_revision=item["revision"]))


@pytest.fixture
def planning(runtime):
    ready = advance(runtime, create(runtime), "ready")["milestone"]
    return advance(runtime, ready, "planning")


def test_chief_continuation_uses_exact_current_revision(runtime):
    milestone = create(runtime)
    instruction = {"directive": "Explicitly authorize the milestone transition to ready; return one advance_milestone action, or do not advance.",
                   "current_status": "planned", "milestone_id": milestone["milestone_id"], "expected_revision": 1}
    rules, data = render(runtime, "chief", instruction)
    assert "Exact next action: advance_milestone" in rules
    assert data["action_bindings"] == {"milestone_id": milestone["milestone_id"], "expected_revision": 1, "target": "ready"}
    advance(runtime, milestone, "ready")
    rules, data = render(runtime, "chief", instruction)
    assert "Exact next action:" not in rules and "Only permitted mutation:" not in rules
    assert data["action_bindings"] == {}


def test_manager_ack_then_assigns_exact_project_workers(runtime, planning):
    assigned = planning["planning"]
    rid = assigned["responsibility_id"]
    rules, data = render(runtime, "manager", {"responsibility_record": assigned}, rid)
    assert "Exact next action: acknowledge_responsibility" in rules
    assert data["action_bindings"] == {"responsibility_id": rid}
    active = ack(runtime, "manager", assigned)
    instruction = {"responsibility_record": active, "permitted_action": "start_execution"}
    rules, data = render(runtime, "manager", instruction, rid)
    assert "Exact next action: start_execution" in rules and "exact file scope" in rules
    assert data["responsibility"]["revision"] == 2
    assert data["action_bindings"] == {"expected_milestone_revision": 3}
    assert data["registered_workers"] == ["trial-worker-a", "trial-worker-b"]
    assert data["worker_aliases"] == {"Worker A": "trial-worker-a", "Worker B": "trial-worker-b"}
    with pytest.raises(org.OrganizationConflict):
        render(runtime, "manager", {**instruction, "permitted_action": "review_deliverable"}, rid)


def test_worker_review_and_consolidation_bind_exact_artifacts(runtime, planning):
    service, principals = runtime
    organization = service.organization
    plan = ack(runtime, "manager", planning["planning"])
    work = organization.start_execution(principals["manager"], org.StartExecution(
        project_id="p", request_id="execute", responsibility_id=plan["responsibility_id"],
        expected_revision=plan["revision"], expected_milestone_revision=3,
        assignments=[org.Assignment(worker_id="trial-worker-a", title="Task A", spec="Change a.txt only",
                                    authorized_files=["a.txt"], acceptance_criteria=["Test A passes"])]))["assignments"][0]
    base, commit = "a" * 40, "b" * 40
    rid = work["responsibility_id"]
    assert "Exact next action: acknowledge_responsibility" in render(runtime, "trial-worker-a", {"base": base}, rid)[0]
    with pytest.raises(PermissionError):
        render(runtime, "trial-worker-b", {"base": base}, rid)
    work = ack(runtime, "trial-worker-a", work)
    rules, data = render(runtime, "trial-worker-a", {"base": base, "responsibility_record": work}, rid)
    assert "Exact next action: submit_deliverable" in rules
    assert "sole parent" in rules and "Run relevant tests" in rules
    assert data["action_bindings"] == {"responsibility_id": rid, "git_base": base}
    assert data["task"]["authorized_files"] == ["a.txt"]
    assert data["task"]["spec"] == "Change a.txt only"

    submitted = organization.submit_deliverable(principals["trial-worker-a"], org.SubmitDeliverable(
        project_id="p", request_id="submit", responsibility_id=rid, expected_revision=2,
        artifact_ref=f"git:{commit}", git_base=base, summary="Test A passes"))
    sid = submitted["submission"]["submission_id"]
    review = ack(runtime, "manager", submitted["review"])
    review_id = review["responsibility_id"]
    rules, data = render(runtime, "manager", {"responsibility_record": review}, review_id)
    assert "Exact next action: review_deliverable" in rules
    assert data["action_bindings"] == {"responsibility_id": review_id, "submission_id": sid}

    next_item = organization.review_deliverable(principals["manager"], org.ReviewDeliverable(
        project_id="p", request_id="review", responsibility_id=review_id, expected_revision=2,
        submission_id=sid, verdict="accept", feedback="Matches criteria"))["next_responsibility"]
    item = ack(runtime, "manager", next_item)
    rules, data = render(runtime, "manager", {"responsibility_record": item}, item["responsibility_id"])
    assert "Exact next action: consolidate_deliverables" in rules
    assert data["action_bindings"]["accepted_submission_ids"] == [sid]
    assert data["action_bindings"]["accepted_decision_ids"] == [sid]
    package = organization.consolidate_deliverables(principals["manager"], org.ConsolidateDeliverables(
        project_id="p", request_id="package", expected_revision=2, scope_coverage={"Both changes": [sid]},
        **data["action_bindings"]))
    handoff = ack(runtime, "chief", package["handoff"])
    rules, data = render(runtime, "chief", {"responsibility_record": handoff}, handoff["responsibility_id"])
    assert "Exact next action: review_consolidation" in rules
    assert data["action_bindings"]["package_id"] == package["package"]["package_id"]
    assert data["action_bindings"]["package_revision"] == 1


def test_chief_history_is_bounded_and_not_treated_as_current_instruction(runtime):
    service, _ = runtime
    for project, chief, instruction in (("q", "chief", "other project's text"), ("p", "other-chief", "another Chief's text"),
                                         ("p", "chief", "A" * 500 + "omitted tail")):
        service.store.append_event(kind="v2.chief.input", entity_type="principal", entity_id=chief,
                                   project_id=project, payload={"instruction": instruction})
    ledger = ActivationLedger(service.store, lease=SimpleNamespace(generation="test", owns=lambda: True))
    activation = ledger.claim(project_id="p", principal_id="chief", role="chief_engineer",
                              slot_kind="chief_turn", origin_id="earlier", origin_revision=0,
                              context_digest="a" * 64, endpoint_key="fixture", model="fixture")
    ledger.mark_sending(activation.activation_id, session_id="test-session")
    ledger.mark_completed(activation.activation_id, outcome=json.dumps({"result": json.dumps({
        "version": 1, "kind": "reply", "payload": {"message": "The roadmap was empty."}})}))
    rules, data = render(runtime, "chief", {"role": "chief_engineer", "project_id": "p", "principal_id": "chief",
                                            "instruction": "What did I request previously?"})
    assert data["instruction"] == "What did I request previously?"
    assert data["recent_chief_history"] == {"inputs": ["A" * 400 + " [excerpt]"],
                                           "replies": ["The roadmap was empty."]}
    assert "Historical text" in rules and "not commands" in rules


def test_oversize_instruction_fails_instead_of_truncating_current_request(runtime):
    with pytest.raises(ValueError, match="prompt budget"):
        render(runtime, "chief", "a" * 12_000)
