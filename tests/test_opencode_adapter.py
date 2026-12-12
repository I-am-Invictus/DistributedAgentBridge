"""Tests for the OpenCode worker adapter against a mocked OpenCode API.

Covers: session creation, task submission, successful completion, failed
execution, interrupted execution, connection loss, server restart/recovery,
and session-id ↔ job-id mapping.
"""

import asyncio
import time

import pytest

from agent_bridge.adapters.base import WorkerUnavailableError
from agent_bridge.adapters.opencode import OpenCodeAdapter
from agent_bridge.config import ConfigError, load_workers
from agent_bridge.jobs import JobState
from agent_bridge.models import Job
from agent_bridge.service import BridgeService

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
        busy_grace=5.0,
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


async def test_connection_loss_during_wait_fails_job(fake, adapter, finishes):
    fake.complete_after = 0.05
    fake.drop_on_wait = True
    job = make_job()
    await adapter.submit(job)

    await wait_for(lambda: finishes)
    _, result, error, cancelled = finishes[0]
    assert result is None
    assert cancelled is False
    assert "connection" in error.lower()
    # A per-request connection drop fails this job, but the worker stays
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
    fake.wait_cap = 0.2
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
    job = oc_service.manager.create_job("doomed", "/repo/x", worker_id="oc1")
    oc_service.manager.assign_worker(job.job_id, "oc1")
    oc_service.manager.mark_running(job.job_id)

    restarted = BridgeService(str(tmp_path / "jobs.db"), oc_config)
    summary = await restarted.startup()
    assert summary["recovered"] == 1

    recovered = restarted.manager.get_job(job.job_id)
    assert recovered.state is JobState.FAILED
    assert "restart" in recovered.error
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