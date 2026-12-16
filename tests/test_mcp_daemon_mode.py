"""Hermetic tests for the Phase 4C MCP daemon-backed mode.

The MCP server runs against a thin :class:`DaemonClient` pointing at an
in-process :class:`RuntimeDaemon`. These tests verify that:

* the tool surface (names and schemas) is identical to legacy mode;
* the full tool flow works over the daemon transport;
* runtime unavailability surfaces as an explicit ToolError — never as a
  fabricated worker failure, and never as a silent in-process fallback;
* CLI mode selection is deterministic and fail-closed.
"""

import asyncio

import pytest
from mcp.server.mcpserver.exceptions import ToolError

import agent_bridge.models
from agent_bridge.__main__ import MODE_DAEMON, MODE_LEGACY, _resolve_mode, main
from agent_bridge.models import JobState, TaskState
from agent_bridge.runtime.client import DaemonClient
from agent_bridge.runtime.daemon import RuntimeDaemon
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
"""

TOKEN = "mcp-daemon-mode-token"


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
async def daemon_server(daemon):
    client = DaemonClient(
        runtime_url=f"http://127.0.0.1:{daemon.bound_port}", token=TOKEN
    )
    server = create_server(client)
    yield server
    await client.shutdown()


@pytest.fixture()
async def legacy_server(tmp_path, config_path):
    svc = BridgeService(str(tmp_path / "jobs.db"), config_path)
    yield create_server(svc)
    await svc.shutdown()


async def call(server, tool_name, **arguments):
    result = await server.call_tool(tool_name, arguments)
    return result.structured_content


async def wait_for_terminal(server, job_id, timeout=3.0):
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        status = await call(server, "worker_status", job_id=job_id)
        if status["is_terminal"]:
            return status
        await asyncio.sleep(0.05)
    raise AssertionError(f"job {job_id} did not reach a terminal state")


async def test_tool_surface_identical_to_legacy(daemon_server, legacy_server):
    daemon_tools = {t.name: t for t in await daemon_server.list_tools()}
    legacy_tools = {t.name: t for t in await legacy_server.list_tools()}
    assert set(daemon_tools) == set(legacy_tools)
    for name in daemon_tools:
        assert daemon_tools[name].input_schema == legacy_tools[name].input_schema
        assert daemon_tools[name].description == legacy_tools[name].description


async def test_worker_tools_over_daemon(daemon_server):
    workers = await call(daemon_server, "worker_list")
    assert any(w["worker_id"] == "w1" for w in workers["workers"])

    started = await call(
        daemon_server, "worker_start", task="t", repo_path="/r", worker_id="w1"
    )
    assert started["state"] in (JobState.RUNNING.value, JobState.QUEUED.value)
    status = await wait_for_terminal(daemon_server, started["job_id"])
    assert status["state"] == JobState.COMPLETED.value

    result = await call(daemon_server, "worker_result", job_id=started["job_id"])
    assert result["state"] == JobState.COMPLETED.value
    assert result["result"]["summary"]

    batch = await call(
        daemon_server, "worker_status_many", job_ids=[started["job_id"]]
    )
    assert batch["statuses"][0]["job_id"] == started["job_id"]

    awaited = await call(
        daemon_server, "worker_await", job_id=started["job_id"], timeout_seconds=1.0
    )
    assert awaited["pending"] is False

    events = await call(daemon_server, "worker_events", since_cursor=0, limit=50)
    assert events["cursor"] > 0


async def test_unknown_job_tool_error(daemon_server):
    with pytest.raises(ToolError, match="unknown job"):
        await call(daemon_server, "worker_status", job_id="job-nope")
    with pytest.raises(ToolError, match="unknown job"):
        await call(daemon_server, "worker_result", job_id="job-nope")
    with pytest.raises(ToolError, match="unknown job"):
        await call(daemon_server, "worker_cancel", job_id="job-nope")


async def test_task_tools_over_daemon(daemon_server):
    project = await call(
        daemon_server, "project_create", name="p1", repo_path="/r"
    )
    task = await call(
        daemon_server,
        "task_create",
        title="t",
        spec="s",
        repo_path="/r",
        project_id=project["project_id"],
    )
    assert task["state"] == TaskState.READY.value

    listing = await call(daemon_server, "task_list", project_id=project["project_id"])
    assert listing["count"] == 1

    fetched = await call(daemon_server, "task_get", task_id=task["task_id"])
    assert fetched["task_id"] == task["task_id"]

    submitted = await call(
        daemon_server, "task_submit", task_id=task["task_id"], worker_id="w1"
    )
    assert submitted["job"]["job_id"]

    for _ in range(100):
        task = await call(daemon_server, "task_get", task_id=task["task_id"])
        if task["state"] in (
            TaskState.AWAITING_REVIEW.value,
            TaskState.FAILED_ATTEMPTS.value,
            TaskState.CANCELLED.value,
        ):
            break
        await asyncio.sleep(0.05)
    assert task["state"] == TaskState.AWAITING_REVIEW.value

    # AWAITING_REVIEW is not terminal: cancelling it is a valid transition.
    cancelled = await call(daemon_server, "task_cancel", task_id=task["task_id"])
    assert cancelled["state"] == TaskState.CANCELLED.value
    # A terminal task is returned unchanged.
    again = await call(daemon_server, "task_cancel", task_id=task["task_id"])
    assert again["state"] == TaskState.CANCELLED.value


async def test_unknown_task_tool_error(daemon_server):
    with pytest.raises(ToolError, match="unknown task"):
        await call(daemon_server, "task_get", task_id="task-nope")
    with pytest.raises(ToolError, match="unknown task"):
        await call(daemon_server, "task_cancel", task_id="task-nope")


async def test_project_set_mode_over_daemon(daemon_server):
    project = await call(
        daemon_server, "project_create", name="p1", repo_path="/r"
    )
    updated = await call(
        daemon_server,
        "project_set_mode",
        project_id=project["project_id"],
        mode="hierarchical",
    )
    assert updated["metadata"]["orchestration_mode"] == "hierarchical"
    # An unknown project surfaces as a clean ToolError (the daemon's not_found
    # translates back to a KeyError the handler converts).
    with pytest.raises(ToolError, match="unknown project"):
        await call(
            daemon_server,
            "project_set_mode",
            project_id="proj-nope",
            mode="direct",
        )


async def test_bridge_metrics_over_daemon(daemon_server):
    metrics = await call(daemon_server, "bridge_metrics")
    assert isinstance(metrics, dict)
    for counter in ("tasks.completed", "worker.attempts", "events.total"):
        assert counter in metrics
        assert isinstance(metrics[counter], int)


async def test_principal_and_cost_tools_over_daemon(daemon_server):
    """The full Phase 4E flow over the daemon transport: packet export ->
    response submission -> duplicate/stale rejection -> status -> cost
    controls. Verifies the client's response models and the daemon's error
    translation in one pass."""
    project = await call(
        daemon_server, "project_create", name="p1", repo_path="/r"
    )
    project_id = project["project_id"]

    # Nothing pending at first.
    pending = await call(daemon_server, "principal_pending")
    assert pending["count"] == 0
    assert pending["packets"] == []

    # Export a milestone_plan packet.
    exported = await call(
        daemon_server,
        "principal_export",
        kind="milestone_plan",
        project_id=project_id,
        objective="Approve the plan.",
        decision_requested="Approve or amend.",
    )
    assert exported["kind"] == "milestone_plan"
    assert exported["fingerprint"]
    assert "## Required response JSON" in exported["markdown"]
    assert exported["omitted"] is False

    # The packet is now pending.
    pending = await call(daemon_server, "principal_pending", project_id=project_id)
    assert pending["count"] == 1
    assert pending["packets"][0]["packet_id"] == exported["packet_id"]

    # Submit a valid response (structured dict).
    submitted = await call(
        daemon_server,
        "principal_submit",
        packet_id=exported["packet_id"],
        response={
            "packet_id": exported["packet_id"],
            "fingerprint": exported["fingerprint"],
            "rationale": "Coherent and bounded.",
            "milestone_plans": [
                {
                    "milestone_title": "M1",
                    "acceptance_criteria": ["criterion"],
                    "tasks": [],
                }
            ],
        },
    )
    assert submitted["accepted"] is True
    assert submitted["response_id"]
    assert "authenticated V2" in submitted["failures"][0]["reason"]

    # A duplicate submission is a clean boundary rejection.
    duplicate = await call(
        daemon_server,
        "principal_submit",
        packet_id=exported["packet_id"],
        response={
            "packet_id": exported["packet_id"],
            "fingerprint": exported["fingerprint"],
        },
    )
    assert duplicate["accepted"] is False
    assert duplicate["reason"].startswith("duplicate response")
    assert duplicate["response_id"] == submitted["response_id"]

    # Status shows the answered packet and its accepted response.
    status = await call(
        daemon_server, "principal_status", packet_id=exported["packet_id"]
    )
    assert status["packet"]["status"] == "answered"
    assert status["response"]["validation"] == "accepted"

    # Unknown packet -> clean ToolError.
    with pytest.raises(ToolError, match="unknown principal packet"):
        await call(daemon_server, "principal_status", packet_id="pkt-nope")

    # Cost controls: defaults are safe, overrides validate and merge.
    cost = await call(daemon_server, "cost_status")
    assert cost["policy"]["profile"] == "economy_hybrid"
    assert cost["policy"]["external_inference_enabled"] is False
    assert cost["remaining"]["invocations"] == 0

    policy = await call(
        daemon_server,
        "cost_policy_set",
        key="budget.escalations_per_period",
        value="5",
    )
    assert policy["budget"]["escalations_per_period"] == 5
    assert policy["overrides"]["budget.escalations_per_period"] == "5"

    # An unknown key is rejected cleanly.
    with pytest.raises(ToolError, match="unknown cost-policy override key"):
        await call(daemon_server, "cost_policy_set", key="bogus", value="1")

    # A contradictory override is rejected and never takes effect:
    # economy_hybrid + external enabled is allowed, but local_only with
    # external enabled is a contradiction.
    await call(
        daemon_server,
        "cost_policy_set",
        key="external_inference_enabled",
        value="true",
    )
    with pytest.raises(ToolError, match="contradictory"):
        await call(
            daemon_server, "cost_policy_set", key="profile", value="local_only"
        )
    cost = await call(daemon_server, "cost_status")
    assert cost["policy"]["profile"] == "economy_hybrid"


async def test_phase4f2_visibility_and_integration_tools_over_daemon(
    daemon, daemon_server
):
    """The Phase 4F.2 surface over the daemon transport: project discovery,
    the closed metadata key set, escalation/integration visibility, and the
    integration tool's error translation (gate refusals arrive as ToolError
    from the daemon's conflict/invalid-request mapping)."""
    # project_create + project_list round trip.
    project = await call(
        daemon_server, "project_create", name="p4f2", repo_path="/r"
    )
    project_id = project["project_id"]
    listing = await call(daemon_server, "project_list")
    assert listing["count"] == 1
    assert listing["projects"][0]["project_id"] == project_id

    # Metadata opt-in + verification command, visible in the listing.
    updated = await call(
        daemon_server,
        "project_update_metadata",
        project_id=project_id,
        autonomous_integration=True,
        verification_command="make test",
    )
    assert updated["metadata"]["autonomous_integration"] is True
    assert updated["metadata"]["verification_command"] == "make test"
    listing = await call(daemon_server, "project_list")
    assert listing["projects"][0]["metadata"]["autonomous_integration"] is True

    # The closed key set is enforced daemon-side.
    with pytest.raises(ToolError):
        await call(
            daemon_server,
            "project_update_metadata",
            project_id=project_id,
            autonomous_integration="not-a-bool-coercible",
        )

    # Escalation and integration visibility start empty.
    assert await call(daemon_server, "escalation_list") == {
        "escalations": [],
        "count": 0,
    }
    assert await call(daemon_server, "integration_list") == {
        "integrations": [],
        "count": 0,
    }

    # A durable request row inserted daemon-side is visible through the
    # read surface (the client validates the response contract).
    task = daemon.service.tasks.create_task(
        title="t", spec="s", repo_path="/r", project_id=project_id
    )
    daemon.service.task_store.insert_integration(
        agent_bridge.models.Integration(
            integration_id="int-daemon00001",
            task_id=task.task_id,
            status="requested",
            decided_by="operator",
        )
    )
    listing = await call(daemon_server, "integration_list")
    assert listing["count"] == 1
    assert listing["integrations"][0]["integration_id"] == "int-daemon00001"

    # task_integrate gate refusals translate to ToolError over the RPC.
    with pytest.raises(ToolError):
        await call(daemon_server, "task_integrate", task_id="task-nonexistent")


