"""Phase 4F.2: process-level daemon-managed hierarchical simulation.

The runtime daemon runs as a real subprocess; the engineering manager and
the coding worker are fake OpenCode servers on loopback (the same wire
contract the real adapters use — zero real inference anywhere). A
disposable git repository is the project repo.

The full autonomous loop is exercised end to end:

1. hierarchical project with the operator's explicit autonomous-integration
   opt-in;
2. a task submitted to the OpenCode worker: the daemon provisions a real
   worktree, the controlled worker makes a real git commit on the job
   branch (``work_fn``), and the job completes;
3. the daemon-owned manager dispatcher batches the qualifying event,
   invokes the manager (no credentials in the environment — the fake
   manager accepts unauthenticated requests, proving manager startup needs
   no inference credentials), and applies the decision: approving review +
   ``merged`` integration directive;
4. because the project opted into autonomous integration, the directive
   opens a durable request; the daemon's integration loop executes it:
   evidence checks, staging merge, landing by fast-forward only;
5. the task completes, ``main`` contains the worker's commit, the worker's
   branch and worktree are untouched, and nothing was pushed;
6. SIGTERM shuts the daemon down gracefully (exit 0) with the manager
   dispatcher and integration loop running.
"""

import json
import os
import re
import subprocess
import time

import pytest

from conftest import DaemonProcess
from fake_opencode import FakeOpenCode

TOKEN = "sim-token"

CONFIG_TEMPLATE = """
workers:
  - worker_id: w-opencode
    machine: local
    worker_type: opencode-session
    adapter: opencode
    available: true
    model: qwen4-35b-a3b
    metadata:
      opencode:
        url: {worker_url}
        username_env: SIM_WORKER_USERNAME
        password_env: SIM_WORKER_PASSWORD
      worktree:
        root: {worktree_root}
manager:
  url: {manager_url}
  worker_id: manager
  poll_interval_seconds: 0.2
  debounce_seconds: 0.0
  event_kinds:
    - task.review_requested
    - task.integration_pending
    - task.delegation_requested
"""


