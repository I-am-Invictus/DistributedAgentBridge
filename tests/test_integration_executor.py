"""Phase 4F.2: safe Git integration executor (hermetic, disposable repos).

Every test builds a real throwaway git repository under ``tmp_path`` and
drives the executor through the full evidence pipeline: completed worker
job, worktree record, branch commit, approving review bound to the attempt,
and the integration authorization policy. The executor must merge in a
detached staging worktree, verify, land by fast-forward only, never push,
never touch the worker's worktree or branch, and record every failure on
the integration row while escalating the task.
"""

from __future__ import annotations

import os
import subprocess
import threading

import pytest

from agent_bridge.integration import (
    FAILURE_AUTHORIZATION,
    FAILURE_CONFLICT,
    FAILURE_PRECHECK,
    FAILURE_VERIFICATION,
    IntegrationExecutor,
)
from agent_bridge.jobs import JobManager
from agent_bridge.manager.escalation import EscalationTracker
from agent_bridge.manager.integration_auth import IntegrationAuthPolicy
from agent_bridge.manager.metrics import MetricsStore
from agent_bridge.manager.store import ManagerStore
from agent_bridge.taskstore import InvalidTaskTransitionError, TaskStore
from agent_bridge.tasks import TaskManager
from agent_bridge.worktrees import WorktreeManager


# --------------------------------------------------------------------- git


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
    """A disposable git repository on branch ``main`` with one commit."""
    path = tmp_path / "repo"
    path.mkdir()
    _git(str(path), "init", "-b", "main")
    _git(str(path), "config", "user.email", "bridge@test")
    _git(str(path), "config", "user.name", "bridge test")
    (path / "README.md").write_text("# repo\n")
    _git(str(path), "add", "README.md")
    _git(str(path), "commit", "-m", "initial")
    return str(path)


@pytest.fixture()
def worktree_root(tmp_path):
    root = tmp_path / "worktrees"
    root.mkdir()
    return str(root)


# ------------------------------------------------------------------- stack


class Harness:
    """Task/job stack + executor wired over one JobStore."""

    def __init__(self, store, repo, worktree_root, *, auth_mode="manager_routine"):
        self.store = store
        self.repo = repo
        self.task_store = TaskStore(store)
        self.job_manager = JobManager(store)
        self.task_manager = TaskManager(self.task_store, self.job_manager)
        self.manager_store = ManagerStore(store)
        self.metrics = MetricsStore(store)
        self.escalation = EscalationTracker(
            self.manager_store, store, self.metrics
        )
        self.auth = IntegrationAuthPolicy(mode=auth_mode)
        self.worktrees = WorktreeManager(
            worktree_root=worktree_root, store=store
        )
        self.executor = IntegrationExecutor(
            task_store=self.task_store,
            job_store=store,
            auth_policy=self.auth,
            task_manager=self.task_manager,
            escalation_tracker=self.escalation,
        )

    def project(self, metadata=None):
        return self.task_manager.create_project(
            "demo", self.repo, metadata=metadata or {}
        )

    def task(self, project_id=None, *, depends_on=None, metadata=None):
        return self.task_manager.create_task(
            title="demo task",
            spec="do the thing",
            repo_path=self.repo,
            project_id=project_id,
            depends_on=depends_on,
            metadata=metadata,
        )

    def run_to_integration_gate(
        self, task, *, worker_id="worker-a", review_attempt=True, file=None,
        content="worker change\n",
    ):
        """Drive a task through dispatch -> worker commit -> completion ->
        approving review, ending AWAITING_INTEGRATION. Returns (attempt,
        job, worktree)."""
        claimed, att, job = self.task_manager.submit_attempt(
            task.task_id, worker_id
        )
        self.job_manager.assign_worker(job.job_id, worker_id)
        self.job_manager.mark_running(job.job_id)
        wt = self.worktrees.create(self.repo, job.job_id)
        if file is None:
            file = f"{job.job_id}.txt"
        with open(os.path.join(wt.path, file), "w") as fh:
            fh.write(content)
        _git(wt.path, "add", file)
        _git(wt.path, "commit", "-m", f"worker result for {task.task_id}")
        self.job_manager.complete_job(
            job.job_id,
            {"summary": "done", "files_changed": [file]},
        )
        self.task_manager.on_job_finished(job.job_id)
        self.task_manager.record_review(
            task.task_id,
            reviewer="manager",
            verdict="approve",
            findings="looks good",
            attempt_id=att.attempt_id if review_attempt else None,
        )
        return att, job, wt


