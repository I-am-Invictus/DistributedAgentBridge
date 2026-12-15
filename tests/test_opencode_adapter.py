"""Tests for the OpenCode worker adapter against a mocked OpenCode API.

Covers: session creation, task submission, successful completion, failed
execution, interrupted execution, connection loss, server restart/recovery,
session-id ↔ job-id mapping, git worktree isolation, and orphaned-session
reconciliation at startup.
"""

import asyncio
import os
import subprocess
import time

import pytest

from agent_bridge.adapters.base import (
    WorkerExecutionBudgetExceededError,
    WorkerProgressStalledError,
    WorkerUnavailableError,
)
from agent_bridge.adapters.opencode import OpenCodeAdapter
from agent_bridge.config import ConfigError, load_workers
from agent_bridge.jobs import JobState
from agent_bridge.models import Job
from agent_bridge.service import BridgeService
from agent_bridge.worktrees import WorktreeError, WorktreeManager

from fake_opencode import FakeOpenCode


def make_job(job_id="job-test000001", repo="/repo/x", task="implement feature X"):
    return Job(job_id=job_id, task=task, repo_path=repo)


async def wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    raise AssertionError("condition not met within timeout")


async def wait_for_terminal(service, job_id, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = await service.job_status(job_id)
        if status.is_terminal:
            return status
        await asyncio.sleep(0.05)
    raise AssertionError(f"job {job_id} never reached a terminal state")


@pytest.fixture()
def fake():
    f = FakeOpenCode()
    f.start()
    yield f
    f.stop()


@pytest.fixture()
def events():
    return []


@pytest.fixture()
def finishes():
    return []


@pytest.fixture()
def adapter(fake, events, finishes, monkeypatch):
    monkeypatch.delenv("OPENCODE_SERVER_USERNAME", raising=False)
    monkeypatch.delenv("OPENCODE_SERVER_PASSWORD", raising=False)
    return OpenCodeAdapter(
        "oc1",
        url=fake.url,
        timeout=1.0,
        health_interval=0.05,
        poll_seconds=0.05,
        quiet_seconds=0.2,
        stall_timeout=30.0,
        on_event=lambda job_id, level, msg: events.append((job_id, level, msg)),
        on_finish=lambda job_id, res, err, canc: finishes.append(
            (job_id, res, err, canc)
        ),
    )


# ------------------------------------------------------- session creation


async def test_submit_creates_session_with_directory_and_mapping(
    fake, adapter, finishes
):
    job = make_job()
    await adapter.submit(job)

    assert len(fake.sessions) == 1
    session = next(iter(fake.sessions.values()))
    assert session["directory"] == "/repo/x"
    assert job.job_id in session["title"]
    assert session["metadata"]["bridge_job_id"] == job.job_id
    assert session["metadata"]["bridge_worker_id"] == "oc1"

    status = await adapter.status(job.job_id)
    assert status["session_id"] in fake.sessions
    assert status["running"] is True
    assert await adapter.get_result(job.job_id) is None
    await adapter.shutdown()


async def test_session_id_mapping_is_per_job(fake, adapter, finishes):
    job_a = make_job(job_id="job-aaaa000001")
    job_b = make_job(job_id="job-bbbb000002")
    await adapter.submit(job_a)
    await adapter.submit(job_b)

    mapped = {
        meta["bridge_job_id"]: sid
        for sid, s in fake.sessions.items()
        for meta in [s["metadata"]]
    }
    assert set(mapped) == {"job-aaaa000001", "job-bbbb000002"}
    assert mapped["job-aaaa000001"] != mapped["job-bbbb000002"]

    assert await adapter.cancel(job_a.job_id) is True
    assert fake.aborted_sessions == [mapped["job-aaaa000001"]]
    await adapter.shutdown()


# -------------------------------------------------------- task submission


async def test_submit_sends_task_as_text_part(fake, adapter):
    job = make_job()
    await adapter.submit(job)

    sid, body = fake.last_prompt
    assert sid in fake.sessions
    assert body["parts"][0]["type"] == "text"
    assert body["parts"][0]["text"] == job.task
    assert "model" not in body
    await adapter.shutdown()


async def test_duplicate_submit_raises(fake, adapter):
    job = make_job()
    await adapter.submit(job)
    with pytest.raises(WorkerUnavailableError):
        await adapter.submit(job)
    await adapter.shutdown()


# ------------------------------------------------------- completion paths


async def test_successful_completion(fake, adapter, finishes, events):
    fake.complete_after = 0.05
    job = make_job()
    await adapter.submit(job)

    await wait_for(lambda: finishes)
    job_id, result, error, cancelled = finishes[0]
    assert job_id == job.job_id
    assert error is None
    assert cancelled is False
    assert "worker completed task" in result["summary"]
    assert result["files_changed"] == ["src/feature.py"]
    assert result["log_ref"].startswith("opencode:session/")
    assert any("session" in msg for _, _, msg in events)
    await adapter.shutdown()


async def test_fast_completion_before_first_poll_still_succeeds(
    fake, adapter, finishes
):
    """Regression: the server creates an assistant *placeholder* as soon as
    the prompt is queued (no parts, not completed). A task finishing before
    the watcher's first poll must still be collected via the completed
    message — the placeholder must never be mistaken for a reply."""
    fake.complete_after = 0.0
    job = make_job()
    await adapter.submit(job)

    await wait_for(lambda: finishes)
    _, result, error, cancelled = finishes[0]
    assert error is None
    assert cancelled is False
    assert result is not None
    assert "worker completed task" in result["summary"]
    await adapter.shutdown()


async def test_idle_session_without_reply_fails_on_stall(fake, finishes):
    """A session that never produces a completed assistant turn must fail
    after the stall timeout, not hang forever."""
    adapter = OpenCodeAdapter(
        "oc1",
        url=fake.url,
        timeout=1.0,
        health_interval=0.05,
        poll_seconds=0.05,
        quiet_seconds=0.1,
        stall_timeout=0.3,
        on_finish=lambda job_id, res, err, canc: finishes.append(
            (job_id, res, err, canc)
        ),
    )
    session_id = fake.create_session("/repo/x", "stale", {})
    await adapter._ensure_started()
    with pytest.raises(WorkerProgressStalledError, match="no progress"):
        await adapter._await_completion(session_id)
    await adapter.shutdown()


async def test_active_tool_progress_resets_stall_watchdog(fake, monkeypatch):
    """Changing tool state counts as progress before the reply settles."""
    adapter = OpenCodeAdapter(
        "oc1",
        url=fake.url,
        timeout=1.0,
        poll_seconds=0.01,
        quiet_seconds=0.01,
        stall_timeout=0.04,
    )
    progress = iter(
        [
            [{"role": "assistant", "created": 1, "completed": False,
              "parts": 1, "has_text": False, "has_error": False,
              "progress": "tool-started"}],
            [{"role": "assistant", "created": 1, "completed": False,
              "parts": 1, "has_text": False, "has_error": False,
              "progress": "tool-finished"}],
            [{"role": "assistant", "created": 1, "completed": True,
              "parts": 1, "has_text": True, "has_error": False,
              "progress": "reply-complete"}],
        ]
    )

    async def entries(_session_id, **_kwargs):
        try:
            return next(progress)
        except StopIteration:
            return [{"role": "assistant", "created": 1, "completed": True,
                     "parts": 1, "has_text": True, "has_error": False,
                     "progress": "reply-complete"}]

    monkeypatch.setattr(adapter, "_message_entries", entries)
    await adapter._await_completion("ses_progress")
    await adapter.shutdown()


async def test_stall_reconciles_session_before_finishing_job(fake, adapter, finishes):
    """A progress failure aborts and rechecks the worker session first."""
    job = make_job()
    session_id = fake.create_session("/repo/x", "stalled", {})
    adapter._sessions[job.job_id] = session_id
    error = WorkerProgressStalledError("oc1", session_id, 900)
    await adapter._ensure_started()

    await adapter._reconcile_stalled_session(job.job_id, session_id, error)

    assert fake.aborted_sessions == [session_id]
    assert finishes == [(job.job_id, None, str(error), False)]
    await adapter.shutdown()


async def test_unconfirmed_abort_keeps_job_nonterminal(fake, adapter, finishes, monkeypatch):
    """An unconfirmed remote abort must block retry rather than race the worktree."""
    job = make_job(job_id="job-unconfirmed")
    session_id = fake.create_session("/repo/x", "stalled", {})
    adapter._sessions[job.job_id] = session_id
    await adapter._ensure_started()
    monkeypatch.setattr(adapter, "cancel", lambda _job_id: _false_async())

    async def entries(_session_id, **_kwargs):
        return [{"role": "assistant", "created": 1, "completed": False,
                 "parts": 1, "has_text": False, "has_error": False,
                 "progress": "still-active"}]

    async def _false_async():
        return False

    monkeypatch.setattr(adapter, "_message_entries", entries)
    await adapter._reconcile_stalled_session(
        job.job_id, session_id, WorkerProgressStalledError("oc1", session_id, 900)
    )
    assert finishes == []
    await adapter.shutdown()


async def test_assignment_execution_budget_is_distinct_from_stall_watchdog(
    fake, adapter
):
    session_id = fake.create_session("/repo/x", "budget", {})
    await adapter._ensure_started()
    adapter._execution_budgets["job-budget"] = 0.04

    with pytest.raises(WorkerExecutionBudgetExceededError, match="execution budget"):
        await adapter._await_completion(session_id, job_id="job-budget")
    await adapter.shutdown()


async def test_placeholder_reply_is_not_collected_midflight(fake, adapter, finishes):
    """An assistant message that is not completed (tool still running, or
    streaming) must not settle the loop even if it carries text."""
    job = make_job()
    session_id = fake.create_session("/repo/x", "midflight", {})
    fake.sessions[session_id]["messages"].append(
        {
            "info": {
                "id": "msg_x",
                "role": "assistant",
                "time": {"created": 1},  # no 'completed'
            },
            "parts": [{"type": "text", "text": "partial answer"}],
        }
    )
    await adapter._ensure_started()
    adapter._sessions[job.job_id] = session_id
    adapter._stall_timeout = 0.4
    with pytest.raises(WorkerProgressStalledError, match="no progress"):
        await adapter._await_completion(session_id)
    await adapter.shutdown()


async def test_failed_execution_reports_error(fake, adapter, finishes):
    fake.complete_after = 0.05
    fake.complete_mode = "error"
    job = make_job()
    await adapter.submit(job)

    await wait_for(lambda: finishes)
    _, result, error, cancelled = finishes[0]
    assert result is None
    assert cancelled is False
    assert "APIError" in error
    assert "upstream provider failed" in error
    await adapter.shutdown()


# ---------------------------------------------------------- interruption


async def test_interrupt_via_abort_produces_cancelled_finish(
    fake, adapter, finishes
):
    fake.complete_after = 0.5
    job = make_job()
    await adapter.submit(job)
    await asyncio.sleep(0.1)

    assert await adapter.cancel(job.job_id) is True
    session_id = (await adapter.status(job.job_id))["session_id"]
    assert fake.aborted_sessions == [session_id]

    await wait_for(lambda: finishes)
    _, result, error, cancelled = finishes[0]
    assert cancelled is True
    assert result is None
    assert error is None
    await adapter.shutdown()


async def test_cancel_unknown_job_returns_false(adapter):
    assert await adapter.cancel("job-unknown") is False
    await adapter.shutdown()


# ------------------------------------------------------ connection failure


async def test_submit_against_down_server_raises_unavailable(fake, adapter, finishes):
    fake.stop()
    job = make_job()
    with pytest.raises(WorkerUnavailableError):
        await adapter.submit(job)
    assert adapter.is_available() is False
    assert finishes == []
    await adapter.shutdown()


async def test_session_creation_failure_fails_submit(fake, adapter, finishes):
    fake.fail_session_creation = True
    job = make_job()
    with pytest.raises(WorkerUnavailableError, match="session creation failed"):
        await adapter.submit(job)
    assert fake.sessions == {}
    assert finishes == []
    await adapter.shutdown()


async def test_connection_loss_during_watch_fails_job(fake, adapter, finishes):
    fake.complete_after = 30.0  # keep the session unsettled
    job = make_job()
    await adapter.submit(job)
    await asyncio.sleep(0.1)

    fake.drop_on_message = True  # the "server" dies while the watcher polls

    await wait_for(lambda: finishes)
    _, result, error, cancelled = finishes[0]
    assert result is None
    assert cancelled is False
    assert "connection" in error.lower()
    # A per-job connection loss fails this job, but the worker stays
    # available for new work while the server is still healthy; availability
    # flipping to False on a dead server is covered by the down-server and
    # health-monitor tests.
    await adapter.shutdown()


async def test_auth_required_and_supplied(fake, adapter, finishes, monkeypatch):
    fake.require_auth = ("bridge", "s3cret")
    job = make_job()

    with pytest.raises(WorkerUnavailableError) as exc_info:
        await adapter.submit(job)
    assert "authentication failed" in str(exc_info.value)

    monkeypatch.setenv("OPENCODE_SERVER_USERNAME", "bridge")
    monkeypatch.setenv("OPENCODE_SERVER_PASSWORD", "s3cret")
    fake.complete_after = 0.05
    await adapter.submit(job)

    await wait_for(lambda: finishes)
    assert finishes[0][2] is None
    assert finishes[0][3] is False
    await adapter.shutdown()


# ------------------------------------------------- health and lifecycle


async def test_health_monitor_updates_availability(fake, adapter):
    assert adapter.is_available() is True
    await adapter._ensure_started()
    await asyncio.sleep(0.1)
    assert adapter.is_available() is True

    fake.health_healthy = False
    await asyncio.sleep(0.2)
    assert adapter.is_available() is False

    fake.health_healthy = True
    await asyncio.sleep(0.2)
    assert adapter.is_available() is True
    await adapter.shutdown()


async def test_health_monitor_marks_unreachable_server_unavailable():
    adapter = OpenCodeAdapter(
        "oc1", url="http://127.0.0.1:1", health_interval=0.05, timeout=0.5
    )
    await adapter._ensure_started()
    await wait_for(lambda: not adapter.is_available(), timeout=3.0)
    assert adapter.is_available() is False
    await adapter.shutdown()


async def test_shutdown_cancels_watchers_without_finish(fake, adapter, finishes):
    fake.complete_mode = "hang"
    job = make_job()
    await adapter.submit(job)
    await asyncio.sleep(0.05)

    await adapter.shutdown()
    await asyncio.sleep(0.15)
    assert finishes == []


# ------------------------------------------------- service integration


@pytest.fixture()
def oc_config(tmp_path, fake, monkeypatch):
    monkeypatch.delenv("OPENCODE_SERVER_USERNAME", raising=False)
    monkeypatch.delenv("OPENCODE_SERVER_PASSWORD", raising=False)
    path = tmp_path / "workers.yaml"
    path.write_text(
        f"""
workers:
  - worker_id: oc1
    machine: local
    adapter: opencode
    available: true
    metadata:
      opencode:
        url: {fake.url}
        poll_seconds: 0.05
        quiet_seconds: 0.2
        stall_timeout: 30
"""
    )
    return str(path)


@pytest.fixture()
async def oc_service(tmp_path, oc_config):
    service = BridgeService(str(tmp_path / "jobs.db"), oc_config)
    yield service
    await service.shutdown()


async def test_service_start_job_completes(oc_service):
    started = await oc_service.start_job("do work", "/repo/x", worker_id="oc1")
    job_id = started.job_id
    assert started.state in (JobState.ASSIGNED, JobState.RUNNING)

    status = await wait_for_terminal(oc_service, job_id)
    assert status.state is JobState.COMPLETED

    result = await oc_service.job_result(job_id)
    assert result.result is not None
    assert result.result.summary


async def test_service_cancel_while_running(oc_service, fake):
    fake.complete_after = 1.0
    started = await oc_service.start_job("long work", "/repo/x", worker_id="oc1")
    job_id = started.job_id
    await asyncio.sleep(0.1)

    cancelled = await oc_service.cancel_job(job_id)
    assert cancelled.accepted is True
    assert cancelled.state is JobState.CANCEL_REQUESTED

    final = await wait_for_terminal(oc_service, job_id, timeout=4.0)
    assert final.state is JobState.CANCELLED


async def test_restart_recovery_opencode_worker(oc_service, tmp_path, oc_config):
    """Phase 4B: a RUNNING job whose session cannot be located is NOT failed
    by the restart. It becomes recovery-pending (bounded retries, explicit
    infrastructure classification only after the budget is exhausted) and
    stays non-terminal."""
    job = oc_service.manager.create_job("doomed", "/repo/x", worker_id="oc1")
    oc_service.manager.assign_worker(job.job_id, "oc1")
    oc_service.manager.mark_running(job.job_id)

    restarted = BridgeService(str(tmp_path / "jobs.db"), oc_config)
    summary = await restarted.startup()
    assert summary["recovered"] == 0
    assert summary["pending"] == 1
    assert summary["collected"] == 0
    assert summary["reattached"] == 0

    recovered = restarted.manager.get_job(job.job_id)
    assert recovered.state is JobState.RUNNING
    assert recovered.metadata.get("recovery", {}).get("pending") is True

    # The recovery decision is recorded in the event log, not just logs.
    kinds = [e.kind for e in restarted.store.list_events(since_cursor=0)]
    assert "job.recovered_from_restart" in kinds

    await restarted.shutdown()


def test_service_rejects_opencode_without_url(tmp_path):
    cfg = tmp_path / "workers.yaml"
    cfg.write_text(
        """
workers:
  - worker_id: oc1
    machine: local
    adapter: opencode
"""
    )
    with pytest.raises(ConfigError) as exc_info:
        BridgeService(str(tmp_path / "jobs.db"), str(cfg))
    assert "metadata.opencode.url" in str(exc_info.value)


def test_load_workers_accepts_opencode_adapter(tmp_path):
    cfg = tmp_path / "workers.yaml"
    cfg.write_text(
        """
workers:
  - worker_id: oc1
    machine: local
    adapter: opencode
    metadata:
      opencode:
        url: http://127.0.0.1:9999
"""
    )
    config = load_workers(str(cfg))
    assert config.workers[0].adapter == "opencode"
    assert config.workers[0].metadata["opencode"]["url"] == "http://127.0.0.1:9999"


# ------------------------------------------------------- worktree isolation


def _run_git(repo, *args):
    result = subprocess.run(
        ["git", "-C", repo, *args], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.fixture()
def git_repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    _run_git(str(path), "init", "-b", "main")
    _run_git(str(path), "config", "user.email", "test@example.com")
    _run_git(str(path), "config", "user.name", "Test")
    (path / "README.md").write_text("# repo\n")
    _run_git(str(path), "add", ".")
    _run_git(str(path), "commit", "-m", "initial")
    return str(path)


@pytest.fixture()
def wt_adapter(fake, events, finishes, monkeypatch, tmp_path):
    monkeypatch.delenv("OPENCODE_SERVER_USERNAME", raising=False)
    monkeypatch.delenv("OPENCODE_SERVER_PASSWORD", raising=False)
    manager = WorktreeManager(worktree_root=str(tmp_path / "worktrees"))
    adapter = OpenCodeAdapter(
        "oc1",
        url=fake.url,
        timeout=1.0,
        health_interval=0.05,
        poll_seconds=0.05,
        quiet_seconds=0.2,
        stall_timeout=30.0,
        worktrees=manager,
        on_event=lambda job_id, level, msg: events.append((job_id, level, msg)),
        on_finish=lambda job_id, res, err, canc: finishes.append(
            (job_id, res, err, canc)
        ),
    )
    return adapter


async def test_adapter_runs_session_inside_worktree(
    fake, wt_adapter, finishes, git_repo
):
    job = make_job(repo=git_repo)
    await wt_adapter.submit(job)

    session = next(iter(fake.sessions.values()))
    worktree_path = session["directory"]
    assert worktree_path != git_repo
    assert os.path.isdir(worktree_path)
    assert os.path.isdir(os.path.join(worktree_path, ".git")) or os.path.isfile(
        os.path.join(worktree_path, ".git")
    )

    await wait_for(lambda: len(finishes) > 0)
    result = finishes[0][1]
    assert result is not None
    assert "worktree:" in result["summary"]
    assert worktree_path in result["summary"]

    # primary working tree untouched
    assert _run_git(git_repo, "status", "--porcelain") == ""
    await wt_adapter.shutdown()


async def test_worktree_failure_prevents_session_creation(
    fake, wt_adapter, git_repo
):
    with open(os.path.join(git_repo, "README.md"), "a") as fh:
        fh.write("dirty\n")
    job = make_job(repo=git_repo)
    with pytest.raises(WorktreeError, match="uncommitted changes"):
        await wt_adapter.submit(job)
    assert fake.sessions == {}
    assert fake.prompt_count == 0
    await wt_adapter.shutdown()


# --------------------------------------------- Phase 4B: job recovery


def _job(job_id, state=JobState.RUNNING):
    return Job(job_id=job_id, task="t", repo_path="/repo/x", state=state)


async def test_recover_jobs_collects_settled_and_reattaches_running(
    fake, adapter, finishes
):
    """Phase 4B replaces abort-on-restart: a session that settled during the
    outage is collected (result delivered), a still-running session gets its
    watcher reattached, and nothing is aborted."""
    # Settled: every assistant turn completed with text.
    sid_done = fake.create_session(
        "/repo/x", "agent-bridge job-y", {"bridge_job_id": "job-y"}
    )
    fake.sessions[sid_done]["messages"].append(
        {
            "info": {
                "id": "msg_done",
                "role": "assistant",
                "time": {"created": 1, "completed": 2},
            },
            "parts": [{"type": "text", "text": "all done"}],
        }
    )
    # Still running: no completed assistant turns.
    sid_running = fake.create_session(
        "/repo/x", "agent-bridge job-x", {"bridge_job_id": "job-x"}
    )
    # Unrelated session must not match: recovery keys on the title convention.
    fake.create_session("/repo/x", "unrelated", {"bridge_job_id": "job-z"})

    report = await adapter.recover_jobs([_job("job-x"), _job("job-y")])

    assert report.collected == ["job-y"]
    assert report.reattached == ["job-x"]
    assert report.pending == []
    assert report.cancelled == []
    assert fake.aborted_sessions == []
    # The collected job delivered its result through the normal finish path.
    assert any(jid == "job-y" for jid, *_ in finishes)
    await adapter.shutdown()


async def test_recover_jobs_unlocatable_becomes_pending(fake, adapter):
    report = await adapter.recover_jobs([_job("job-missing")])
    assert report.pending == ["job-missing"]
    assert report.resolved == {"job-missing"}
    assert "not located" in report.reasons["job-missing"]
    await adapter.shutdown()


async def test_recover_jobs_honors_cancel_requests(fake, adapter):
    sid = fake.create_session(
        "/repo/x", "agent-bridge job-c", {"bridge_job_id": "job-c"}
    )
    report = await adapter.recover_jobs(
        [_job("job-c", state=JobState.CANCEL_REQUESTED)]
    )
    assert report.cancelled == ["job-c"]
    assert sid in fake.aborted_sessions
    await adapter.shutdown()


async def test_recover_jobs_empty_is_noop(fake, adapter):
    fake.create_session("/repo/x", "agent-bridge job-x", {"bridge_job_id": "job-x"})
    report = await adapter.recover_jobs([])
    assert report.resolved == set()
    assert fake.aborted_sessions == []
    await adapter.shutdown()


async def test_service_startup_reattaches_live_session(
    oc_service, fake, tmp_path, oc_config
):
    """Phase 4B: a restart against a session that is still running reattaches
    the watcher instead of aborting it and failing the job."""
    job = oc_service.manager.create_job("orphan", "/repo/x", worker_id="oc1")
    oc_service.manager.assign_worker(job.job_id, "oc1")
    oc_service.manager.mark_running(job.job_id)

    sid = fake.create_session(
        "/repo/x", f"agent-bridge {job.job_id}", {"bridge_job_id": job.job_id}
    )

    restarted = BridgeService(str(tmp_path / "jobs.db"), oc_config)
    summary = await restarted.startup()
    assert summary["reattached"] == 1
    assert summary["recovered"] == 0
    assert sid not in fake.aborted_sessions

    recovered = restarted.manager.get_job(job.job_id)
    assert recovered.state is JobState.RUNNING
    kinds = [e.kind for e in restarted.store.list_events(since_cursor=0)]
    assert "job.reattached" in kinds
    await restarted.shutdown()


async def test_service_startup_collects_session_settled_during_outage(
    oc_service, fake, tmp_path, oc_config
):
    """A job whose worker finished while the bridge was down is collected
    into COMPLETED at startup — recoverable work is never destroyed."""
    job = oc_service.manager.create_job("settled", "/repo/x", worker_id="oc1")
    oc_service.manager.assign_worker(job.job_id, "oc1")
    oc_service.manager.mark_running(job.job_id)

    sid = fake.create_session(
        "/repo/x", f"agent-bridge {job.job_id}", {"bridge_job_id": job.job_id}
    )
    fake.sessions[sid]["messages"].append(
        {
            "info": {
                "id": "msg_done",
                "role": "assistant",
                "time": {"created": 1, "completed": 2},
            },
            "parts": [{"type": "text", "text": "finished during outage"}],
        }
    )

    restarted = BridgeService(str(tmp_path / "jobs.db"), oc_config)
    summary = await restarted.startup()
    assert summary["collected"] == 1
    assert summary["recovered"] == 0

    recovered = restarted.manager.get_job(job.job_id)
    assert recovered.state is JobState.COMPLETED
    assert recovered.result is not None
    await restarted.shutdown()


# ------------------------------------------------------- worktree config


def test_service_rejects_worktree_config_without_root(tmp_path, fake):
    cfg = tmp_path / "workers.yaml"
    cfg.write_text(
        f"""
workers:
  - worker_id: oc1
    machine: local
    adapter: opencode
    metadata:
      opencode:
        url: {fake.url}
      worktree:
        base: main
"""
    )
    with pytest.raises(ConfigError) as exc_info:
        BridgeService(str(tmp_path / "jobs.db"), str(cfg))
    assert "metadata.worktree.root" in str(exc_info.value)


def test_service_builds_worktree_manager_from_config(tmp_path, fake):
    cfg = tmp_path / "workers.yaml"
    cfg.write_text(
        f"""
workers:
  - worker_id: oc1
    machine: local
    adapter: opencode
    metadata:
      opencode:
        url: {fake.url}
      worktree:
        root: {tmp_path / "worktrees"}
        base: main
"""
    )
    service = BridgeService(str(tmp_path / "jobs.db"), str(cfg))
    adapter = service.scheduler.adapters["oc1"]
    assert adapter._worktrees is not None
    assert adapter._worktrees._base == "main"
