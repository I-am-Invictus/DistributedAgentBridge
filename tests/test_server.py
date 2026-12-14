import asyncio
import json
import os
import subprocess
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from agent_bridge.models import JobState, WorktreeInfo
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


async def call(server, tool_name, **arguments):
    result = await server.call_tool(tool_name, arguments)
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
    names = {t.name for t in tools}
    # The original five direct-orchestration tools are unchanged.
    assert {
        "worker_list",
        "worker_start",
        "worker_status",
        "worker_result",
        "worker_cancel",
    } <= names
    # Phase 4B additions: batched status, bounded await, event deltas, and
    # the durable task layer (project/task creation included so the task
    # layer is reachable through MCP at all).
    assert {
        "worker_status_many",
        "worker_await",
        "worker_events",
        "project_create",
        "task_create",
        "task_list",
        "task_get",
        "task_submit",
        "task_cancel",
    } <= names
    # Phase 4D additions: orchestration-mode control and cost-first telemetry.
    assert {
        "project_set_mode",
        "bridge_metrics",
    } <= names
    # Phase 4E additions: the principal-engineer interface and the
    # cost-first controls.
    assert {
        "principal_pending",
        "principal_export",
        "principal_submit",
        "principal_status",
        "cost_status",
        "cost_policy_set",
    } <= names
    # Phase 4F.2 additions: operator visibility and the safe integration
    # execution path (the surface completes at 27 tools/operations).
    assert {
        "project_list",
        "project_update_metadata",
        "escalation_list",
        "integration_list",
        "task_integrate",
    } <= names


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

# ------------------------------------------------- worktree info + lease guard


def _dead_pid() -> int:
    """A pid that is (almost certainly) reaped and dead."""
    proc = subprocess.Popen(["true"])
    proc.wait()
    return proc.pid


async def test_status_and_result_carry_worktree_info(tmp_path):
    config_path = tmp_path / "workers.yaml"
    config_path.write_text(CONFIG)
    svc = BridgeService(str(tmp_path / "jobs.db"), str(config_path))
    try:
        job = svc.manager.create_job("t", "/r", worker_id="w1")
        status = await svc.job_status(job.job_id)
        assert status.worktree is None

        svc._store.insert_worktree(
            WorktreeInfo(
                job_id=job.job_id,
                repo_path="/r",
                branch="agent-bridge/job-x",
                path="/wt/job-x",
                base="abc1234",
            )
        )
        status = await svc.job_status(job.job_id)
        assert status.worktree is not None
        assert status.worktree.path == "/wt/job-x"
        assert status.worktree.branch == "agent-bridge/job-x"
        assert status.worktree.base == "abc1234"

        result = await svc.job_result(job.job_id)
        assert result.worktree is not None
        assert result.worktree.job_id == job.job_id
        assert result.worktree.repo_path == "/r"
    finally:
        await svc.shutdown()


async def test_startup_skipped_while_foreign_bridge_alive(tmp_path):
    config_path = tmp_path / "workers.yaml"
    config_path.write_text(CONFIG)
    db_path = str(tmp_path / "jobs.db")

    owner = BridgeService(db_path, str(config_path))
    try:
        job = owner.manager.create_job("t", "/r", worker_id="w1")
        owner.manager.assign_worker(job.job_id, "w1")
        owner.manager.mark_running(job.job_id)

        # A *different live process* (this test's parent) owns the lease.
        foreign = os.getppid()
        Path(owner.lease_path).write_text(json.dumps({"pid": foreign}))

        restarted = BridgeService(db_path, str(config_path))
        try:
            summary = await restarted.startup()
            assert summary["reconciled"] == 0
            assert summary["recovered"] == 0
            assert summary["dispatched"] == 0
            assert "skipped" in summary
            # The owner's active job must not be failed or re-dispatched.
            assert restarted.manager.get_job(job.job_id).state is JobState.RUNNING
        finally:
            # A non-owner shutdown must not remove the owner's lease.
            await restarted.shutdown()
        assert json.loads(Path(owner.lease_path).read_text())["pid"] == foreign
    finally:
        await owner.shutdown()