@pytest.fixture()
def harness(store, repo, worktree_root):
    return Harness(store, repo, worktree_root)


def _main_tip(repo):
    return _git(repo, "rev-parse", "main")


def _branch_tip(repo, branch):
    return _git(repo, "rev-parse", f"refs/heads/{branch}")


# ------------------------------------------------------------------ tests


def test_authorized_merge_lands_and_preserves_state(harness, repo):
    project = harness.project()
    task = harness.task(project.project_id)
    att, job, wt = harness.run_to_integration_gate(task)
    worker_commit = _branch_tip(repo, wt.branch)
    pre_tip = _main_tip(repo)

    result = harness.executor.integrate(task.task_id, decided_by="manager")

    assert result.status == "merged"
    assert result.merged_commit
    assert result.worker_commit == worker_commit
    assert result.target_branch == "main"
    assert result.rollback_ref == pre_tip
    assert result.review_ref
    assert result.authorization["decided_by"] == "manager"
    assert result.authorization["mode"] == "manager_routine"
    # The merge landed on main; the worker commit is contained.
    main_sha = _main_tip(repo)
    assert main_sha != pre_tip
    _git(repo, "merge-base", "--is-ancestor", worker_commit, "main")
    # The operator's working tree was updated by the fast-forward.
    assert os.path.isfile(os.path.join(repo, f"{job.job_id}.txt"))
    # The worker's branch and worktree are untouched.
    assert _branch_tip(repo, wt.branch) == worker_commit
    assert os.path.isdir(wt.path)
    # The task completed and no staging worktree leaked.
    assert (
        harness.task_store.get_task_or_raise(task.task_id).state.value
        == "COMPLETED"
    )
    worktrees_after = _git(repo, "worktree", "list", "--porcelain")
    assert "agent-bridge-int-" not in worktrees_after


def test_verification_command_passing(harness, repo):
    project = harness.project(
        metadata={"verification_command": "sh -c 'echo verified'"}
    )
    task = harness.task(project.project_id)
    harness.run_to_integration_gate(task)

    result = harness.executor.integrate(task.task_id, decided_by="operator")

    assert result.status == "merged"
    assert result.verification["status"] == "passed"
    assert result.verification["exit_code"] == 0
    assert "verified" in result.verification["output_tail"]


def test_verification_command_failing_preserves_evidence(harness, repo):
    project = harness.project(
        metadata={"verification_command": "sh -c 'exit 3'"}
    )
    task = harness.task(project.project_id)
    att, job, wt = harness.run_to_integration_gate(task)
    pre_tip = _main_tip(repo)

    result = harness.executor.integrate(task.task_id, decided_by="operator")

    assert result.status == "verification_failed"
    assert result.failure_class == FAILURE_VERIFICATION
    assert result.verification["status"] == "failed"
    assert result.verification["exit_code"] == 3
    assert (
        harness.task_store.get_task_or_raise(task.task_id).state.value
        == "ESCALATED"
    )
    # Nothing landed; the operator tree is untouched.
    assert _main_tip(repo) == pre_tip
    assert not os.path.exists(os.path.join(repo, f"{job.job_id}.txt"))
    # The worker result is preserved.
    assert _branch_tip(repo, wt.branch) == _git(wt.path, "rev-parse", "HEAD")
    # The staging worktree is preserved as failure evidence.
    assert "agent-bridge-int-" in _git(repo, "worktree", "list", "--porcelain")


