import asyncio

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from agent_bridge.models import JobState
from agent_bridge.server import create_server
from agent_bridge.service import BridgeService

CONFIG = """
mock:
  delay_seconds: 0.05
workers:
  - worker_id: w1
    machine: local
    adapter: mock
    available: true
  - worker_id: w2
    machine: local
    adapter: mock
    available: false
"""


@pytest.fixture()
async def service(tmp_path):
    config_path = tmp_path / "workers.yaml"
    config_path.write_text(CONFIG)
    svc = BridgeService(str(tmp_path / "jobs.db"), str(config_path))
    yield svc
    await svc.shutdown()


@pytest.fixture()
async def server(service):
    return create_server(service)


async def call(server, name, **arguments):
    result = await server.call_tool(name, arguments)
    return result.structured_content


async def wait_for_terminal(server, job_id, timeout=2.0):
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        status = await call(server, "worker_status", job_id=job_id)
        if status["is_terminal"]:
            return status
        await asyncio.sleep(0.05)
    raise AssertionError(f"job {job_id} did not reach a terminal state")


async def test_tools_registered(server):
    tools = await server.list_tools()
    assert {t.name for t in tools} == {
        "worker_list",
        "worker_start",
        "worker_status",
        "worker_result",
        "worker_cancel",
    }


async def test_worker_list(server):
    content = await call(server, "worker_list")
    assert content["count"] == 2
    by_id = {w["worker_id"]: w for w in content["workers"]}
    assert by_id["w1"]["available"] is True
    assert by_id["w1"]["message"] == "ready"
    assert by_id["w2"]["available"] is False


async def test_start_status_result_flow(server):
    started = await call(server, "worker_start", task="t", repo_path="/r", worker_id="w1")
    job_id = started["job_id"]
    assert started["state"] in (JobState.ASSIGNED.value, JobState.RUNNING.value)

    status = await call(server, "worker_status", job_id=job_id)
    assert status["job_id"] == job_id
    assert status["worker_id"] == "w1"
    assert status["task"] == "t"

    status = await wait_for_terminal(server, job_id)
    assert status["state"] == JobState.COMPLETED.value

    result = await call(server, "worker_result", job_id=job_id)
    assert result["state"] == JobState.COMPLETED.value
    assert result["result"]["summary"]


async def test_start_with_metadata_override(server):
    started = await call(
        server,
        "worker_start",
        task="t",
        repo_path="/r",
        worker_id="w1",
        metadata={"mock": {"delay_seconds": 0.01, "fail": True, "error": "boom"}},
    )
    status = await wait_for_terminal(server, started["job_id"])
    assert status["state"] == JobState.FAILED.value
    assert "boom" in status["error"]


async def test_start_unavailable_worker_stays_queued(server):
    started = await call(server, "worker_start", task="t", repo_path="/r", worker_id="w2")
    assert started["state"] == JobState.QUEUED.value


async def test_start_unknown_worker_raises(server):
    with pytest.raises(ToolError):
        await call(server, "worker_start", task="t", repo_path="/r", worker_id="ghost")


async def test_start_empty_task_raises(server):
    with pytest.raises(ToolError):
        await call(server, "worker_start", task="   ", repo_path="/r")


async def test_status_unknown_job_raises(server):
    with pytest.raises(ToolError):
        await call(server, "worker_status", job_id="job-nope")


async def test_result_unknown_job_raises(server):
    with pytest.raises(ToolError):
        await call(server, "worker_result", job_id="job-nope")


async def test_cancel_queued_job(server):
    started = await call(server, "worker_start", task="t", repo_path="/r", worker_id="w2")
    job_id = started["job_id"]
    cancelled = await call(server, "worker_cancel", job_id=job_id)
    assert cancelled["accepted"] is True
    assert cancelled["state"] == JobState.CANCELLED.value


async def test_cancel_unknown_job_raises(server):
    with pytest.raises(ToolError):
        await call(server, "worker_cancel", job_id="job-nope")


async def test_restart_recovers_and_redispatches(tmp_path):
    config_path = tmp_path / "workers.yaml"
    config_path.write_text(CONFIG)
    db_path = str(tmp_path / "jobs.db")

    first = BridgeService(db_path, str(config_path))
    job = first.manager.create_job("t", "/r", worker_id="w1")
    first.manager.assign_worker(job.job_id, "w1")
    await first.shutdown()

    second = BridgeService(db_path, str(config_path))
    summary = await second.startup()
    assert summary["recovered"] == 1
    assert summary["dispatched"] == 1
    assert second.manager.get_job(job.job_id).state is JobState.RUNNING
    await second.shutdown()