async def test_startup_takes_over_when_lease_owner_dead(tmp_path):
    config_path = tmp_path / "workers.yaml"
    config_path.write_text(CONFIG)
    db_path = str(tmp_path / "jobs.db")

    svc = BridgeService(db_path, str(config_path))
    job = svc.manager.create_job("t", "/r", worker_id="w1")
    svc.manager.assign_worker(job.job_id, "w1")
    svc.manager.mark_running(job.job_id)

    Path(svc.lease_path).write_text(json.dumps({"pid": _dead_pid()}))

    summary = await svc.startup()
    assert "skipped" not in summary
    assert summary["recovered"] == 1
    recovered = svc.manager.get_job(job.job_id)
    assert recovered.state is JobState.FAILED
    assert "restart" in recovered.error
    # The lease was taken over by this process...
    assert json.loads(Path(svc.lease_path).read_text())["pid"] == os.getpid()

    await svc.shutdown()
    # ...and released on shutdown.
    assert not Path(svc.lease_path).exists()


# ------------------------------------------------- Phase 4B: new MCP tools


async def test_worker_status_many(server):
    first = await call(server, "worker_start", task="a", repo_path="/r", worker_id="w1")
    second = await call(server, "worker_start", task="b", repo_path="/r", worker_id="w1")
    content = await call(
        server,
        "worker_status_many",
        job_ids=[first["job_id"], second["job_id"], "job-nope"],
    )
    assert {s["job_id"] for s in content["statuses"]} == {
        first["job_id"],
        second["job_id"],
    }
    assert content["missing"] == ["job-nope"]


async def test_worker_await_reaches_terminal(server):
    started = await call(server, "worker_start", task="t", repo_path="/r", worker_id="w1")
    content = await call(
        server, "worker_await", job_id=started["job_id"], timeout_seconds=3.0
    )
    assert content["pending"] is False
    assert content["status"]["state"] == JobState.COMPLETED.value


async def test_worker_await_times_out_while_queued(server):
    # w2 is unavailable: the job stays QUEUED and the wait must time out.
    started = await call(server, "worker_start", task="t", repo_path="/r", worker_id="w2")
    content = await call(
        server, "worker_await", job_id=started["job_id"], timeout_seconds=0.4
    )
    assert content["pending"] is True
    assert content["status"]["state"] == JobState.QUEUED.value


async def test_worker_events_cursor_pagination(server):
    started = await call(server, "worker_start", task="t", repo_path="/r", worker_id="w1")
    first = await call(server, "worker_events", since_cursor=0, limit=1000)
    assert first["events"], "expected events for a started job"
    kinds = {e["kind"] for e in first["events"]}
    assert "job.created" in kinds
    cursor = first["cursor"]
    assert cursor > 0
    # Re-reading from the cursor yields no duplicates of already-seen events.
    second = await call(server, "worker_events", since_cursor=cursor, limit=1000)
    seen = {e["id"] for e in first["events"]}
    assert all(e["id"] not in seen for e in second["events"])