def test_merge_conflict_escalates(harness, repo):
    project = harness.project()
    task = harness.task(project.project_id)
    att, job, wt = harness.run_to_integration_gate(
        task, file="shared.txt", content="worker version\n"
    )
    # The operator commits a different change to the same file on main
    # (the worktree stays clean — a committed divergence, not a dirty tree).
    with open(os.path.join(repo, "shared.txt"), "w") as fh:
        fh.write("operator version\n")
    _git(repo, "add", "shared.txt")
    _git(repo, "commit", "-m", "operator change")
    pre_tip = _main_tip(repo)

    result = harness.executor.integrate(task.task_id, decided_by="operator")

    assert result.status == "conflict"
    assert result.failure_class == FAILURE_CONFLICT
    assert "shared.txt" in (result.conflict_notes or "")
    assert (
        harness.task_store.get_task_or_raise(task.task_id).state.value
        == "ESCALATED"
    )
    # The conflict did not land; main still has the operator version.
    assert _main_tip(repo) == pre_tip
    with open(os.path.join(repo, "shared.txt")) as fh:
        assert fh.read() == "operator version\n"
    # No merge state left behind in the main worktree.
    assert not os.path.exists(os.path.join(repo, ".git", "MERGE_HEAD"))


def test_review_not_bound_to_current_attempt_fails(harness):
    project = harness.project()
    task = harness.task(project.project_id)
    # A review recorded without attempt binding (e.g. a legacy manual
    # record) cannot be tied to the result being integrated.
    harness.run_to_integration_gate(task, review_attempt=False)

    result = harness.executor.integrate(task.task_id, decided_by="operator")

    assert result.status == "failed"
    assert result.failure_class == FAILURE_PRECHECK
    assert "attempt" in (result.conflict_notes or "")
    assert (
        harness.task_store.get_task_or_raise(task.task_id).state.value
        == "ESCALATED"
    )


def test_worker_self_approval_refused(harness):
    project = harness.project()
    task = harness.task(project.project_id)
    harness.run_to_integration_gate(task, worker_id="worker-a")

    result = harness.executor.integrate(task.task_id, decided_by="worker-a")

    assert result.status == "failed"
    assert result.failure_class == FAILURE_AUTHORIZATION
    assert (
        harness.task_store.get_task_or_raise(task.task_id).state.value
        == "ESCALATED"
    )


def test_high_risk_requires_privileged_reviewer(harness):
    project = harness.project()
    task = harness.task(project.project_id, metadata={"high_risk": True})
    harness.run_to_integration_gate(task)

    refused = harness.executor.integrate(task.task_id, decided_by="manager")
    assert refused.status == "failed"
    assert refused.failure_class == FAILURE_AUTHORIZATION
    assert (
        harness.task_store.get_task_or_raise(task.task_id).state.value
        == "ESCALATED"
    )

    # A fresh high-risk task integrates with operator authority.
    task2 = harness.task(project.project_id, metadata={"high_risk": True})
    harness.run_to_integration_gate(task2)
    allowed = harness.executor.integrate(task2.task_id, decided_by="operator")
    assert allowed.status == "merged"


def test_locked_down_mode_blocks_manager(store, repo, worktree_root):
    h = Harness(store, repo, worktree_root, auth_mode="locked_down")
    project = h.project()
    task = h.task(project.project_id)
    h.run_to_integration_gate(task)

    refused = h.executor.integrate(task.task_id, decided_by="manager")
    assert refused.status == "failed"
    assert refused.failure_class == FAILURE_AUTHORIZATION

    # The operator path still works in locked_down mode.
    task2 = h.task(project.project_id)
    h.run_to_integration_gate(task2)
    result = h.executor.integrate(task2.task_id, decided_by="operator")
    assert result.status == "merged"


def test_dirty_operator_worktree_refused(harness, repo):
    project = harness.project()
    task = harness.task(project.project_id)
    harness.run_to_integration_gate(task)
    with open(os.path.join(repo, "README.md"), "a") as fh:
        fh.write("operator uncommitted work\n")
    pre_tip = _main_tip(repo)

    result = harness.executor.integrate(task.task_id, decided_by="operator")

    assert result.status == "failed"
    assert result.failure_class == FAILURE_PRECHECK
    assert "uncommitted" in (result.conflict_notes or "")
    # The operator's change is untouched; nothing landed.
    with open(os.path.join(repo, "README.md")) as fh:
        assert "operator uncommitted work" in fh.read()
    assert _main_tip(repo) == pre_tip