async def test_runtime_unavailable_is_explicit_not_fabricated(tmp_path, config_path):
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
    server = create_server(client)
    try:
        await call(server, "worker_list")  # sanity: works
    finally:
        await daemon.stop()
    # Daemon gone: tools must report runtime unavailability explicitly.
    with pytest.raises(ToolError) as exc_info:
        await call(server, "worker_list")
    assert "runtime" in str(exc_info.value).lower()
    # And it must NOT be a fabricated worker failure or an in-process job.
    with pytest.raises(ToolError):
        await call(
            server, "worker_start", task="t", repo_path="/r", worker_id="w1"
        )
    await client.shutdown()


async def test_no_in_process_fallback_when_daemon_unreachable(monkeypatch):
    """Daemon mode never silently falls back to in-process scheduling."""
    monkeypatch.delenv("AGENT_BRIDGE_RUNTIME_URL", raising=False)
    monkeypatch.setenv("AGENT_BRIDGE_RUNTIME_TOKEN", TOKEN)
    # Missing URL in daemon mode: fail closed at startup instead of
    # silently starting an in-process scheduler.
    assert main(["--mode", "daemon"]) == 1


def test_resolve_mode_defaults_and_env(monkeypatch):
    monkeypatch.delenv("AGENT_BRIDGE_RUNTIME_MODE", raising=False)
    assert _resolve_mode(None) == MODE_LEGACY
    assert _resolve_mode("daemon") == MODE_DAEMON
    assert _resolve_mode("LEGACY") == MODE_LEGACY
    monkeypatch.setenv("AGENT_BRIDGE_RUNTIME_MODE", "daemon")
    assert _resolve_mode(None) == MODE_DAEMON
    with pytest.raises(ValueError):
        _resolve_mode("quantum")


