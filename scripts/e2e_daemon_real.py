#!/usr/bin/env python
"""Real end-to-end verification of the Phase 4C persistent runtime daemon.

Drives the bridge through its actual MCP stdio interface against the
*dedicated* OpenCode worker server and Qwen4 inference on thor128-2, but with
the orchestration runtime owned by a **persistent daemon subprocess** that the
MCP server talks to as a thin client. Everything runs in disposable resources
under /tmp; the primary OpenCode instance, the production database, the
production worker registry, and any important repository are never touched.

Scenarios
  1. success   — daemon-mode MCP -> job -> dedicated worker session -> Qwen4
                 completes -> result collected through the daemon.
  2. detach    — a long job is started through MCP, the MCP server process is
                 then terminated, and the job keeps running to completion under
                 the daemon (the Phase 4C lifetime-decoupling guarantee).
  3. crash     — the daemon is SIGKILLed mid-job; on restart it reattaches to
                 the surviving OpenCode session (Phase 4B recovery) and the job
                 runs to its natural conclusion. Nothing is aborted merely
                 because the runtime restarted.

Preconditions
  * dedicated worker server running:
      systemctl --user status agent-bridge-opencode-worker
  * credentials at ~/.config/agent-bridge/bridge.env
  * Qwen4 inference reachable (SSH tunnel 127.0.0.1:8082 -> thor128-2)

Usage (from the repo root):
    .venv/bin/python scripts/e2e_daemon_real.py [--skip-crash] [--port N]

This script is PREPARED BUT NOT EXECUTED as part of Phase 4C. It requires the
dedicated worker server and live inference; run it only in a maintenance
window, exactly like scripts/e2e_opencode_real.py.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

REPO_ROOT = Path(__file__).resolve().parent.parent
VENV_PYTHON = str(REPO_ROOT / ".venv" / "bin" / "python")
CREDS_FILE = Path.home() / ".config" / "agent-bridge" / "bridge.env"
WORKER_SERVER = "http://127.0.0.1:4098"
WORKER_ID = "thor128-opencode-qwen4"

SUCCESS_TIMEOUT = 600.0
DETACH_TIMEOUT = 600.0
CRASH_RECOVERY_TIMEOUT = 600.0
DEFAULT_DAEMON_PORT = 4399  # never the production default (4310)


# --------------------------------------------------------------------- utils


def run_git(repo: str, *args: str, check: bool = True) -> str:
    result = subprocess.run(
        ["git", "-C", repo, *args], capture_output=True, text=True
    )
    if check and result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def load_worker_creds() -> tuple[str, str]:
    values: dict[str, str] = {}
    for line in CREDS_FILE.read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip()
    return (
        values["OPENCODE_BRIDGE_WORKER_USERNAME"],
        values["OPENCODE_BRIDGE_WORKER_PASSWORD"],
    )


def worker_server_get(path: str):
    user, password = load_worker_creds()
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    request = urllib.request.Request(
        WORKER_SERVER + path, headers={"Authorization": f"Basic {token}"}
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.load(response)


def wait_server_healthy(timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if worker_server_get("/global/health").get("healthy"):
                return
        except Exception:
            pass
        time.sleep(1.0)
    raise TimeoutError("dedicated worker server did not become healthy")


def make_disposable_repo(base: Path) -> str:
    repo = base / "repo"
    repo.mkdir(parents=True)
    run_git(str(repo), "init", "-b", "main")
    run_git(str(repo), "config", "user.email", "e2e@agent-bridge.local")
    run_git(str(repo), "config", "user.name", "Agent Bridge E2E")
    (repo / "README.md").write_text(
        "# Disposable E2E repository\n\n"
        "Created for DistributedAgentBridge daemon E2E verification.\n"
        "Safe to delete.\n"
    )
    run_git(str(repo), "add", ".")
    run_git(str(repo), "commit", "-m", "initial commit")
    return str(repo)


def write_disposable_config(path: Path, worktree_root: Path) -> None:
    """A worker registry that reuses the dedicated worker server but points
    worktrees at a disposable root. The production registry is never read or
    modified by this script."""
    path.write_text(
        f"""
mock:
  delay_seconds: 2.0
workers:
  - worker_id: {WORKER_ID}
    machine: thor128
    worker_type: opencode-session
    adapter: opencode
    available: true
    model: qwen4-35b-a3b
    metadata:
      opencode:
        url: {WORKER_SERVER}
        username_env: OPENCODE_BRIDGE_WORKER_USERNAME
        password_env: OPENCODE_BRIDGE_WORKER_PASSWORD
      worktree:
        root: {worktree_root}