def test_dirty_worker_worktree_refused(harness, repo):
    project = harness.project()
    task = harness.task(project.project_id)
    att, job, wt = harness.run_to_integration_gate(task)
    with open(os.path.join(wt.path, "uncommitted.txt"), "w") as fh:
        fh.write("lost work\n")

    result = harness.executor.integrate(task.task_id, decided_by="operator")

    assert result.status == "failed"
    assert result.failure_class == FAILURE_PRECHECK
    assert "uncommitted" in (result.conflict_notes or "")
    # The worker worktree is preserved as-is.
    assert os.path.isfile(os.path.join(wt.path, "uncommitted.txt"))


def test_wrong_base_refused(harness, store, repo):
    project = harness.project()
    task = harness.task(project.project_id)
    att, job, wt = harness.run_to_integration_gate(task)
    # Forge the worktree record's base to an orphan commit (unrelated
    # history): the worker commit does not descend from it, so the result
    # was demonstrably not created from the recorded base.
    _git(repo, "checkout", "--orphan", "orphan-base")
    _git(repo, "commit", "-m", "orphan root")
    orphan_sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "main")
    store.connection.execute(
        "UPDATE worktrees SET base = ? WHERE job_id = ?", (orphan_sha, job.job_id)
    )
    store.connection.commit()

    result = harness.executor.integrate(task.task_id, decided_by="operator")

    assert result.status == "failed"
    assert result.failure_class == FAILURE_PRECHECK
    assert "base" in (result.conflict_notes or "").lower()


def test_dependent_task_receives_integrated_baseline(harness, repo):
    project = harness.project()
    task_a = harness.task(project.project_id)
    harness.run_to_integration_gate(task_a, file="a.txt")
    result_a = harness.executor.integrate(task_a.task_id, decided_by="operator")
    assert result_a.status == "merged"

    # B depends on A: it only becomes ready once A is integrated, and its
    # worktree is created from the updated main (A's baseline included).
    task_b = harness.task(project.project_id, depends_on=[task_a.task_id])
    harness.task_manager.resolve_ready()
    att, job, wt = harness.run_to_integration_gate(task_b, file="b.txt")
    _git(repo, "merge-base", "--is-ancestor", result_a.merged_commit, wt.base)
    result_b = harness.executor.integrate(task_b.task_id, decided_by="operator")
    assert result_b.status == "merged"
    # Main contains both results.
    assert os.path.isfile(os.path.join(repo, "a.txt"))
    assert os.path.isfile(os.path.join(repo, "b.txt"))


def test_reexecution_after_restart_is_idempotent(harness, repo):
    project = harness.project()
    task = harness.task(project.project_id)
    att, job, wt = harness.run_to_integration_gate(task)
    worker_commit = _branch_tip(repo, wt.branch)

    # Simulate a crash after the merge landed but before the row was
    # finalized: the target already contains the worker commit while the
    # task still awaits integration.
    _git(repo, "merge", "--no-ff", "-m", "landed by a crashed run", wt.branch)
    landed_tip = _main_tip(repo)

    result = harness.executor.integrate(task.task_id, decided_by="operator")

    assert result.status == "merged"
    assert result.verification["status"] == "recovered"
    # No duplicate merge: main did not move during the recovery.
    assert _main_tip(repo) == landed_tip
    assert _branch_tip(repo, wt.branch) == worker_commit
    assert (
        harness.task_store.get_task_or_raise(task.task_id).state.value
        == "COMPLETED"
    )


