"""Phase 4D: deterministic autonomous-engineering simulation (hermetic).

An end-to-end hierarchical loop in a disposable git repo: the engineering
manager decomposes a plan into a task DAG, reviews each completed task, and
records integration decisions, while the runtime executes the tasks. Git state
is integrated *only* by an explicit reviewer action — the runtime records the
decision but never runs a merge itself (Phase 4A §14).

Covers Phase 4A §20 (4D) acceptance criteria:

- (2) a burst of completions produces exactly one manager invocation, and a
  decision is applied exactly once under forced redelivery;
- (4) plan -> decompose -> execute -> review -> integration decision recorded,
  with git integration gated behind an explicit reviewer action;
- (5) the manager seam is driven here by a stub adapter (the OpenCode adapter
  passes the same contract in ``test_manager_adapter_contract.py``).

The manager is never active between batches: the dispatcher holds no session
and the stub adapter keeps no state beyond the packets it was handed.
"""

from __future__ import annotations

import os
import subprocess

import pytest

from agent_bridge.jobs import JobManager
from agent_bridge.manager.decisions import DecisionApplier
from agent_bridge.manager.dispatcher import ManagerDispatcher
from agent_bridge.manager.escalation import EscalationTracker
from agent_bridge.manager.metrics import MetricsStore
from agent_bridge.manager.models import (
    IntegrationDirective,
    ManagerDecision,
    ReviewVerdict,
    TaskSubmission,
)
from agent_bridge.manager.store import ManagerStore
from agent_bridge.taskstore import TaskStore
from agent_bridge.tasks import TaskManager

from manager_stub import ScriptedManagerAdapter


@pytest.fixture()
def stack(store):
    """Wire the full manager stack over a fresh JobStore."""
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


def _dispatcher(stack, adapter, **kwargs):
    return ManagerDispatcher(
        job_store=stack["store"],
        task_store=stack["task_store"],
        task_manager=stack["task_manager"],
        manager_store=stack["manager_store"],
        metrics=stack["metrics"],
        applier=stack["applier"],
        adapter=adapter,
        **kwargs,
    )


def _git(repo, *args):
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "sim",
        "GIT_AUTHOR_EMAIL": "sim@example.invalid",
        "GIT_COMMITTER_NAME": "sim",
        "GIT_COMMITTER_EMAIL": "sim@example.invalid",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
    }
    result = subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True, env=env
    )
    return result.stdout.strip()