"""
    )


def daemon_rpc(port: int, token: str, op: str, params: dict | None = None):
    url = f"http://127.0.0.1:{port}/v1/rpc"
    body = json.dumps(
        {"protocol_version": 1, "op": op, "params": params or {}}
    ).encode()
    request = urllib.request.Request(url, data=body, method="POST")
    request.add_header("Authorization", f"Bearer {token}")
    request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def daemon_health(port: int, token: str) -> dict | None:
    request = urllib.request.Request(f"http://127.0.0.1:{port}/health")
    request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.load(response)
    except Exception:
        return None


# ------------------------------------------------------------- MCP bridge


class DaemonBridge:
    """A daemon-backed MCP server subprocess speaking real MCP over stdio."""

    def __init__(self, daemon_port: int, token: str, log_path: Path) -> None:
        self._token = token
        self._log_path = log_path
        self._params = StdioServerParameters(
            command=VENV_PYTHON,
            args=[
                "-m",
                "agent_bridge",
                "--mode",
                "daemon",
                "--runtime-url",
                f"http://127.0.0.1:{daemon_port}",
            ],
            env={
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": os.environ.get("HOME", "/tmp"),
                "AGENT_BRIDGE_RUNTIME_TOKEN": token,
            },
            cwd=str(REPO_ROOT),
        )
        self._stdio_cm = None
        self._session = None
        self._log = None

    async def __aenter__(self) -> "DaemonBridge":
        self._log = open(self._log_path, "ab", encoding="utf-8")
        self._stdio_cm = stdio_client(self._params, errlog=self._log)
        read, write = await self._stdio_cm.__aenter__()
        self._session = ClientSession(read, write, read_timeout_seconds=30.0)
        await self._session.__aenter__()
        await self._session.initialize()
        return self

    async def __aexit__(self, *exc_info) -> None:
        try:
            if self._session is not None:
                await self._session.__aexit__(None, None, None)
        except BaseException:
            pass
        try:
            if self._stdio_cm is not None:
                await self._stdio_cm.__aexit__(None, None, None)
        except BaseException:
            pass
        if self._log is not None:
            self._log.close()

    async def tool(self, name: str, **arguments):
        result = await self._session.call_tool(name, arguments)
        if result.is_error:
            text = "".join(
                block.text
                for block in result.content
                if getattr(block, "type", "") == "text"
            )
            raise RuntimeError(f"tool {name} failed: {text}")
        return result.structured_content

    async def start_job(self, task: str, repo_path: str) -> dict:
        return await self.tool(
            "worker_start", task=task, repo_path=repo_path, worker_id=WORKER_ID
        )

    async def status(self, job_id: str) -> dict:
        return await self.tool("worker_status", job_id=job_id)

    async def wait_terminal(self, job_id: str, timeout: float) -> dict:
        deadline = time.monotonic() + timeout
        last: dict = {}
        while time.monotonic() < deadline:
            last = await self.status(job_id)
            if last.get("is_terminal"):
                return last
            await asyncio.sleep(2.0)
        raise TimeoutError(f"job {job_id} not terminal in {timeout}s: {last}")


# ------------------------------------------------------------- daemon proc


def start_daemon(
    db_path: Path, config_path: Path, port: int, token: str, log_path: Path
) -> subprocess.Popen:
    log = open(log_path, "ab")
    proc = subprocess.Popen(
        [
            VENV_PYTHON,
            "-m",
            "agent_bridge.runtime",
            "--db",
            str(db_path),
            "--config",
            str(config_path),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        stdout=log,
        stderr=subprocess.STDOUT,
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/tmp"),
            "AGENT_BRIDGE_RUNTIME_TOKEN": token,
        },
        cwd=str(REPO_ROOT),
    )
    _DAEMON_REGISTRY[port] = proc
    return proc


def wait_daemon_ready(port: int, token: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        health = daemon_health(port, token)
        if health and health.get("ready"):
            return
        time.sleep(0.5)
    raise TimeoutError(f"daemon not ready on port {port}")


def wait_job_terminal_via_rpc(
    port: int, token: str, job_id: str, timeout: float
) -> dict:
    deadline = time.monotonic() + timeout
    last: dict = {}
    while time.monotonic() < deadline:
        _, payload = daemon_rpc(port, token, "worker_status", {"job_id": job_id})
        last = payload.get("result", {})
        if last.get("is_terminal"):
            return last
        time.sleep(2.0)
    raise TimeoutError(f"job {job_id} not terminal in {timeout}s: {last}")


# ------------------------------------------------------------- scenarios


async def scenario_success(daemon_port, token, repo, log_dir) -> None:
    print("\n=== scenario 1: success (daemon-backed MCP) ===")
    async with DaemonBridge(daemon_port, token, log_dir / "mcp-success.log") as bridge:
        started = await bridge.start_job(
            "Write a Python module that adds two integers, with one unittest. "
            "Run the tests and report.",
            repo,
        )
        job_id = started["job_id"]
        print(f"  started job {job_id}")
        status = await bridge.wait_terminal(job_id, SUCCESS_TIMEOUT)
        print(f"  final state: {status['state']}")
        assert status["state"] == "COMPLETED", status
        result = await bridge.tool("worker_result", job_id=job_id)
        assert result["result"]["summary"], result
        print("  result summary present; scenario OK")


async def scenario_detach(daemon_port, token, repo, log_dir) -> None:
    print("\n=== scenario 2: MCP client exit does not cancel the job ===")
    async with DaemonBridge(daemon_port, token, log_dir / "mcp-detach.log") as bridge:
        started = await bridge.start_job(
            "Write a longer Python exercise: a function that reverses a string "
            "and validates it is non-empty, with unittests. Run the tests.",
            repo,
        )
        job_id = started["job_id"]
        print(f"  started job {job_id}; terminating the MCP server now")
    # MCP server process has exited; the job belongs to the daemon.
    status = wait_job_terminal_via_rpc(daemon_port, token, job_id, DETACH_TIMEOUT)
    print(f"  final state (observed via daemon RPC): {status['state']}")
    assert status["state"] == "COMPLETED", status
    print("  job completed after MCP client exit; scenario OK")


async def scenario_crash(
    daemon_port, token, repo, log_dir, db_path, config_path
) -> None:
    print("\n=== scenario 3: daemon crash + restart reattaches ===")
    # Start a job through MCP and let the worker session become active.
    async with DaemonBridge(daemon_port, token, log_dir / "mcp-crash.log") as bridge:
        started = await bridge.start_job(
            "Write a Python module implementing a binary search with unittests. "
            "Run the tests and report.",
            repo,
        )
        job_id = started["job_id"]
        print(f"  started job {job_id}")
        deadline = time.monotonic() + 120.0
        while time.monotonic() < deadline:
            status = await bridge.status(job_id)
            if status["state"] in ("RUNNING", "ASSIGNED"):
                break
            await asyncio.sleep(2.0)
        else:
            raise TimeoutError(f"job {job_id} never became active")

    # Crash the daemon mid-job (SIGKILL: no graceful shutdown, lease stays).
    # The caller (main) owns the daemon Popen and performs the kill + restart
    # via the callbacks stashed on this module-level dict, then calls back in
    # to verify. To keep this scenario self-contained, we instead locate the
    # daemon by its port and manage it here.
    daemon = _find_daemon_by_port(daemon_port)
    if daemon is None:
        raise RuntimeError("daemon process not found for crash scenario")
    print(f"  SIGKILLing daemon pid {daemon.pid}")
    daemon.kill()
    daemon.wait(timeout=10)

    # Restart on the same database and port; the dead pid's lease is taken over.
    restarted = start_daemon(
        db_path, config_path, daemon_port, token, log_dir / "daemon-restart.log"
    )
    wait_daemon_ready(daemon_port, token)
    print(f"  daemon restarted (pid {restarted.pid}); waiting for reattach + completion")
    status = wait_job_terminal_via_rpc(
        daemon_port, token, job_id, CRASH_RECOVERY_TIMEOUT
    )
    print(f"  final state: {status['state']}")
    assert status["state"] == "COMPLETED", status
    print("  job completed after daemon crash + restart; scenario OK")


def _find_daemon_by_port(port: int) -> subprocess.Popen | None:
    """Locate the daemon subprocess started by this script (tracked in a
    module-level registry keyed by port)."""
    return _DAEMON_REGISTRY.get(port)


_DAEMON_REGISTRY: dict[int, subprocess.Popen] = {}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-crash", action="store_true")
    parser.add_argument("--port", type=int, default=DEFAULT_DAEMON_PORT)
    args = parser.parse_args()

    token = os.environ.get("AGENT_BRIDGE_RUNTIME_TOKEN") or "e2e-daemon-token"
    work_dir = Path("/tmp") / f"agent-bridge-daemon-e2e-{int(time.time())}"
    work_dir.mkdir(parents=True)
    db_path = work_dir / "jobs.db"
    config_path = work_dir / "workers.yaml"
    worktree_root = work_dir / "worktrees"
    worktree_root.mkdir()
    log_dir = work_dir / "logs"
    log_dir.mkdir()

    print(f"work dir: {work_dir}")
    if not CREDS_FILE.exists():
        print(f"ERROR: credentials file missing: {CREDS_FILE}", file=sys.stderr)
        return 1
    write_disposable_config(config_path, worktree_root)
    repo = make_disposable_repo(work_dir)

    print("checking dedicated worker server health ...")
    wait_server_healthy()

    daemon = start_daemon(db_path, config_path, args.port, token, log_dir / "daemon.log")
    try:
        wait_daemon_ready(args.port, token)
        print(f"daemon ready on port {args.port} (pid {daemon.pid})")
        asyncio.run(scenario_success(args.port, token, repo, log_dir))
        asyncio.run(scenario_detach(args.port, token, repo, log_dir))
        if not args.skip_crash:
            # scenario_crash kills and restarts the daemon itself; the
            # registry is updated to the restarted process.
            asyncio.run(
                scenario_crash(args.port, token, repo, log_dir, db_path, config_path)
            )
        print("\nALL SCENARIOS PASSED")
        print(f"artifacts preserved under {work_dir}")
        return 0
    finally:
        # Terminate whichever daemon is currently registered for this port
        # (the crash scenario may have replaced the original).
        proc = _DAEMON_REGISTRY.get(args.port)
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())