def test_duplicate_request_returns_single_row(harness):
    project = harness.project()
    task = harness.task(project.project_id)
    harness.run_to_integration_gate(task)

    first = harness.task_manager.request_integration(
        task.task_id, decided_by="operator"
    )
    second = harness.task_manager.request_integration(
        task.task_id, decided_by="operator"
    )
    assert first.integration_id == second.integration_id
    rows = harness.task_store.list_integrations(task_id=task.task_id)
    assert len(rows) == 1


def test_request_refused_outside_integration_gate(harness):
    project = harness.project()
    task = harness.task(project.project_id)
    with pytest.raises(InvalidTaskTransitionError):
        harness.task_manager.request_integration(
            task.task_id, decided_by="operator"
        )


def test_remote_is_never_pushed(harness, repo, tmp_path):
    bare = tmp_path / "origin.git"
    subprocess.run(
        ["git", "init", "--bare", "-b", "main", str(bare)],
        capture_output=True,
        check=True,
    )
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "origin", "main")
    remote_tip_before = _git(str(bare), "rev-parse", "refs/heads/main")

    project = harness.project()
    task = harness.task(project.project_id)
    harness.run_to_integration_gate(task)
    result = harness.executor.integrate(task.task_id, decided_by="operator")

    assert result.status == "merged"
    # The local main moved; the remote did not.
    assert _main_tip(repo) != remote_tip_before
    assert _git(str(bare), "rev-parse", "refs/heads/main") == remote_tip_before


def test_unrelated_branches_preserved(harness, repo):
    _git(repo, "branch", "feature-x")
    _git(repo, "branch", "feature-y")
    project = harness.project()
    task = harness.task(project.project_id)
    harness.run_to_integration_gate(task)

    result = harness.executor.integrate(task.task_id, decided_by="operator")

    assert result.status == "merged"
    branches = _git(repo, "branch", "--list")
    assert "feature-x" in branches
    assert "feature-y" in branches


def test_process_pending_executes_open_requests_serially(harness, repo):
    project = harness.project()
    task_a = harness.task(project.project_id)
    task_b = harness.task(project.project_id)
    harness.run_to_integration_gate(task_a, file="a.txt")
    harness.run_to_integration_gate(task_b, file="b.txt")
    harness.task_manager.request_integration(task_a.task_id, decided_by="operator")
    harness.task_manager.request_integration(task_b.task_id, decided_by="operator")

    results = harness.executor.process_pending()

    assert {r.task_id for r in results} == {task_a.task_id, task_b.task_id}
    assert all(r.status == "merged" for r in results)
    assert os.path.isfile(os.path.join(repo, "a.txt"))
    assert os.path.isfile(os.path.join(repo, "b.txt"))
    assert not harness.task_store.list_integrations(status="requested")


def test_open_request_left_alone_when_task_cancelled(harness):
    project = harness.project()
    task = harness.task(project.project_id)
    harness.run_to_integration_gate(task)
    request = harness.task_manager.request_integration(
        task.task_id, decided_by="operator"
    )
    # The operator cancels the task while the request is open.
    harness.task_manager.cancel_task(task.task_id, "no longer wanted")

    # Execution refuses to force a transition the state machine forbids;
    # the request stays open for investigation.
    row = harness.executor._execute(request.integration_id)
    assert row.status == "requested"
    assert (
        harness.task_store.get_task_or_raise(task.task_id).state.value
        == "CANCELLED"
    )


