"""Hermetic tests for the Phase 4C thin daemon client.

Covers constructor validation, the full BridgeService-shaped operation
surface against a live in-process daemon, error translation (not_found ->
JobNotFoundError/KeyError, transport failures -> RuntimeUnavailableError),
protocol-version detection, and the guarantee that client shutdown never
cancels active jobs.
"""

import asyncio

import pytest

from agent_bridge.jobs import JobNotFoundError
from agent_bridge.models import TaskState
from agent_bridge.runtime.client import (
    DaemonClient,
    RuntimeUnavailableError,
)
from agent_bridge.runtime.daemon import RuntimeDaemon
from agent_bridge.service import OwnershipLostError

CONFIG = """
mock:
  delay_seconds: 0.05
workers:
  - worker_id: w1
    machine: local
    adapter: mock
    available: true
  - worker_id: slow
    machine: local
    adapter: mock
    available: true
"""

TOKEN = "client-test-token"


@pytest.fixture()
def config_path(tmp_path):
    path = tmp_path / "workers.yaml"
    path.write_text(CONFIG)
    return str(path)


@pytest.fixture()
async def daemon(tmp_path, config_path):
    d = RuntimeDaemon(
        db_path=str(tmp_path / "jobs.db"),
        config_path=config_path,
        port=0,
        token=TOKEN,
    )
    await d.start()
    yield d
    await d.stop()


@pytest.fixture()
async def client(daemon):
    c = DaemonClient(
        runtime_url=f"http://127.0.0.1:{daemon.bound_port}", token=TOKEN
    )
    yield c
    await c.shutdown()


def test_constructor_requires_url_and_token():
    with pytest.raises(ValueError):
        DaemonClient(runtime_url="", token=TOKEN)
    with pytest.raises(ValueError):
        DaemonClient(runtime_url="http://127.0.0.1:1", token="")
    with pytest.raises(ValueError):
        DaemonClient(runtime_url="http://127.0.0.1:1", token="   ")


async def test_runtime_unavailable_error_is_value_error():
    assert issubclass(RuntimeUnavailableError, ValueError)
    assert not issubclass(RuntimeUnavailableError, OwnershipLostError)


async def test_startup_probes_health_and_never_raises(daemon):
    client = DaemonClient(
        runtime_url=f"http://127.0.0.1:{daemon.bound_port}", token=TOKEN
    )
    info = await client.startup()
    assert info["mode"] == "daemon"
    assert info["runtime"]["ready"] is True
    await client.shutdown()
    # Unreachable daemon: startup still succeeds with a warning.
    offline = DaemonClient(runtime_url="http://127.0.0.1:1", token=TOKEN)
    info = await offline.startup()
    assert info["mode"] == "daemon"
    assert info["runtime"] is None
    assert "warning" in info
    await offline.shutdown()


async def test_operations_round_trip(client):
    workers = await client.list_workers()
    assert any(w.worker_id == "w1" for w in workers.workers)

    started = await client.start_job(task="t", repo_path="/r", worker_id="w1")
    assert started.state == "RUNNING" or started.state == "QUEUED"
    status = await client.job_status(started.job_id)
    assert status.job_id == started.job_id
    # Wait for the mock worker to settle.
    for _ in range(100):
        status = await client.job_status(started.job_id)
        if status.is_terminal:
            break
        await asyncio.sleep(0.05)
    assert status.is_terminal
    result = await client.job_result(started.job_id)
    assert result.state == "COMPLETED"

    events = await client.worker_events(since_cursor=0, limit=50)
    assert events.cursor > 0
    assert len(events.events) > 0

    batch = await client.job_status_many([started.job_id])
    assert any(s.job_id == started.job_id for s in batch.statuses)

    awaited = await client.job_await(started.job_id, timeout_seconds=1.0)
    assert awaited.status.is_terminal
    assert awaited.pending is False


async def test_task_lifecycle_over_client(client):
    project = await client.create_project(name="p1", repo_path="/r")
    task = await client.create_task(
        title="t", spec="s", repo_path="/r", project_id=project.project_id
    )
    assert task.state == TaskState.READY
    fetched = await client.get_task(task.task_id)
    assert fetched.task_id == task.task_id
    listing = await client.list_tasks(project_id=project.project_id)
    assert any(t.task_id == task.task_id for t in listing.tasks)

    submitted = await client.submit_task(task.task_id, worker_id="w1")
    assert submitted.job is not None
    assert submitted.job.job_id is not None
    for _ in range(100):
        task = await client.get_task(task.task_id)
        if task.state in (
            TaskState.AWAITING_REVIEW,
            TaskState.FAILED_ATTEMPTS,
            TaskState.CANCELLED,
        ):
            break
        await asyncio.sleep(0.05)
    # A completed job makes the task available for review; it never becomes
    # COMPLETED without an explicit review approval (Phase 4A §5.2).
    assert task.state == TaskState.AWAITING_REVIEW

    cancelled_task = await client.create_task(title="c", spec="s", repo_path="/r")
    cancelled = await client.cancel_task(cancelled_task.task_id, reason="nope")
    assert cancelled.state == TaskState.CANCELLED


async def test_unknown_job_raises_job_not_found(client):
    with pytest.raises(JobNotFoundError):
        await client.job_status("does-not-exist")


async def test_unknown_task_raises_key_error(client):
    with pytest.raises(KeyError):
        await client.get_task("does-not-exist")


async def test_unreachable_daemon_raises_runtime_unavailable():
    client = DaemonClient(runtime_url="http://127.0.0.1:1", token=TOKEN)
    with pytest.raises(RuntimeUnavailableError):
        await client.list_workers()
    await client.shutdown()


async def test_protocol_mismatch_detected(daemon):
    client = DaemonClient(
        runtime_url=f"http://127.0.0.1:{daemon.bound_port}",
        token=TOKEN,
        protocol_version=99,
    )
    try:
        with pytest.raises(RuntimeUnavailableError):
            await client.list_workers()
    finally:
        await client.shutdown()


async def test_client_shutdown_does_not_cancel_active_jobs(tmp_path, config_path):
    # A slow worker keeps a job running across client shutdown.
    daemon = RuntimeDaemon(
        db_path=str(tmp_path / "jobs.db"),
        config_path=config_path,
        port=0,
        token=TOKEN,
    )
    await daemon.start()
    client = DaemonClient(
        runtime_url=f"http://127.0.0.1:{daemon.bound_port}", token=TOKEN
    )
    try:
        # Patch the slow worker's delay via the service's scheduler config is
        # not exposed; instead use the existing mock and verify the job keeps
        # progressing on the daemon after the client disconnects.
        started = await client.start_job(task="t", repo_path="/r", worker_id="w1")
        await client.shutdown()  # client gone
        # A fresh client observes the job completing on the daemon.
        observer = DaemonClient(
            runtime_url=f"http://127.0.0.1:{daemon.bound_port}", token=TOKEN
        )
        for _ in range(100):
            status = await observer.job_status(started.job_id)
            if status.is_terminal:
                break
            await asyncio.sleep(0.05)
        assert status.is_terminal
        assert status.state == "COMPLETED"
        await observer.shutdown()
    finally:
        await daemon.stop()