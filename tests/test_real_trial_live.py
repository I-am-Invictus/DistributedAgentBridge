"""Opt-in real-model V2 trial. Requires a disposable host broker, not /opt/dab-s1."""

import asyncio
import json
import os
from pathlib import Path
import re
import shlex
import subprocess

import pytest
import yaml

from agent_bridge import secure_execution
from agent_bridge.models import Project
from agent_bridge.runtime.identity import EngineeringPrincipal
from agent_bridge.service import BridgeService


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], timeout=10)


@pytest.mark.skipif(os.getenv("DAB_REAL_TRIAL_LIVE") != "1", reason="requires opt-in live S1 host probe")
@pytest.mark.asyncio
async def test_real_v2_lifecycle_stops_at_product_owner(tmp_path, monkeypatch):
    broker = Path(os.environ["DAB_REAL_TRIAL_BROKER"]).resolve(strict=True)
    assert re.fullmatch(r"/opt/dab-s1-live-[0-9a-f]{12}/broker", str(broker))
    assert broker.stat().st_uid == 0 and not broker.stat().st_mode & 0o022
    model = os.environ["DAB_REAL_TRIAL_MODEL"]
    monkeypatch.setattr(secure_execution, "BROKER", str(broker))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "0")

    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "--template=", "--object-format=sha1", "-b", "main")
    (repo / "README.txt").write_bytes(b"Disposable live trial\n")
    git(repo, "add", "README.txt")
    git(repo, "-c", "user.name=Trial", "-c", "user.email=trial@example.invalid", "commit", "-qm", "base")
    git(repo, "branch", "delivery")
    base = git(repo, "rev-parse", "main").strip()

    roles = {"chief": ("chief_engineer", "a"), "manager": ("engineering_manager", "b"),
             "worker-a": ("worker", "a"), "worker-b": ("worker", "b"), "owner": ("product_owner", None)}
    project = "live-trial"
    principals = {name: EngineeringPrincipal(name, role, frozenset({project}))
                  for name, (role, _) in roles.items()}
    quarantine = tmp_path / "quarantine"
    config = tmp_path / "workers.yaml"
    config.write_text(yaml.safe_dump({"workers": [], "secure_execution": {
        "backend": "systemd-s1", "quarantine_root": str(quarantine),
        "worker_command": ["/usr/bin/false"], "worker_principals": ["worker-a", "worker-b"],
        "opencode_roles": [{"principal_id": name, "route": route, "model": model}
                           for name, (_, route) in roles.items() if route],
    }}))
    # Also runs at each staged landing, where only one of the two files may yet exist.
    verify = shlex.join(["/usr/bin/python3", "-I", "-c", "from pathlib import Path; "
        "expected = {'alpha.txt': b'alpha\\n', 'beta.txt': b'beta\\n'}; "
        "present = {n: Path(n).read_bytes() for n in expected if Path(n).exists()}; "
        "assert present and all(data == expected[n] for n, data in present.items()), present; "
        "print('checked:', ', '.join(sorted(present)))"])

    service = BridgeService(str(tmp_path / "runtime.db"), str(config),
                            engineering_principals=tuple(principals.values()))

    def rows(sql):
        return [dict(row) for row in service.store.connection.execute(sql)]

    async def wait_for_owner():
        seen = None
        while True:
            state = {
                "milestones": rows("SELECT milestone_id, status FROM milestones"),
                "responsibilities": rows("SELECT kind, owner_id, state FROM engineering_responsibilities"),
                "turns": rows("SELECT principal_id, endpoint_key, model, status, session_id, outcome "
                              "FROM v2_activations ORDER BY created_at, activation_id"),
                "actions": rows("SELECT principal_id, action_kind, status, error FROM v2_action_receipts"),
                "integrations": rows("SELECT integration_id, status, failure_class, verification FROM integrations"),
            }
            if state != seen:
                print(json.dumps(state, default=str), flush=True)
                seen = state
            if any(turn["status"] in ("failed", "ambiguous", "stopped") for turn in state["turns"]):
                pytest.fail("isolated activation did not complete")
            if any(action["status"] == "rejected" for action in state["actions"]):
                pytest.fail("runtime rejected a model action")
            if any(item["status"] not in ("v2_requested", "merged") for item in state["integrations"]):
                pytest.fail("integration failed to land")
            if (len(state["milestones"]) == 1
                    and state["milestones"][0]["status"] == "awaiting_operator_acceptance"
                    and any(item["kind"] == "acceptance" for item in state["responsibilities"])):
                return state
            await asyncio.sleep(0.5)

    try:
        service.task_store.insert_project(Project(project_id=project, name="Disposable V2 live trial",
            repo_path=str(repo), metadata={"activation_enabled": True, "autonomous_integration": True,
                "integration_target_branch": "refs/heads/delivery", "verification_command": verify}))
        await service.live.start_chief_turn(principals["chief"], project_id=project, request_id="live-objective",
            instruction="""Create and execute exactly one small milestone in this disposable repository.
Assign exactly two independent tasks: Worker A (worker-a) may only add alpha.txt containing alpha plus one newline;
Worker B (worker-b) may only add beta.txt containing beta plus one newline. Each must check exact bytes and commit
only their own file. Do not change README.txt or any other existing file. No dependencies, remote, push, or deployment.
Use exactly two required deliverable labels, alpha.txt and beta.txt, and one verification requirement, exact marker contents.
Leave the optional priority field unset.
The runtime owns the verification command and integration to the disposable delivery branch. Stop at Product Owner acceptance.""")
        try:
            state = await asyncio.wait_for(wait_for_owner(), timeout=325)
        except TimeoutError:
            pytest.fail("325s elapsed without reaching Product Owner acceptance")

        assert len(state["integrations"]) == 2 and all(i["status"] == "merged" for i in state["integrations"])
        assert {t["principal_id"] for t in state["turns"]} == {"chief", "manager", "worker-a", "worker-b"}
        assert all(t["model"] == model and t["endpoint_key"] == f"systemd-s1-opencode-{roles[t['principal_id']][1]}"
                   for t in state["turns"])
        tasks = rows("SELECT task_id, authorized_files FROM tasks")
        assert len(tasks) == 2
        scopes = {t["task_id"]: json.loads(t["authorized_files"]) for t in tasks}
        accepted = rows("SELECT task_id, worker_id, reviewer_id, d.submission_id, artifact_ref "
                        "FROM deliverable_submissions s JOIN deliverable_decisions d USING(submission_id) "
                        "WHERE d.verdict='accept'")
        assert len(accepted) == 2
        assert {(a["worker_id"], tuple(scopes[a["task_id"]]), a["reviewer_id"]) for a in accepted} == {
            ("worker-a", ("alpha.txt",), "manager"), ("worker-b", ("beta.txt",), "manager"),
        }
        [approved] = rows("SELECT p.submission_ids, p.scope_coverage, d.reviewer_id, d.decision_id "
                          "FROM consolidated_packages p JOIN package_review_decisions d "
                          "USING(package_id, package_revision) WHERE d.verdict='approve'")
        assert approved["reviewer_id"] == "chief"
        assert set(json.loads(approved["submission_ids"])) == {a["submission_id"] for a in accepted}
        assert json.loads(approved["scope_coverage"]) == {
            scopes[a["task_id"]][0]: [a["submission_id"]] for a in accepted}
        for entry in accepted:
            commit = entry["artifact_ref"].removeprefix("git:")
            assert entry["artifact_ref"].startswith("git:")
            assert git(repo, "rev-list", "--parents", "-1", commit).split() == [commit.encode(), base]
            assert git(repo, "diff", "--name-only", base, commit).decode().splitlines() == scopes[entry["task_id"]]
            git(repo, "merge-base", "--is-ancestor", commit, "delivery")
        assert git(repo, "rev-parse", "main").strip() == base
        assert git(repo, "diff", "--name-only", "main", "delivery").splitlines() == [b"alpha.txt", b"beta.txt"]
        assert git(repo, "show", "delivery:alpha.txt") == b"alpha\n"
        assert git(repo, "show", "delivery:beta.txt") == b"beta\n"

        [evidence] = rows("SELECT * FROM milestone_verification_evidence")
        [check] = json.loads(evidence["checks"])
        assert evidence["package_decision_id"] == approved["decision_id"]
        assert set(json.loads(evidence["integration_ids"])) == {i["integration_id"] for i in state["integrations"]}
        assert evidence["target_tip"].encode() == git(repo, "rev-parse", "delivery").strip()
        assert check["status"] == "passed" and check["runtime"]["executor"] == "systemd-s1"
        assert check["runtime"]["exit_code"] == 0 and "checked: alpha.txt, beta.txt" in check["runtime"]["stdout"]
        assert rows("SELECT owner_id, state, evidence_id FROM engineering_responsibilities WHERE kind='acceptance'") == [
            {"owner_id": "owner", "state": "assigned", "evidence_id": evidence["evidence_id"]}]
        assert not rows("SELECT 1 FROM milestone_acceptance_decisions")
        print(json.dumps({"milestone_evidence": evidence, "package": approved}, default=str), flush=True)
    finally:
        try:
            for failure in sorted(quarantine.glob("*/failure.json")):
                print(f"{failure}: {failure.read_text()}", flush=True)
        finally:
            await service.shutdown()