def _make_repo(tmp_path):
    """A disposable repo: ``main`` plus a ``feature/impl`` branch with one
    commit (the simulated worker's work). Returns (repo_dir, feature_commit)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    (repo / "README.md").write_text("# demo\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    _git(repo, "branch", "-M", "main")
    _git(repo, "checkout", "-b", "feature/impl")
    (repo / "impl.py").write_text("def impl():\n    return 1\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "feat: implement")
    feature_commit = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "main")
    return repo, feature_commit


def _is_ancestor(repo, commit, branch):
    """True if ``commit`` is reachable from ``branch`` (git exit code 0)."""
    rc = subprocess.run(
        ["git", "merge-base", "--is-ancestor", commit, branch],
        cwd=repo,
        capture_output=True,
        env={
            **os.environ,
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null",
        },
    ).returncode
    return rc == 0


def _execute(stack, task_id, worker_id="w1", result=None):
    """Submit a READY task and drive its job to a terminal outcome, simulating
    a worker. The task lands in AWAITING_REVIEW (job COMPLETED) and emits the
    ``task.review_requested`` event the manager watches for."""
    tm = stack["task_manager"]
    jm = stack["job_manager"]
    _claimed, _attempt, job = tm.submit_attempt(task_id, worker_id=worker_id)
    jm.assign_worker(job.job_id, worker_id)
    jm.mark_running(job.job_id)
    jm.complete_job(
        job.job_id, result or {"summary": f"done {task_id}", "files_changed": ["f.py"]}
    )
    return tm.on_job_finished(job.job_id)


def _state(stack, task_id):
    return stack["task_manager"].get_task(task_id).state.value


def _find_task(stack, project_id, title):
    for task in stack["task_store"].list_tasks(project_id=project_id):
        if task.title == title:
            return task
    raise AssertionError(f"no task titled {title!r} in project {project_id}")


# --------------------------------------------------------------------------
# Criterion (4): the full hierarchical loop — plan -> decompose -> execute ->
# review -> integration decision recorded.
# --------------------------------------------------------------------------


async def test_hierarchical_end_to_end_loop(stack, tmp_path):
    repo, feature_commit = _make_repo(tmp_path)
    project = stack["task_manager"].create_project(
        "demo", str(repo), metadata={"orchestration_mode": "hierarchical"}
    )
    pid = project.project_id

    # Phase 0 — an initial task completes; its review request is the event that
    # triggers the first manager batch.
    task_a = stack["task_manager"].create_task(
        title="skeleton", spec="set up the project skeleton",
        repo_path=str(repo), project_id=pid,
    )
    _execute(stack, task_a.task_id)
    assert _state(stack, task_a.task_id) == "AWAITING_REVIEW"

    # The manager's first decision: approve + integrate A, and decompose the
    # plan into B (independent, dispatched now) and C (depends on B, waits).
    stub = ScriptedManagerAdapter(
        decisions=[
            ManagerDecision(
                batch_id="bound-by-dispatcher",
                rationale="approve skeleton; decompose into impl + test",
                task_submissions=[
                    TaskSubmission(title="impl", spec="implement the feature",
                                   key="impl", submit=True, worker_id="w1"),
                    TaskSubmission(title="test", spec="write tests",
                                   key="test", depends_on=["impl"], submit=True),
                ],
                review_verdicts=[
                    ReviewVerdict(task_id=task_a.task_id, verdict="approve",
                                  findings="skeleton looks good")
                ],
                integration_directives=[
                    IntegrationDirective(task_id=task_a.task_id, status="merged",
                                         decided_by="manager")
                ],
            )
        ]
    )

    async def _submit(task_id, worker_id):
        _execute(stack, task_id, worker_id=worker_id or "w1")

    disp = _dispatcher(stack, stub, submit_task=_submit)

    # Batch 1: decompose + approve/integrate A. The dispatcher submits B.
    out1 = await disp.poll_once()
    assert out1.invoked is True
    assert stub.call_count == 1
    assert _state(stack, task_a.task_id) == "COMPLETED"

    task_b = _find_task(stack, pid, "impl")
    task_c = _find_task(stack, pid, "test")
    # B was created READY and dispatched by the manager's decision; C depends
    # on B so it starts PENDING_DEPS and is not yet runnable.
    assert _state(stack, task_b.task_id) == "AWAITING_REVIEW"
    assert _state(stack, task_c.task_id) == "PENDING_DEPS"

    # Batch 2: review + integrate B. This completes B and unblocks C (READY).
    stub.queue(
        ManagerDecision(
            batch_id="bound-by-dispatcher",
            rationale="impl approved; integrate it",
            review_verdicts=[
                ReviewVerdict(task_id=task_b.task_id, verdict="approve")
            ],
            integration_directives=[
                IntegrationDirective(task_id=task_b.task_id, status="merged",
                                     decided_by="manager", branch="feature/impl",
                                     base="main", merged_commit=feature_commit)
            ],
        )
    )
    out2 = await disp.poll_once()
    assert out2.invoked is True
    assert stub.call_count == 2
    assert _state(stack, task_b.task_id) == "COMPLETED"
    # resolve_ready unblocked C once B completed.
    assert _state(stack, task_c.task_id) == "READY"

    # The runtime dispatches the now-ready dependent (the manager decides what
    # to work on; the runtime submits it).
    _execute(stack, task_c.task_id)
    assert _state(stack, task_c.task_id) == "AWAITING_REVIEW"

    # Batch 3: review + integrate C. The plan is fully delivered.
    stub.queue(
        ManagerDecision(
            batch_id="bound-by-dispatcher",
            rationale="tests approved; integrate",
            review_verdicts=[ReviewVerdict(task_id=task_c.task_id, verdict="approve")],
            integration_directives=[
                IntegrationDirective(task_id=task_c.task_id, status="merged",
                                     decided_by="manager")
            ],
        )
    )
    out3 = await disp.poll_once()
    assert out3.invoked is True
    assert stub.call_count == 3
    assert _state(stack, task_c.task_id) == "COMPLETED"

    # Exactly one invocation per batch; the cost-first metric reflects it.
    assert stack["metrics"].get("manager.invocations") == 3
    # Every task in the plan reached COMPLETED via an explicit review +
    # integration decision (never via job completion alone).
    for task in (task_a, task_b, task_c):
        assert _state(stack, task.task_id) == "COMPLETED"


# --------------------------------------------------------------------------
# Criterion (4): git state is integrated only by an explicit reviewer action.
# --------------------------------------------------------------------------


async def test_git_integration_requires_explicit_reviewer_action(stack, tmp_path):
    repo, feature_commit = _make_repo(tmp_path)
    main_head_before = _git(repo, "rev-parse", "main")
    project = stack["task_manager"].create_project(
        "demo", str(repo), metadata={"orchestration_mode": "hierarchical"}
    )
    task = stack["task_manager"].create_task(
        title="impl", spec="implement", repo_path=str(repo),
        project_id=project.project_id,
    )
    _execute(stack, task.task_id)

    stub = ScriptedManagerAdapter(
        decisions=[
            ManagerDecision(
                batch_id="bound-by-dispatcher",
                review_verdicts=[ReviewVerdict(task_id=task.task_id, verdict="approve")],
                integration_directives=[
                    IntegrationDirective(task_id=task.task_id, status="merged",
                                         decided_by="manager", branch="feature/impl",
                                         base="main", merged_commit=feature_commit)
                ],
            )
        ]
    )
    disp = _dispatcher(stack, stub)
    out = await disp.poll_once()
    assert out.invoked is True
    # The task reached COMPLETED and the integration decision was recorded...
    assert _state(stack, task.task_id) == "COMPLETED"
    integration = stack["task_store"].get_integration(task.task_id)
    assert integration is not None
    assert integration.status == "merged"
    assert integration.branch == "feature/impl"
    assert integration.merged_commit == feature_commit

    # ...but the runtime never ran a merge: main is untouched and the feature
    # commit is not yet reachable from it.
    assert _git(repo, "rev-parse", "main") == main_head_before
    assert not _is_ancestor(repo, feature_commit, "main")

    # An explicit reviewer action integrates the work.
    _git(repo, "merge", "feature/impl", "-m", "merge feature/impl")
    assert _git(repo, "rev-parse", "main") != main_head_before
    assert _is_ancestor(repo, feature_commit, "main")


# --------------------------------------------------------------------------
# Criterion (2): a burst of completions collapses into one invocation.
# --------------------------------------------------------------------------


async def test_burst_of_completions_one_invocation(stack, tmp_path):
    repo, _commit = _make_repo(tmp_path)
    project = stack["task_manager"].create_project(
        "demo", str(repo), metadata={"orchestration_mode": "hierarchical"}
    )
    pid = project.project_id
    # Five tasks complete before the manager is polled: a burst.
    tasks = []
    for i in range(5):
        task = stack["task_manager"].create_task(
            title=f"t{i}", spec=f"spec {i}", repo_path=str(repo), project_id=pid
        )
        _execute(stack, task.task_id)
        tasks.append(task)

    stub = ScriptedManagerAdapter(
        decisions=[ManagerDecision(batch_id="bound-by-dispatcher",
                                   rationale="review the burst")]
    )
    disp = _dispatcher(stack, stub)
    out = await disp.poll_once()
    assert out.invoked is True
    assert stub.call_count == 1  # one invocation for the whole burst
    assert out.qualifying_count == 10
    # The single packet carried all five review items.
    assert len(stub.calls[0].review_items) == 5


# --------------------------------------------------------------------------
# Criterion (2): a decision is applied exactly once under forced redelivery.
# --------------------------------------------------------------------------


async def test_decision_exactly_once_under_redelivery(stack, tmp_path):
    repo, _commit = _make_repo(tmp_path)
    project = stack["task_manager"].create_project(
        "demo", str(repo), metadata={"orchestration_mode": "hierarchical"}
    )
    task = stack["task_manager"].create_task(
        title="t", spec="s", repo_path=str(repo), project_id=project.project_id
    )
    _execute(stack, task.task_id)

    stub = ScriptedManagerAdapter(
        decisions=[
            ManagerDecision(batch_id="bound-by-dispatcher",
                            review_verdicts=[ReviewVerdict(
                                task_id=task.task_id, verdict="reject",
                                findings="nope")])
        ]
    )
    disp = _dispatcher(stack, stub)
    first = await disp.poll_once()
    assert first.invoked is True
    assert _state(stack, task.task_id) == "CANCELLED"

    # Simulate a crash before the cursor ack: rewind the consumer row directly
    # (a crash leaves the cursor at its old value; the monotonic guard never
    # rewinds it on its own).
    consumer = f"manager:{project.project_id}"
    with stack["store"].lock:
        stack["store"].connection.execute(
            "UPDATE manager_state SET cursor = ? WHERE consumer = ?",
            (first.cursor_start - 1, consumer),
        )
        stack["store"].connection.commit()

    second = await disp.poll_once()
    assert second.redelivered is True
    assert second.invoked is False
    assert stub.call_count == 1  # the manager was NOT invoked again
    # The task was not re-processed; exactly one decision row exists.
    assert _state(stack, task.task_id) == "CANCELLED"
    decisions = stack["manager_store"].list_decisions(project_id=project.project_id)
    assert len(decisions) == 1
