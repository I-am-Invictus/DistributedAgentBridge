"""Focused R4 typed action, receipt, and isolated worktree checks."""

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_bridge.organization_agent_actions import (
    ActionError,
    ENGINEERING_PLAN_ACTION_CHARS,
    EngineeringActionProcessor,
    ROLE_ACTIONS,
    SubmitPayload,
    parse_action,
)
from agent_bridge.models import Project
from agent_bridge.runtime.identity import EngineeringPrincipal
from agent_bridge.service import BridgeService
from agent_bridge.taskstore import TaskStore
from agent_bridge.worktrees import WorktreeManager


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def commit(repo, name, content):
    (repo / name).write_text(content)
    subprocess.run(["git", "-C", str(repo), "add", "--", name], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", name], check=True)
    return git(repo, "rev-parse", "HEAD")


def test_action_parser_is_strict_and_bounded():
    action = parse_action(json.dumps({
        "version": 1,
        "kind": "create_milestone",
        "payload": {"title": "A", "objective": "B", "scope": ["C"]},
    }))
    assert action.kind == "create_milestone"
    with pytest.raises(ActionError):
        parse_action('{"version":1,"kind":"create_milestone","payload":{"title":"A","objective":"B","scope":[]}}')
    with pytest.raises(ActionError):
        parse_action('{"version":1,"kind":"unknown","payload":{}}')
    with pytest.raises(ActionError):
        parse_action('{"version":1,"kind":"create_milestone","payload":{"title":"A","objective":"B","scope":["C"]},"role":"product_owner"}')
    with pytest.raises(ActionError):
        parse_action("{" + "x" * 6000)
    with pytest.raises(ActionError):
        parse_action('{"version":1,"kind":"create_milestone","payload":{"title":"A","objective":"B","scope":["C"]}}...')


def test_manager_plan_allows_two_workers_and_repeated_shared_contract():
    contract = (
        "SHARED INTERFACE CONTRACT v1: backend exposes GET /api/images returning "
        "ImageMeta objects; UI consumes the exact keys; paths are root-contained, "
        "read-only, and cache writes stay outside the library. "
    )
    action = parse_action(json.dumps({
        "version": 1,
        "kind": "start_execution",
        "payload": {
            "expected_milestone_revision": 3,
            "assignments": [
                {"worker_id": "worker-a", "title": "Backend", "spec": contract + "Implement discovery and API.",
                 "acceptance_criteria": ["API tests pass"], "authorized_files": ["src/gallery/server.py"]},
                {"worker_id": "worker-b", "title": "Frontend", "spec": contract + "Implement the responsive UI.",
                 "acceptance_criteria": ["UI tests pass"], "authorized_files": ["src/gallery/static/app.js"]},
            ],
        },
    }))
    assert action.kind == "start_execution"


def test_action_size_diagnostics_report_actual_and_applicable_limit():
    oversized = json.dumps({
        "version": 1, "kind": "start_execution",
        "payload": {"expected_milestone_revision": 3, "assignments": [{
            "worker_id": "worker-a", "title": "Backend", "spec": "x" * ENGINEERING_PLAN_ACTION_CHARS,
            "acceptance_criteria": ["passes"], "authorized_files": ["server.py"],
        }]},
    })
    with pytest.raises(ActionError, match=rf"actual size {len(oversized)} characters; applicable limit {ENGINEERING_PLAN_ACTION_CHARS}"):
        parse_action(oversized)

    routine = json.dumps({
        "version": 1, "kind": "create_milestone",
        "payload": {"title": "A", "objective": "x" * 7000, "scope": ["tests"]},
    })
    with pytest.raises(ActionError, match=r"create_milestone action output exceeds.*actual size .*applicable limit 6000"):
        parse_action(routine)


def test_truncated_manager_plan_is_invalid_json_with_observed_size():
    text = '{"version":1,"kind":"start_execution","payload":{"assignments":[{"title":"Frontend: d'
    with pytest.raises(ActionError, match="not JSON"):
        parse_action(text)


def test_role_matrix_has_no_product_owner_action():
    assert "create_milestone" in ROLE_ACTIONS["chief_engineer"]
    assert "submit_deliverable" in ROLE_ACTIONS["worker"]
    assert not ROLE_ACTIONS["product_owner"]


@pytest.mark.parametrize(("text", "diagnostic"), [
    ('{"version":1,"kind":"create_milestone","payload":{}', "line 1, column"),
    (json.dumps({"version": 1, "kind": "consolidate_deliverables", "payload": {
        "responsibility_id": "r", "accepted_submission_ids": ["s"], "accepted_decision_ids": ["s"],
        "scope_coverage": {"a": ["s"]}, "proposed_verification": {"steps": ["check"]},
    }}), "proposed_verification: Input should be a valid list"),
])
def test_action_rejection_names_the_exact_validation_problem(text, diagnostic):
    with pytest.raises(ActionError, match=diagnostic):
        parse_action(text)


@pytest.mark.asyncio
async def test_completed_activation_applies_and_replays_one_action(tmp_path):
    config = tmp_path / "workers.yaml"
    config.write_text("workers: []\n")
    db = tmp_path / "runtime.db"
    principal = EngineeringPrincipal("chief", "chief_engineer", frozenset({"p"}))
    service = BridgeService(str(db), str(config), engineering_principals=(principal,))
    try:
        TaskStore(service.store).insert_project(Project(project_id="p", name="P", repo_path=str(tmp_path),
                                                        metadata={"activation_enabled": True}))
        activation = service.live.ledger.claim(
            project_id="p", slot_kind="chief_turn", origin_id="turn", origin_revision=0,
            principal_id="chief", role="chief_engineer", context_digest="a" * 64,
            endpoint_key="local", model="local/model")
        service.live.ledger.mark_sending(activation.activation_id, session_id="session")
        service.live.ledger.mark_completed(activation.activation_id, outcome=json.dumps({"state": "succeeded"}))
        text = json.dumps({"version": 1, "kind": "create_milestone", "payload": {
            "title": "Fixture", "objective": "Exercise actions", "scope": ["tests"]}})
        processor = EngineeringActionProcessor(service)
        first = processor.apply(activation.activation_id, text)
        second = processor.apply(activation.activation_id, text)
        assert first == second
        assert service.store.connection.execute("SELECT count(*) FROM milestones").fetchone()[0] == 1
        assert service.store.connection.execute("SELECT status FROM v2_action_receipts").fetchone()[0] == "applied"
    finally:
        service.store.close()


def test_completed_activation_cannot_apply_after_lease_loss(tmp_path):
    config = tmp_path / "workers.yaml"
    config.write_text("workers: []\n")
    principal = EngineeringPrincipal("chief", "chief_engineer", frozenset({"p"}))
    service = BridgeService(str(tmp_path / "runtime.db"), str(config), engineering_principals=(principal,))
    try:
        TaskStore(service.store).insert_project(Project(
            project_id="p", name="P", repo_path=str(tmp_path), metadata={"activation_enabled": True}
        ))
        activation = service.live.ledger.claim(
            project_id="p", slot_kind="chief_turn", origin_id="turn", origin_revision=0,
            principal_id="chief", role="chief_engineer", context_digest="a" * 64,
            endpoint_key="local", model="local/model")
        service.live.ledger.mark_sending(activation.activation_id, session_id="session")
        service.live.ledger.mark_completed(
            activation.activation_id, outcome=json.dumps({"state": "succeeded"}))
        service.live.lease = SimpleNamespace(generation=activation.lease_generation, owns=lambda: False)
        processor = EngineeringActionProcessor(service)
        with pytest.raises(ActionError, match="lease"):
            processor.apply(activation.activation_id, json.dumps({
                "version": 1, "kind": "create_milestone",
                "payload": {"title": "Blocked", "objective": "No stale mutation", "scope": ["tests"]},
            }))
        assert service.store.connection.execute("SELECT count(*) FROM milestones").fetchone()[0] == 0
    finally:
        service.store.close()


def test_assignment_worktree_uses_exact_base_and_preserves_dirty_checkout(tmp_path):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.invalid")
    base = commit(repo, "README", "base\n")
    (repo / "operator.txt").write_text("uncommitted\n")
    manager = WorktreeManager(worktree_root=str(tmp_path / "workers"))
    info = manager.create_for_assignment(str(repo), "assignment-a", base)
    assert info.base == base
    assert git(info.path, "rev-parse", "HEAD") == base
    assert (repo / "operator.txt").read_text() == "uncommitted\n"


def test_candidate_requires_recorded_base_and_regular_entries(tmp_path):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.invalid")
    base = commit(repo, "README", "base\n")
    config = tmp_path / "workers.yaml"
    config.write_text("workers: []\n")
    service = BridgeService(str(tmp_path / "runtime.db"), str(config))
    try:
        # At this seam activation ownership and authorization have already been checked.
        store = SimpleNamespace(connection=SimpleNamespace(execute=lambda sql, _: SimpleNamespace(
            fetchone=lambda: (json.dumps(["result"]),) if "authorized_files" in sql else ("task",))),
            get_worktree=service.store.get_worktree)
        processor = EngineeringActionProcessor(SimpleNamespace(store=store, organization=SimpleNamespace(
            _project=lambda _: SimpleNamespace(repo_path=str(repo)))))
        activation = SimpleNamespace(responsibility_id="assignment-a", project_id="p")
        manager = WorktreeManager(worktree_root=str(tmp_path / "workers"), store=service.store)
        info = manager.create_for_assignment(str(repo), activation.responsibility_id, base)
        working = Path(info.path)
        valid = commit(working, "result", "valid\n")
        wrong = commit(working, "result", "declares first candidate as base\n")

        def check(candidate, parent):
            processor._check_git(activation, SubmitPayload(responsibility_id=activation.responsibility_id,
                                                           artifact_ref=f"git:{candidate}", git_base=parent,
                                                           summary="fixture candidate"))

        check(valid, base)
        with pytest.raises(ActionError, match="recorded assignment repository and base"):
            check(wrong, valid)
        git(working, "switch", "--detach", base)
        (working / "result").symlink_to("README")
        git(working, "add", "--", "result")
        git(working, "commit", "-qm", "symlink")
        with pytest.raises(ActionError, match="unsupported Git entry modes"):
            check(git(working, "rev-parse", "HEAD"), base)
    finally:
        service.store.close()