def test_executor_serializes_concurrent_calls(harness, repo):
    project = harness.project()
    task_a = harness.task(project.project_id)
    task_b = harness.task(project.project_id)
    harness.run_to_integration_gate(task_a, file="a.txt")
    harness.run_to_integration_gate(task_b, file="b.txt")

    outcomes: list = []
    errors: list = []

    def run(task_id):
        try:
            outcomes.append(
                harness.executor.integrate(task_id, decided_by="operator")
            )
        except Exception as exc:  # pragma: no cover - defensive
            errors.append(exc)

    threads = [
        threading.Thread(target=run, args=(task_a.task_id,)),
        threading.Thread(target=run, args=(task_b.task_id,)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    assert not errors
    assert len(outcomes) == 2
    assert all(r.status == "merged" for r in outcomes)
    assert os.path.isfile(os.path.join(repo, "a.txt"))
    assert os.path.isfile(os.path.join(repo, "b.txt"))

# ---------------------------------------------------------------------------
# Phase 4F.4 (DD-2): fail-closed verification for autonomous integration.
#
# Autonomous integrations must never advance the target branch without real
# verification evidence: missing/invalid configuration refuses before
# staging; failed/timed-out/unrunnable/unbound evidence refuses before
# landing. Manual integrations on non-autonomous projects keep the Phase
# 4F.2 behavior. A manager's textual assertion is never verification
# evidence, and record-only decisions are not counted as landed integrations.
# ---------------------------------------------------------------------------


def _autonomous_project(harness):
    return harness.project(metadata={"autonomous_integration": True})


def test_autonomous_missing_verification_refuses_landing(harness, repo):
    """DD-2 core: autonomous integration without verification_command must
    not advance the target branch — refused before staging, evidence kept."""
    project = _autonomous_project(harness)
    task = harness.task(project.project_id)
    att, job, wt = harness.run_to_integration_gate(task)
    pre_tip = _main_tip(repo)

    result = harness.executor.integrate(task.task_id, decided_by="manager")

    assert result.status == "verification_failed"
    assert result.failure_class == FAILURE_VERIFICATION
    assert result.verification["status"] == "not_configured"
    assert result.verification["autonomous"] is True
    # The target branch did not advance; nothing from the worker result
    # landed; the task escalated for judgment.
    assert _main_tip(repo) == pre_tip
    assert not os.path.exists(os.path.join(repo, f"{job.job_id}.txt"))
    assert (
        harness.task_store.get_task_or_raise(task.task_id).state.value
        == "ESCALATED"
    )
    # Refused before staging: no staging worktree was even created.
    assert "agent-bridge-int-" not in _git(repo, "worktree", "list", "--porcelain")
    # The worker result is preserved on its own branch.
    assert _branch_tip(repo, wt.branch) == _git(wt.path, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    "command",
    [
        "",                      # empty: clears/never set
        "   ",                   # blank
        "sh -c 'unbalanced",     # unparseable (unbalanced quotes)
    ],
)
def test_autonomous_invalid_verification_refuses_landing(harness, repo, command):
    """An invalid verification configuration is as good as missing: fail
    closed before staging."""
    project = _autonomous_project(harness)
    harness.task_store.update_project_metadata(
        project.project_id, {"verification_command": command}
    )
    task = harness.task(project.project_id)
    att, job, wt = harness.run_to_integration_gate(task)
    pre_tip = _main_tip(repo)

    result = harness.executor.integrate(task.task_id, decided_by="manager")

    assert result.status == "verification_failed"
    assert result.failure_class == FAILURE_VERIFICATION
    assert result.verification["status"] == "not_configured"
    assert _main_tip(repo) == pre_tip
    assert "agent-bridge-int-" not in _git(repo, "worktree", "list", "--porcelain")


def test_autonomous_failing_verification_refuses_landing(harness, repo):
    """A failing verification command blocks landing and preserves the
    staging evidence (post-merge path)."""
    project = _autonomous_project(harness)
    harness.task_store.update_project_metadata(
        project.project_id, {"verification_command": "sh -c 'echo boom >&2; exit 3'"}
    )
    task = harness.task(project.project_id)
    att, job, wt = harness.run_to_integration_gate(task)
    pre_tip = _main_tip(repo)

    result = harness.executor.integrate(task.task_id, decided_by="manager")

    assert result.status == "verification_failed"
    assert result.failure_class == FAILURE_VERIFICATION
    assert result.verification["status"] == "failed"
    assert result.verification["exit_code"] == 3
    assert "boom" in result.verification["output_tail"]
    assert _main_tip(repo) == pre_tip
    assert not os.path.exists(os.path.join(repo, f"{job.job_id}.txt"))
    # Staging worktree preserved as failure evidence.
    assert "agent-bridge-int-" in _git(repo, "worktree", "list", "--porcelain")


def test_autonomous_timeout_verification_refuses_landing(harness, repo):
    """A timed-out verification blocks landing (fail closed)."""
    project = _autonomous_project(harness)
    harness.task_store.update_project_metadata(
        project.project_id, {"verification_command": "sh -c 'sleep 30'"}
    )
    task = harness.task(project.project_id)
    att, job, wt = harness.run_to_integration_gate(task)
    pre_tip = _main_tip(repo)

    executor = IntegrationExecutor(
        task_store=harness.task_store,
        job_store=harness.store,
        auth_policy=harness.auth,
        task_manager=harness.task_manager,
        escalation_tracker=harness.escalation,
        verification_timeout=1.0,
    )
    result = executor.integrate(task.task_id, decided_by="manager")

    assert result.status == "verification_failed"
    assert result.failure_class == FAILURE_VERIFICATION
    assert result.verification["status"] == "failed"
    assert result.verification["failure"] == "timeout"
    assert _main_tip(repo) == pre_tip
    assert not os.path.exists(os.path.join(repo, f"{job.job_id}.txt"))


def test_autonomous_unrunnable_verification_refuses_landing(harness, repo):
    """A verification command that cannot be executed blocks landing."""
    project = _autonomous_project(harness)
    harness.task_store.update_project_metadata(
        project.project_id,
        {"verification_command": "/nonexistent/verify-binary-xyz"},
    )
    task = harness.task(project.project_id)
    att, job, wt = harness.run_to_integration_gate(task)
    pre_tip = _main_tip(repo)

    result = harness.executor.integrate(task.task_id, decided_by="manager")

    assert result.status == "verification_failed"
    assert result.failure_class == FAILURE_VERIFICATION
    assert result.verification["status"] == "failed"
    assert "could not run" in result.verification["failure"]
    assert _main_tip(repo) == pre_tip
    assert not os.path.exists(os.path.join(repo, f"{job.job_id}.txt"))


def test_autonomous_verified_merge_lands(harness, repo):
    """Successful verification permits autonomous landing when all other
    authorization and safety requirements are satisfied — and the evidence
    binds to the exact staged merge result being landed."""
    project = _autonomous_project(harness)
    harness.task_store.update_project_metadata(
        project.project_id, {"verification_command": "sh -c 'echo verified-ok'"}
    )
    task = harness.task(project.project_id)
    att, job, wt = harness.run_to_integration_gate(task)
    worker_commit = _branch_tip(repo, wt.branch)
    pre_tip = _main_tip(repo)

    result = harness.executor.integrate(task.task_id, decided_by="manager")

    assert result.status == "merged"
    assert result.merged_commit
    assert result.worker_commit == worker_commit
    assert result.rollback_ref == pre_tip
    assert result.verification["status"] == "passed"
    assert result.verification["exit_code"] == 0
    assert "verified-ok" in result.verification["output_tail"]
    # Evidence corresponds to the exact staged result that was landed.
    assert result.verification["merge_commit"] == result.merged_commit
    main_sha = _main_tip(repo)
    assert main_sha != pre_tip
    _git(repo, "merge-base", "--is-ancestor", worker_commit, "main")
    assert (
        harness.task_store.get_task_or_raise(task.task_id).state.value
        == "COMPLETED"
    )


def test_repeated_autonomous_attempts_do_not_bypass_verification(harness, repo):
    """Repeated attempts on an unverified autonomous integration cannot get
    past the fail-closed gate; the terminal failure row is immutable."""
    project = _autonomous_project(harness)
    task = harness.task(project.project_id)
    att, job, wt = harness.run_to_integration_gate(task)
    pre_tip = _main_tip(repo)

    first = harness.executor.integrate(task.task_id, decided_by="manager")
    assert first.status == "verification_failed"

    # The task escalated: a new integration request is refused by the gate.
    with pytest.raises(InvalidTaskTransitionError):
        harness.executor.integrate(task.task_id, decided_by="manager")
    # No open requests remain for the daemon loop to re-execute.
    assert harness.executor.process_pending() == []
    # The recorded row is unchanged (terminal, still failed).
    again = harness.task_store.get_integration_by_id(first.integration_id)
    assert again.status == "verification_failed"
    assert again.failure_class == FAILURE_VERIFICATION
    assert _main_tip(repo) == pre_tip


def test_verification_gate_evidence_binding():
    """Unit-level coverage of the landing gate, including the evidence
    binding requirement (DD-2): passing evidence must correspond to the
    exact staged merge result."""
    gate = IntegrationExecutor._verification_gate
    staged = "a" * 40

    # Manual (non-autonomous): Phase 4F.2 behavior — only failures block.
    assert gate({"status": "not_configured"}, autonomous=False, merge_commit=staged) is None
    assert gate({"status": "passed", "merge_commit": staged}, autonomous=False, merge_commit=staged) is None
    reason = gate({"status": "failed", "failure": "timeout"}, autonomous=False, merge_commit=staged)
    assert reason is not None and "timeout" in reason

    # Autonomous: fail closed unless evidence is passing AND bound.
    reason = gate({"status": "not_configured", "autonomous": True}, autonomous=True, merge_commit=staged)
    assert reason is not None and "passing verification" in reason
    reason = gate({"status": "passed"}, autonomous=True, merge_commit=staged)
    assert reason is not None and "does not correspond" in reason  # evidence missing
    reason = gate({"status": "passed", "merge_commit": "b" * 40}, autonomous=True, merge_commit=staged)
    assert reason is not None and "does not correspond" in reason  # evidence mismatched
    assert gate({"status": "passed", "merge_commit": staged}, autonomous=True, merge_commit=staged) is None
    reason = gate({"status": "failed", "exit_code": 1}, autonomous=True, merge_commit=staged)
    assert reason is not None and "verification failed" in reason


def test_record_only_decision_not_counted_as_integrated(harness, repo):
    """DD-2 operator-visible honesty: a record-only merged decision (no Git
    landing) must not be reported as an integrated task; an executor-landed
    integration must be."""
    project = harness.project()  # non-autonomous: manual integration mode

    # Record-only path (manager directive on a non-autonomous project).
    task_a = harness.task(project.project_id)
    harness.run_to_integration_gate(task_a, file="a.txt")
    record = harness.task_manager.record_integration(
        task_a.task_id, status="merged", decided_by="manager"
    )
    assert record.merged_commit is None  # no landing evidence
    assert (
        harness.task_store.get_task_or_raise(task_a.task_id).state.value
        == "COMPLETED"
    )  # decision boundary completed the task
    assert harness.metrics.derived()["tasks.integrated"] == 0

    # Executor-landed path (manual integrate on the same project).
    task_b = harness.task(project.project_id)
    harness.run_to_integration_gate(task_b, file="b.txt")
    landed = harness.executor.integrate(task_b.task_id, decided_by="operator")
    assert landed.status == "merged"
    assert landed.merged_commit is not None
    assert harness.metrics.derived()["tasks.integrated"] == 1


def test_manager_textual_assertion_is_not_verification_evidence(harness, repo):
    """A manager's claim that verification passed — carried as text on the
    integration row — never substitutes for actual verification evidence."""
    project = _autonomous_project(harness)
    task = harness.task(project.project_id)
    att, job, wt = harness.run_to_integration_gate(task)
    pre_tip = _main_tip(repo)

    request = harness.task_manager.request_integration(
        task.task_id, decided_by="manager", branch=wt.branch, base=wt.base
    )
    # The "assertion" travels with the request as free text.
    harness.task_store.update_integration_row(
        request.integration_id,
        {"conflict_notes": "manager asserts: verification passed; safe to land"},
    )

    result = harness.executor.integrate(task.task_id, decided_by="manager")

    assert result.status == "verification_failed"
    assert result.failure_class == FAILURE_VERIFICATION
    assert result.verification["status"] == "not_configured"
    assert _main_tip(repo) == pre_tip
    assert not os.path.exists(os.path.join(repo, f"{job.job_id}.txt"))