def test_cli_rejects_unknown_mode():
    # argparse rejects invalid choices before _resolve_mode sees them.
    with pytest.raises(SystemExit):
        main(["--mode", "bogus"])


def test_cli_daemon_mode_requires_url(monkeypatch, capsys):
    monkeypatch.delenv("AGENT_BRIDGE_RUNTIME_URL", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_RUNTIME_TOKEN", raising=False)
    assert main(["--mode", "daemon"]) == 1
    assert "runtime-url" in capsys.readouterr().err


def test_cli_daemon_mode_requires_token(monkeypatch, capsys):
    monkeypatch.setenv("AGENT_BRIDGE_RUNTIME_URL", "http://127.0.0.1:1")
    monkeypatch.delenv("AGENT_BRIDGE_RUNTIME_TOKEN", raising=False)
    assert main(["--mode", "daemon"]) == 1
    assert "TOKEN" in capsys.readouterr().err


def test_cli_daemon_mode_accepts_env(monkeypatch):
    monkeypatch.setenv("AGENT_BRIDGE_RUNTIME_MODE", "daemon")
    monkeypatch.setenv("AGENT_BRIDGE_RUNTIME_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("AGENT_BRIDGE_RUNTIME_TOKEN", TOKEN)
    # The server would now block on stdio; we only assert configuration
    # validation passed by monkeypatching run() to a no-op.
    import agent_bridge.__main__ as mod

    called = {}

    class _FakeServer:
        def run(self, transport):
            called["transport"] = transport

    monkeypatch.setattr(mod, "create_server", lambda client: _FakeServer())
    assert main([]) == 0
    assert called["transport"] == "stdio"
