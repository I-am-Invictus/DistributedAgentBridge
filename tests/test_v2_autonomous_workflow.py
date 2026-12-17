"""Full V2 workflow driven by one Chief instruction and fake inference."""

import asyncio
import json
import subprocess

import pytest

from agent_bridge.adapters.v2_opencode import ExecutionBinding, ExecutionObservation, ExecutionState, SessionHandle
from agent_bridge.models import Project
from agent_bridge.organization import AcceptanceMutation, ResponsibilityMutation
from agent_bridge.organization_projection import ProjectionQuery
from agent_bridge.runtime.identity import EngineeringPrincipal
from agent_bridge.organization_live import LiveRoleBinding
from agent_bridge.service import BridgeService
from agent_bridge.taskstore import TaskStore


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


class WorkflowAdapter:
    """A deterministic model double; all mutations still go through actions."""

    def __init__(self, service, principal_id):
        self.service = service
        self.principal_id = principal_id
        self.sessions = {}
        self.counter = 0

    def bind(self, **kwargs):
        return ExecutionBinding(model="fixture/model", **kwargs)

    async def create_session(self, binding):
        self.counter += 1
        handle = SessionHandle(f"{self.principal_id}-session-{self.counter}", binding)
        self.sessions[handle.session_id] = (handle, None)
        return handle

    async def deliver(self, handle, instruction):
        self.sessions[handle.session_id] = (handle, instruction)
        return ExecutionObservation(ExecutionState.INSTRUCTION_ACCEPTED, handle.session_id)

    def _rows(self, sql, args=()):
        return self.service.store.connection.execute(sql, args).fetchall()

    def _action(self, instruction, binding):
        data = json.loads(instruction)
        resp = data.get("responsibility_record", {})
        if resp.get("state") == "assigned":
            return {"version": 1, "kind": "acknowledge_responsibility", "payload": {
                "responsibility_id": resp["responsibility_id"]}}
        if self.principal_id == "chief":
            if "source_action_id" not in data:
                return {"version": 1, "kind": "create_milestone", "payload": {
                    "title": "Autonomous fixture", "objective": "exercise the complete workflow",
                    "scope": ["fixture"], "required_deliverables": ["two worker changes"],
                    "verification_requirements": ["fixture verification"],
                }}
            if data.get("current_status") == "planned":
                return {"version": 1, "kind": "advance_milestone", "payload": {
                    "milestone_id": data["milestone_id"], "expected_revision": data["expected_revision"],
                    "target": "ready", "reason": "Chief approved the bounded scope",
                }}
            if data.get("current_status") == "ready":
                return {"version": 1, "kind": "advance_milestone", "payload": {
                    "milestone_id": data["milestone_id"], "expected_revision": data["expected_revision"],
                    "target": "planning", "manager_id": "manager", "reason": "Chief authorized execution",
                }}
            if data.get("permitted_action") == "review_consolidation":
                package_revision = resp["package_revision"]
                package_id = resp["package_id"]
                reviews = self._rows("SELECT count(*) FROM package_review_decisions") [0][0]
                return {"version": 1, "kind": "review_consolidation", "payload": {
                    "responsibility_id": resp["responsibility_id"], "package_id": package_id,
                    "package_revision": package_revision,
                    "verdict": "correct" if reviews == 0 else "approve",
                    "feedback": "Bind exact scope" if reviews == 0 else "Approved exact package",
                }}
        if self.principal_id == "manager":
            kind = data.get("permitted_action")
            if kind == "start_execution":
                milestone = self.service.organization._milestone("p", resp["milestone_id"])
                return {"version": 1, "kind": kind, "payload": {
                    "expected_milestone_revision": milestone.revision,
                    "assignments": [
                        {"worker_id": "alice", "title": "Alice change", "spec": "add alice.txt",
                         "acceptance_criteria": ["alice file exists"], "authorized_files": ["alice.txt"]},
                        {"worker_id": "bob", "title": "Bob change", "spec": "add bob.txt",
                         "acceptance_criteria": ["bob file exists"], "authorized_files": ["bob.txt"]},
                    ],
                }}
            if kind == "review_deliverable":
                submission = resp["submission_id"]
                count = self._rows("SELECT count(*) FROM deliverable_decisions")[0][0]
                return {"version": 1, "kind": kind, "payload": {
                    "responsibility_id": resp["responsibility_id"], "submission_id": submission,
                    "verdict": "correct" if count == 0 else "accept",
                    "feedback": "Add the correction" if count == 0 else "Accepted exact submission",
                }}
            if kind == "consolidate_deliverables":
                rows = self._rows("SELECT submission_id FROM deliverable_submissions s "
                                  "WHERE NOT EXISTS (SELECT 1 FROM deliverable_submissions newer "
                                  "WHERE newer.task_id=s.task_id AND newer.revision>s.revision) "
                                  "ORDER BY task_id")
                ids = [row[0] for row in rows]
                return {"version": 1, "kind": kind, "payload": {
                    "responsibility_id": resp["responsibility_id"], "accepted_submission_ids": ids,
                    "accepted_decision_ids": ids, "scope_coverage": {"two worker changes": ids},
                }}
        if self.principal_id in {"alice", "bob"}:
            if data.get("permitted_action", "submit_deliverable") == "submit_deliverable":
                repo = binding.working_directory
                filename = f"{self.principal_id}.txt"
                path = f"{repo}/{filename}"
                with open(path, "a", encoding="utf-8") as handle:
                    handle.write("corrected\n" if self._rows(
                        "SELECT count(*) FROM deliverable_submissions WHERE task_id = ?", (resp["task_id"],)
                    )[0][0] else "initial\n")
                subprocess.run(["git", "-C", repo, "add", filename], check=True)
                subprocess.run(["git", "-C", repo, "-c", "user.name=Fixture", "-c",
                                "user.email=fixture@example.invalid", "commit", "-qm", filename], check=True)
                commit = git(repo, "rev-parse", "HEAD")
                base = git(repo, "rev-parse", "HEAD^")
                return {"version": 1, "kind": "submit_deliverable", "payload": {
                    "responsibility_id": resp["responsibility_id"], "artifact_ref": f"git:{commit}",
                    "git_base": base, "summary": "corrected" if resp["submission_id"] else "initial",
                }}
        raise AssertionError(f"no fixture action for {self.principal_id}: {data}")

    async def observe_until_terminal(self, handle):
        _, instruction = self.sessions[handle.session_id]
        result = self._action(instruction, handle.binding)
        return ExecutionObservation(ExecutionState.SUCCEEDED, handle.session_id, result=json.dumps(result))

    def observe_existing(self, binding, session_id):
        return SessionHandle(session_id, binding)

    async def retrieve_result(self, handle):
        return ExecutionObservation(ExecutionState.EXECUTION_IN_PROGRESS, handle.session_id)

    async def cancel(self, handle):
        return ExecutionObservation(ExecutionState.CANCELLED, handle.session_id)

    async def shutdown(self):
        pass


