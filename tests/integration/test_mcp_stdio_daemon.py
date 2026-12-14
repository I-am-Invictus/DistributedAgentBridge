"""Process-level integration tests: a daemon-backed MCP server subprocess.

The MCP server runs as a real subprocess speaking MCP over stdio against the
runtime daemon subprocess. These tests verify the Phase 4C value proposition
at process level:

* tools work end-to-end through the thin client;
* runtime unavailability is reported explicitly — never a fabricated worker
  failure, never a silent in-process fallback;
* the MCP client's lifetime is decoupled from job execution: closing the MCP
  server does not cancel or orphan active jobs — the daemon carries them to
  completion.
"""

import time

import pytest

from conftest import DaemonProcess, McpBridge

MOCK_CONFIG = """
mock:
  delay_seconds: 0.05
workers:
  - worker_id: w1
    machine: local
    adapter: mock
    available: true
"""

SLOW_CONFIG = """
mock:
  delay_seconds: 5.0
workers:
  - worker_id: w1
    machine: local
    adapter: mock
    available: true
"""


async def test_tools_work_end_to_end_over_stdio(tmp_path):
    daemon = DaemonProcess(tmp_path)
    daemon.write_config(MOCK_CONFIG)
    daemon.start()
    daemon.wait_ready()
    try:
        async with McpBridge(daemon.port) as bridge:
            workers = await bridge.tool("worker_list")
            assert any(w["worker_id"] == "w1" for w in workers["workers"])

            started = await bridge.tool(
                "worker_start", task="t", repo_path="/r", worker_id="w1"
            )
            status = await bridge.wait_terminal(started["job_id"])
            assert status["state"] == "COMPLETED"

            result = await bridge.tool("worker_result", job_id=started["job_id"])
            assert result["state"] == "COMPLETED"
            assert result["result"]["summary"]
    finally:
        if daemon.running:
            daemon.terminate()


async def test_runtime_unavailable_is_explicit_over_stdio(tmp_path):
    daemon = DaemonProcess(tmp_path)
    daemon.write_config(MOCK_CONFIG)
    daemon.start()
    daemon.wait_ready()
    try:
        async with McpBridge(daemon.port) as bridge:
            # Sanity: the tool works while the daemon is live.
            await bridge.tool("worker_list")
        # Crash the daemon (SIGKILL: no graceful shutdown, lease stays).
        daemon.kill()
        # A fresh MCP session against the dead daemon must report runtime
        # unavailability explicitly — not a fabricated worker failure.
        async with McpBridge(daemon.port) as bridge:
            with pytest.raises(RuntimeError, match="runtime"):
                await bridge.tool("worker_list")
            with pytest.raises(RuntimeError, match="runtime"):
                await bridge.tool(
                    "worker_start", task="t", repo_path="/r", worker_id="w1"
                )
    finally:
        if daemon.running:
            daemon.terminate()


async def test_mcp_client_exit_does_not_cancel_jobs(tmp_path):
    """The core Phase 4C guarantee: the MCP server's lifetime is decoupled
    from job execution. A job started through MCP keeps running — and
    completes — after the MCP server process is gone."""
    daemon = DaemonProcess(tmp_path)
    daemon.write_config(SLOW_CONFIG)  # 5 s job: still running at client exit
    daemon.start()
    daemon.wait_ready()
    try:
        async with McpBridge(daemon.port) as bridge:
            started = await bridge.tool(
                "worker_start", task="long", repo_path="/r", worker_id="w1"
            )
            job_id = started["job_id"]
            status = await bridge.tool("worker_status", job_id=job_id)
            assert status["state"] == "RUNNING"
        # MCP server process has now exited; the job belongs to the daemon.

        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            _, payload = daemon.rpc("worker_status", {"job_id": job_id})
            if payload["result"]["is_terminal"]:
                break
            time.sleep(0.2)
        else:
            pytest.fail("job did not complete after MCP client exit")
        assert payload["result"]["state"] == "COMPLETED"

        # The daemon is still healthy and serving after the client exit.
        status, health = daemon.rpc("worker_list")
        assert status == 200 and health["ok"] is True
    finally:
        if daemon.running:
            daemon.terminate()


async def test_daemon_restart_restores_tools(tmp_path):
    """After a daemon crash and restart (lease taken over from the dead
    pid), the MCP tools work again against the same database."""
    daemon = DaemonProcess(tmp_path)
    daemon.write_config(MOCK_CONFIG)
    daemon.start()
    daemon.wait_ready()
    try:
        async with McpBridge(daemon.port) as bridge:
            await bridge.tool("worker_list")
        daemon.kill()

        # Restart on the same db and port; the dead pid's lease is taken over.
        restarted = DaemonProcess(tmp_path)
        restarted.port = daemon.port
        restarted.start()
        restarted.wait_ready()
        try:
            async with McpBridge(restarted.port) as bridge:
                workers = await bridge.tool("worker_list")
                assert any(w["worker_id"] == "w1" for w in workers["workers"])
                started = await bridge.tool(
                    "worker_start", task="t", repo_path="/r", worker_id="w1"
                )
                status = await bridge.wait_terminal(started["job_id"])
                assert status["state"] == "COMPLETED"
        finally:
            if restarted.running:
                restarted.terminate()
    finally:
        if daemon.running:
            daemon.terminate()