def _git(cwd, *args):
    result = subprocess.run(
        ["git", "-C", cwd, *args],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, f"git {' '.join(args)} failed: {result.stderr}"
    return result.stdout.strip()


@pytest.fixture()
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    _git(str(path), "init", "-b", "main")
    _git(str(path), "config", "user.email", "bridge@test")
    _git(str(path), "config", "user.name", "bridge test")
    (path / "README.md").write_text("# sim repo\n")
    _git(str(path), "add", "README.md")
    _git(str(path), "commit", "-m", "initial")
    return str(path)


def _prompt_text(body):
    return "".join(
        part.get("text", "")
        for part in body.get("parts") or []
        if part.get("type") == "text"
    )


def _manager_reply_fn():
    """Scripted manager: inspect the rendered packet; when a review item
    is present, approve it and direct autonomous integration; otherwise
    return an empty decision (converges after the review batch)."""

    def reply_fn(session, body):
        text = _prompt_text(body)
        task_ids = re.findall(r"### review `([^`]+)`", text)
        ready_ids = re.findall(r"## Ready task pool.*?`([^`]+)`", text, re.S)
        payload = {"batch_id": "x", "rationale": "no action"}
        if ready_ids:
            payload["task_dispatches"] = [
                {"task_id": ready_ids[0], "worker_id": "w-opencode"}
            ]
        if task_ids:
            payload = {
                "batch_id": "x",
                "rationale": "approve and integrate autonomously",
                "review_verdicts": [
                    {
                        "task_id": task_ids[0],
                        "verdict": "approve",
                        "findings": "simulated review",
                    }
                ],
                "integration_directives": [
                    {
                        "task_id": task_ids[0],
                        "status": "merged",
                        "decided_by": "manager",
                    }
                ],
            }
            if ready_ids:
                payload["task_dispatches"] = [
                    {"task_id": ready_ids[0], "worker_id": "w-opencode"}
                ]
        return "Decision:\n```json\n" + json.dumps(payload) + "\n```"

    return reply_fn


def _worker_work_fn():
    """Controlled worker: a real git commit inside the job's worktree
    (session directory), with zero inference."""

    def work_fn(session, body):
        directory = session["directory"]
        with open(os.path.join(directory, "feature.txt"), "w") as fh:
            fh.write("simulated worker result\n")
        _git(directory, "add", "feature.txt")
        _git(directory, "commit", "-m", "simulated worker result")

    return work_fn


def _wait_for(predicate, timeout=60.0, interval=0.2):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def test_daemon_managed_hierarchical_autonomous_loop(tmp_path, repo):
    worktree_root = tmp_path / "worktrees"
    worktree_root.mkdir()

    fake_worker = FakeOpenCode()
    fake_worker.complete_after = 0.05
    fake_worker.work_fn = _worker_work_fn()
    worker_url = fake_worker.start()

    fake_manager = FakeOpenCode()
    fake_manager.complete_after = 0.05
    fake_manager.reply_fn = _manager_reply_fn()
    manager_url = fake_manager.start()

    daemon = DaemonProcess(tmp_path)
    daemon.write_config(
        CONFIG_TEMPLATE.format(
            worker_url=worker_url,
            manager_url=manager_url,
            worktree_root=str(worktree_root),
        )
    )
    try:
        daemon.start()
        daemon.wait_ready(timeout=20.0)

        # 1. Hierarchical project with the explicit autonomous opt-in.
        status, payload = daemon.rpc(
            "project_create", {"name": "sim", "repo_path": repo}
        )
        assert status == 200 and payload["ok"]
        project_id = payload["result"]["project_id"]
        status, payload = daemon.rpc(
            "project_set_mode",
            {"project_id": project_id, "mode": "hierarchical"},
        )
        assert status == 200 and payload["ok"]
        status, payload = daemon.rpc(
            "project_update_metadata",
            {
                "project_id": project_id,
                "updates": {
                    "autonomous_integration": True,
                    # Phase 4F.4 (DD-2): autonomous integration is fail
                    # closed — a verification command is required before the
                    # executor may land anything. This one verifies the
                    # worker's actual deliverable in the staging worktree.
                    "verification_command": "sh -c 'test -f feature.txt'",
                },
            },
        )
        assert status == 200 and payload["ok"]
        assert payload["result"]["metadata"]["autonomous_integration"] is True

        # 2. Chief Engineer creates a task; the manager must delegate it.
        status, payload = daemon.rpc(
            "task_create",
            {
                "title": "add feature",
                "spec": "implement feature.txt in the worktree",
                "repo_path": repo,
                "project_id": project_id,
            },
        )
        assert status == 200 and payload["ok"]
        task_id = payload["result"]["task_id"]
        status, payload = daemon.rpc(
            "task_submit", {"task_id": task_id, "worker_id": "w-opencode"}
        )
        assert status == 400 and not payload["ok"]
        assert "Engineering Manager" in payload["error"]["message"]
        # 3-5. The loop converges: manager dispatches, worker commits, manager approves and
        # directs autonomous integration -> the executor lands it.
        def task_completed():
            _, resp = daemon.rpc("task_get", {"task_id": task_id})
            return (
                resp.get("ok")
                and resp["result"]["state"] == "COMPLETED"
            )

        assert _wait_for(task_completed), (
            "task did not reach COMPLETED; daemon log:\n"
            + (tmp_path / "jobs.db.daemon.log").read_text(errors="replace")[-3000:]
        )

        # The integration is recorded with full executor evidence.
        _, resp = daemon.rpc("integration_list", {"task_id": task_id})
        assert resp["ok"] and resp["result"]["count"] == 1
        row = resp["result"]["integrations"][0]
        assert row["status"] == "merged"
        assert row["target_branch"] == "main"
        assert row["worker_commit"]
        assert row["review_ref"]
        assert row["decided_by"] == "manager"
        assert row["authorization"]["mode"] == "manager_routine"
        # DD-2: the autonomous landing carries real verification evidence
        # bound to the exact staged merge result that was landed.
        assert row["verification"]["status"] == "passed"
        assert row["verification"]["merge_commit"] == row["merged_commit"]

        # Git state: the worker's commit is contained in main; the file it
        # committed is present in the operator's working tree; the worker
        # branch and worktree are untouched.
        _git(repo, "merge-base", "--is-ancestor", row["worker_commit"], "main")
        assert os.path.isfile(os.path.join(repo, "feature.txt"))
        branches = _git(repo, "branch", "--list")
        assert f"agent-bridge/" in branches

        # The manager was invoked (at least the review batch).
        assert fake_manager.prompt_count >= 1
        # The worker session ran in the provisioned worktree.
        assert fake_worker.prompt_count >= 1
        directories = {s["directory"] for s in fake_worker.sessions.values()}
        assert any(str(worktree_root) in d for d in directories)
    finally:
        if daemon.running:
            # 6. Graceful shutdown with the manager dispatcher and the
            # integration loop running: exit 0.
            assert daemon.terminate() == 0
        fake_worker.stop()
        fake_manager.stop()