async def test_task_lifecycle_via_mcp(server):
    project = await call(server, "project_create", name="P", repo_path="/repo/x")
    task = await call(
        server,
        "task_create",
        title="do the thing",
        spec="implement it",
        repo_path="/repo/x",
        project_id=project["project_id"],
    )
    assert task["state"] == "READY"

    listed = await call(server, "task_list", project_id=project["project_id"])
    assert listed["count"] == 1
    fetched = await call(server, "task_get", task_id=task["task_id"])
    assert fetched["task_id"] == task["task_id"]

    submitted = await call(
        server, "task_submit", task_id=task["task_id"], worker_id="w1"
    )
    assert submitted["job"]["state"] in ("ASSIGNED", "RUNNING", "COMPLETED")
    assert submitted["attempt"]["attempt_no"] == 1

    awaited = await call(
        server,
        "worker_await",
        job_id=submitted["job"]["job_id"],
        timeout_seconds=3.0,
    )
    assert awaited["status"]["state"] == JobState.COMPLETED.value

    # A finished job makes implementation available for review; it never
    # silently completes the task. The task transition happens in the finish
    # callback, so allow a brief settling window.
    after = None
    for _ in range(40):
        after = await call(server, "task_get", task_id=task["task_id"])
        if after["state"] not in ("QUEUED", "RUNNING"):
            break
        await asyncio.sleep(0.05)
    assert after["state"] == "AWAITING_REVIEW"

    events = await call(server, "worker_events", since_cursor=0, limit=1000)
    kinds = {e["kind"] for e in events["events"]}
    assert "task.created" in kinds
    assert "task.review_requested" in kinds


async def test_task_submit_unknown_task_raises(server):
    with pytest.raises(ToolError, match="unknown task"):
        await call(server, "task_submit", task_id="task-nope")


async def test_task_cancel_queued_task(server):
    task = await call(
        server, "task_create", title="t", spec="s", repo_path="/r"
    )
    submitted = await call(
        server, "task_submit", task_id=task["task_id"], worker_id="w2"
    )
    # w2 unavailable -> job stays QUEUED; cancelling the task cancels the job.
    assert submitted["job"]["state"] == JobState.QUEUED.value
    cancelled = await call(server, "task_cancel", task_id=task["task_id"])
    assert cancelled["state"] == "CANCELLED"
    job_status = await call(server, "worker_status", job_id=submitted["job"]["job_id"])
    assert job_status["state"] == JobState.CANCELLED.value


async def test_task_create_with_dependency_not_ready(server):
    first = await call(
        server, "task_create", title="a", spec="sa", repo_path="/r"
    )
    second = await call(
        server,
        "task_create",
        title="b",
        spec="sb",
        repo_path="/r",
        depends_on=[first["task_id"]],
    )
    assert second["state"] == "PENDING_DEPS"


async def test_project_set_mode_via_mcp(server):
    project = await call(server, "project_create", name="P", repo_path="/repo/x")
    updated = await call(
        server,
        "project_set_mode",
        project_id=project["project_id"],
        mode="hierarchical",
    )
    assert updated["metadata"]["orchestration_mode"] == "hierarchical"


async def test_project_set_mode_invalid_mode_raises(server):
    project = await call(server, "project_create", name="P", repo_path="/repo/x")
    with pytest.raises(ToolError, match="unknown orchestration mode"):
        await call(
            server,
            "project_set_mode",
            project_id=project["project_id"],
            mode="telepathic",
        )


async def test_project_set_mode_unknown_project_raises(server):
    with pytest.raises(ToolError, match="unknown project"):
        await call(
            server, "project_set_mode", project_id="proj-nope", mode="direct"
        )


async def test_bridge_metrics_via_mcp(server):
    metrics = await call(server, "bridge_metrics")
    # A plain counter mapping. Derived counters are always present (value 0 on
    # a fresh database); every value is an int.
    assert isinstance(metrics, dict)
    for counter in ("tasks.completed", "worker.attempts", "events.total"):
        assert counter in metrics
        assert isinstance(metrics[counter], int)
        assert metrics[counter] >= 0


async def test_build_manager_dispatcher_factory(service):
    """The service factory wires a working dispatcher to the task layer."""
    from agent_bridge.manager.dispatcher import ManagerDispatcher

    from manager_stub import ScriptedManagerAdapter

    disp = service.build_manager_dispatcher(ScriptedManagerAdapter())
    assert isinstance(disp, ManagerDispatcher)
    # An empty database has no hierarchical project: one poll consumes nothing
    # and invokes no manager (deterministic, inference-free).
    outcome = await disp.poll_once()
    assert outcome.consumed_without_invocation is True