@pytest.mark.asyncio
async def test_one_chief_instruction_reaches_product_owner_acceptance(tmp_path):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.invalid")
    (repo / "README").write_text("fixture\n")
    git(repo, "add", "README")
    git(repo, "commit", "-qm", "base")
    git(repo, "branch", "delivery")
    config = tmp_path / "workers.yaml"
    config.write_text("workers: []\n")
    principals = tuple(EngineeringPrincipal(pid, role, frozenset({"p"})) for pid, role in (
        ("chief", "chief_engineer"), ("manager", "engineering_manager"),
        ("alice", "worker"), ("bob", "worker"), ("owner", "product_owner"),
    ))
    service = BridgeService(str(tmp_path / "runtime.db"), str(config), engineering_principals=principals)
    TaskStore(service.store).insert_project(Project(
        project_id="p", name="Autonomous", repo_path=str(repo), metadata={
            "activation_enabled": True, "autonomous_integration": True,
            "integration_target_branch": "refs/heads/delivery",
            "verification_command": "git diff --check HEAD^ HEAD",
        },
    ))
    adapters = {}
    for pid, role in (("chief", "chief_engineer"), ("manager", "engineering_manager"),
                      ("alice", "worker"), ("bob", "worker")):
        adapter = WorkflowAdapter(service, pid)
        adapters[pid] = adapter
        service.register_live_binding(LiveRoleBinding(pid, role, pid, str(repo), frozenset()), adapter)
    try:
        await service.live.start_chief_turn(principals[0], project_id="p", request_id="initial", instruction="begin fixture")
        for _ in range(100):
            await asyncio.sleep(0.05)
            status = service.task_store.get_milestone(
                service.store.connection.execute("SELECT milestone_id FROM milestones").fetchone()[0]
            )
            if status.status == "awaiting_operator_acceptance":
                break
        assert status.status == "awaiting_operator_acceptance"
        assert service.store.connection.execute("SELECT count(*) FROM deliverable_submissions").fetchone()[0] == 3
        assert service.store.connection.execute("SELECT count(*) FROM integrations WHERE status='merged'").fetchone()[0] == 2
        assert git(repo, "rev-parse", "refs/heads/delivery") != git(repo, "rev-parse", "refs/heads/main")
        for _ in range(5):
            await service.handoffs.reconcile()
        communications = service.store.connection.execute("SELECT count(*) FROM communications").fetchone()[0]
        await service.handoffs.reconcile()
        assert service.store.connection.execute("SELECT count(*) FROM integrations WHERE status='merged'").fetchone()[0] == 2
        assert service.store.connection.execute("SELECT count(*) FROM communications").fetchone()[0] == communications
        assert sum(adapter.counter for adapter in adapters.values()) == 25
        assert {pid: adapter.counter for pid, adapter in adapters.items()} == {
            "chief": 7, "manager": 12, "alice": 4, "bob": 2,
        }
        projected = service.organization.project_projection(
            principals[4], ProjectionQuery(project_id="p", section="responsibilities")
        )
        assert any(item["activation"] and item["activation"]["status"] == "completed"
                   for item in projected.items)
        acceptance = service.store.connection.execute(
            "SELECT * FROM engineering_responsibilities WHERE kind='acceptance'"
        ).fetchone()
        assert acceptance["owner_id"] == "owner"
        assert service.task_store.get_milestone(status.milestone_id).status == "awaiting_operator_acceptance"
        acknowledged = service.organization.acknowledge_responsibility(
            principals[4], ResponsibilityMutation(
                project_id="p", request_id="fixture-accept-ack",
                responsibility_id=acceptance["responsibility_id"], expected_revision=acceptance["revision"],
            ),
        )
        evidence = service.organization._evidence("p", acceptance["evidence_id"], acceptance["evidence_revision"])
        accepted = service.organization.accept_milestone(
            principals[4], AcceptanceMutation(
                project_id="p", request_id="fixture-accept",
                responsibility_id=acknowledged["responsibility_id"], expected_revision=acknowledged["revision"],
                evidence_id=evidence.evidence_id, evidence_revision=evidence.evidence_revision,
                verdict="accept", feedback="fixture manual acceptance",
            ),
        )
        assert accepted["milestone"]["status"] == "accepted"
        assert service.store.connection.execute(
            "SELECT count(*) FROM milestones WHERE status='planning'"
        ).fetchone()[0] == 0
    finally:
        await service.shutdown()
