#!/usr/bin/env python
"""Real end-to-end verification of the DistributedAgentBridge.

Drives the bridge through its actual MCP stdio interface (real MCP client,
real subprocess) against the *dedicated* OpenCode worker server and Qwen4
inference on thor128-2. Everything runs in a disposable git repository
created under /tmp; the primary OpenCode instance and any important
repository are never touched.

Scenarios
  1. success  — job -> worktree -> independent session -> Qwen4 writes a
                module + unittests -> tests pass (re-run independently)
  2. cancel   — long job cancelled mid-flight; worktree preserved
  3. failure  — worker server stopped mid-job (job fails, not silently
                completed); a second job fails dispatch while the server
                is down; server restarted and health-checked
  4. crash    — bridge process SIGKILLed mid-job; on restart the bridge
                reattaches to the surviving OpenCode session (Phase 4B:
                recoverable work is never destroyed) and the job runs to its
                natural conclusion

Preconditions
  * dedicated worker server running:
      systemctl --user status agent-bridge-opencode-worker
  * credentials at ~/.config/agent-bridge/bridge.env
  * Qwen4 inference reachable (SSH tunnel 127.0.0.1:8082 -> thor128-2)

Usage (from the repo root):
    .venv/bin/python scripts/e2e_opencode_real.py [--skip-crash]

Worktrees, branches, the disposable repo, and the bridge log are preserved
for inspection; their paths are printed at the end.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

REPO_ROOT = Path(__file__).resolve().parent.parent
BRIDGE_SCRIPT = REPO_ROOT / "scripts" / "run-bridge.sh"
CONFIG_PATH = REPO_ROOT / "config" / "workers.yaml"
WORKER_ID = "thor128-opencode-qwen4"
WORKER_SERVER = "http://127.0.0.1:4098"
WORKER_UNIT = "agent-bridge-opencode-worker.service"
CREDS_FILE = Path.home() / ".config" / "agent-bridge" / "bridge.env"

SUCCESS_TIMEOUT = 600.0
CANCEL_TIMEOUT = 120.0
FAILURE_TIMEOUT = 120.0
# Phase 4B crash-recovery scenario: the reattached job must finish its real
# work, and the bounded reconciliation retries (3 attempts, 60 s apart by
# default) can delay classification, so the window is generous.
CRASH_RECOVERY_TIMEOUT = 600.0


# --------------------------------------------------------------------- utils


def run_git(repo: str, *args: str, check: bool = True) -> str:
    result = subprocess.run(
        ["git", "-C", repo, *args], capture_output=True, text=True
    )
    if check and result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def systemctl(*args: str, check: bool = True) -> str:
    result = subprocess.run(
        ["systemctl", "--user", *args], capture_output=True, text=True
    )
    if check and result.returncode != 0:
        raise RuntimeError(
            f"systemctl --user {' '.join(args)} failed: {result.stderr.strip()}"
        )
    return result.stdout


def load_worker_creds() -> tuple[str, str]:
    values: dict[str, str] = {}
    for line in CREDS_FILE.read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip()
    return values["OPENCODE_BRIDGE_WORKER_USERNAME"], values["OPENCODE_BRIDGE_WORKER_PASSWORD"]


def worker_server_get(path: str):
    user, password = load_worker_creds()
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    request = urllib.request.Request(
        WORKER_SERVER + path, headers={"Authorization": f"Basic {token}"}
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.load(response)


def read_db(db_path: Path, query: str, params: tuple = ()) -> list[dict]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute(query, params)]
    finally:
        conn.close()


def make_disposable_repo(base: Path) -> str:
    repo = base / "repo"
    repo.mkdir(parents=True)
    run_git(str(repo), "init", "-b", "main")
    run_git(str(repo), "config", "user.email", "e2e@agent-bridge.local")
    run_git(str(repo), "config", "user.name", "Agent Bridge E2E")
    (repo / "README.md").write_text(
        "# Disposable E2E repository\n\n"
        "Created for DistributedAgentBridge end-to-end verification.\n"
        "Safe to delete.\n"
    )
    run_git(str(repo), "add", ".")
    run_git(str(repo), "commit", "-m", "initial commit")
    return str(repo)


def find_session_for_job(job_id: str):
    # GET /session (legacy) is project-scoped and misses worktree sessions
    # on 1.18.27; GET /api/session lists all projects. Sessions carry no
    # metadata there, so match the adapter's "agent-bridge <job_id>" title.
    payload = worker_server_get("/api/session?limit=200")
    items = payload.get("data") if isinstance(payload, dict) else payload
    for session in items or []:
        if str(session.get("title") or "") == f"agent-bridge {job_id}":
            return str(session["id"])
    return None


def wait_session_running(job_id: str, timeout: float = 90.0) -> str:
    """Wait until the job's OpenCode session exists and its loop is active.

    The real server's /session/status map stays empty, so activity is
    inferred from the message log: an assistant message exists and not all
    assistant turns are completed yet.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        session_id = find_session_for_job(job_id)
        if session_id:
            messages = worker_server_get(f"/session/{session_id}/message")
            assistants = [
                m for m in messages if (m.get("info") or {}).get("role") == "assistant"
            ]
            if assistants and not all(
                ((m.get("info") or {}).get("time") or {}).get("completed")
                for m in assistants
            ):
                return session_id
        time.sleep(1.0)
    raise TimeoutError(f"session for job {job_id} never became active")


def wait_server_healthy(timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if worker_server_get("/global/health").get("healthy"):
                return
        except Exception:
            pass
        time.sleep(1.0)
    raise TimeoutError("worker server did not become healthy")


def kill_bridge_processes(db_path: Path) -> list[int]:
    result = subprocess.run(
        ["pgrep", "-f", f"agent-bridge --db {db_path}"],
        capture_output=True,
        text=True,
    )
    pids = [int(pid) for pid in result.stdout.split()]
    for pid in pids:
        os.kill(pid, signal.SIGKILL)
    return pids


# ------------------------------------------------------------- MCP bridge


class Bridge:
    """One bridge subprocess speaking real MCP over stdio."""

    def __init__(
        self, db_path: Path, log_path: Path, config_path: Path | None = None
    ) -> None:
        self.db_path = db_path
        self._log_path = log_path
        self._log = open(log_path, "a", encoding="utf-8")
        self._params = StdioServerParameters(
            command=str(BRIDGE_SCRIPT),
            args=[
                "--db",
                str(db_path),
                "--config",
                str(config_path or CONFIG_PATH),
            ],
            env=dict(os.environ),
            cwd=str(REPO_ROOT),
        )
        self._stdio_cm = None
        self._session: ClientSession | None = None

    async def __aenter__(self) -> "Bridge":
        self._stdio_cm = stdio_client(self._params, errlog=self._log)
        read, write = await self._stdio_cm.__aenter__()
        self._session = ClientSession(read, write, read_timeout_seconds=30.0)
        await self._session.__aenter__()
        await self._session.initialize()
        return self

    async def __aexit__(self, *exc_info) -> None:
        # ClientSession owns an anyio task group entered in this task, so the
        # exit must be awaited here directly (no wait_for/task wrapping).
        # After a SIGKILLed bridge the exit may raise on EOF; suppress it —
        # the process is already gone.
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
        self._log.close()

    async def tool(self, name: str, **arguments):
        result = await self._session.call_tool(name, arguments)
        if result.is_error:
            text = "".join(
                block.text for block in result.content if getattr(block, "type", "") == "text"
            )
            raise RuntimeError(f"tool {name} failed: {text}")
        return result.structured_content

    async def start_job(
        self, task: str, repo_path: str, worker_id: str | None = None
    ) -> dict:
        return await self.tool(
            "worker_start",
            task=task,
            repo_path=repo_path,
            worker_id=worker_id or WORKER_ID,
        )

    async def status(self, job_id: str) -> dict:
        return await self.tool("worker_status", job_id=job_id)

    async def result(self, job_id: str) -> dict:
        return await self.tool("worker_result", job_id=job_id)

    async def cancel(self, job_id: str) -> dict:
        return await self.tool("worker_cancel", job_id=job_id)

    async def wait_terminal(self, job_id: str, timeout: float) -> dict:
        deadline = time.monotonic() + timeout
        last: dict = {}
        while time.monotonic() < deadline:
            last = await self.status(job_id)
            if last.get("is_terminal"):
                return last
            await asyncio.sleep(2.0)
        raise TimeoutError(
            f"job {job_id} not terminal within {timeout}s; last state: {last.get('state')}"
        )


# --------------------------------------------------------------- scenarios


async def scenario_success(bridge: Bridge, repo: str, run_dir: Path) -> dict:
    task = (
        "Create a Python module temperature.py defining the function "
        "celsius_to_fahrenheit(celsius: float) -> float implementing F = C * 9 / 5 + 32. "
        "Create test_temperature.py using the unittest framework with test cases for a "
        "normal value (100 -> 212), a negative value (-40 -> -40), and zero (0 -> 32). "
        "Run the tests with 'python -m unittest -v' from the repository root and fix any "
        "failures. Finish by reporting a concise summary of the files you created and "
        "the test results."
    )
    started = await bridge.start_job(task, repo)
    job_id = started["job_id"]
    print(f"[success] worker_start returned job {job_id} immediately (state={started['state']})")

    status = await bridge.wait_terminal(job_id, SUCCESS_TIMEOUT)
    assert status["state"] == "COMPLETED", f"expected COMPLETED, got {status}"
    print(f"[success] job {job_id} COMPLETED")

    response = await bridge.result(job_id)
    result = response["result"]
    assert result is not None, "completed job must carry a result"
    summary = result["summary"]
    files = result["files_changed"]
    print(f"[success] files_changed: {files}")
    print(f"[success] summary (first 400 chars): {summary[:400]}")
    assert summary.strip(), "summary must not be empty"
    assert "worktree:" in summary, "summary should reference the preserved worktree"

    rows = read_db(bridge.db_path, "SELECT * FROM worktrees WHERE job_id = ?", (job_id,))
    assert rows, "worktree record missing from the bridge database"
    worktree = rows[0]
    wt_path, branch = worktree["path"], worktree["branch"]
    print(f"[success] worktree: {wt_path} (branch {branch})")
    assert branch == f"agent-bridge/{job_id}"
    assert os.path.isdir(wt_path), "worktree must be preserved for review"

    # ground truth: the module and tests exist in the worktree, not the repo
    assert list(Path(wt_path).rglob("temperature.py")), "temperature.py missing in worktree"
    test_files = list(Path(wt_path).rglob("test_*.py")) + list(Path(wt_path).rglob("*_test.py"))
    assert test_files, f"no test file found in worktree: {test_files}"
    assert not (Path(repo) / "temperature.py").exists(), "worker wrote into the primary tree"

    # independently re-run the worker's tests inside the worktree
    test_run = subprocess.run(
        [sys.executable, "-m", "unittest", "-v"],
        cwd=wt_path,
        capture_output=True,
        text=True,
        timeout=120,
    )
    output = (test_run.stdout or "") + (test_run.stderr or "")
    ran = re.search(r"Ran (\d+) tests?", output)
    print(f"[success] independent test run: exit={test_run.returncode}, {ran.group(0) if ran else 'no tests found'}")
    assert test_run.returncode == 0, f"tests must pass independently:\n{output[-1500:]}"
    assert ran and int(ran.group(1)) >= 3, "expected at least the three required test cases"

    # primary working tree untouched
    assert run_git(repo, "status", "--porcelain") == "", "primary repo must stay clean"
    assert run_git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"

    # branch and worktree inspectable
    run_git(repo, "rev-parse", "--verify", f"refs/heads/{branch}")
    assert wt_path in run_git(repo, "worktree", "list")

    # logs record the worktree and session events
    logs = read_db(
        bridge.db_path,
        "SELECT level, message FROM job_logs WHERE job_id = ? ORDER BY id",
        (job_id,),
    )
    joined = " | ".join(row["message"] for row in logs)
    assert "worktree ready" in joined, "logs must record worktree creation"
    assert "session" in joined, "logs must record session creation"
    print(f"[success] job logs: {len(logs)} entries (worktree + session events present)")
    return {"job_id": job_id, "worktree": wt_path, "branch": branch}


async def scenario_cancel(bridge: Bridge, repo: str) -> dict:
    task = (
        "Write a very detailed, exhaustive essay of at least 2000 words about the "
        "history of distributed systems into essay.md. Do not stop until the file is "
        "complete and well over 2000 words."
    )
    started = await bridge.start_job(task, repo)
    job_id = started["job_id"]
    print(f"[cancel] job {job_id} started; letting the worker run")
    await asyncio.sleep(8.0)

    cancelled = await bridge.cancel(job_id)
    print(f"[cancel] worker_cancel: accepted={cancelled['accepted']} state={cancelled['state']}")
    assert cancelled["accepted"] is True

    status = await bridge.wait_terminal(job_id, CANCEL_TIMEOUT)
    assert status["state"] == "CANCELLED", f"expected CANCELLED, got {status}"
    print(f"[cancel] job {job_id} CANCELLED")

    rows = read_db(bridge.db_path, "SELECT * FROM worktrees WHERE job_id = ?", (job_id,))
    assert rows and os.path.isdir(rows[0]["path"]), "cancelled job's worktree must be preserved"
    print(f"[cancel] worktree preserved for review: {rows[0]['path']}")
    return {"job_id": job_id, "worktree": rows[0]["path"]}


async def scenario_failure_server_stop(bridge: Bridge, repo: str) -> dict:
    task = (
        "Write a detailed 1500-word analysis of the Raft consensus algorithm into "
        "raft.md, then run 'sleep 90' in the shell before finishing."
    )
    started = await bridge.start_job(task, repo)
    job_id = started["job_id"]
    session_id = await asyncio.to_thread(wait_session_running, job_id)
    print(f"[failure] job {job_id} running (session {session_id}); stopping the worker server")

    systemctl("stop", WORKER_UNIT)
    status = await bridge.wait_terminal(job_id, FAILURE_TIMEOUT)
    assert status["state"] == "FAILED", f"expected FAILED, got {status}"
    error = status["error"] or ""
    assert error, "failed job must carry an explicit error"
    print(f"[failure] job {job_id} FAILED with explicit error: {error[:160]}")

    # while the server is down, a new job must fail dispatch — not hang
    started2 = await bridge.start_job("echo hello", repo)
    job_id2 = started2["job_id"]
    status2 = await bridge.wait_terminal(job_id2, FAILURE_TIMEOUT)
    assert status2["state"] == "FAILED", f"expected FAILED during outage, got {status2}"
    print(f"[failure] job {job_id2} failed dispatch during outage: {(status2['error'] or '')[:160]}")

    print("[failure] restarting the worker server")
    systemctl("start", WORKER_UNIT)
    await asyncio.to_thread(wait_server_healthy)
    print("[failure] worker server healthy again")
    return {"job_id": job_id, "job_id_during_outage": job_id2}


async def scenario_bridge_crash(db_path: Path, repo: str, run_dir: Path) -> dict:
    task = (
        "Write a detailed, exhaustive explanation of the Paxos consensus algorithm "
        "into paxos.md, at least 1500 words. Take your time and be thorough."
    )
    bridge = Bridge(db_path, run_dir / "bridge-crash.log")
    await bridge.__aenter__()
    try:
        started = await bridge.start_job(task, repo)
        job_id = started["job_id"]
        session_id = await asyncio.to_thread(wait_session_running, job_id)
        print(f"[crash] job {job_id} running (session {session_id}); SIGKILLing the bridge")
        pids = kill_bridge_processes(db_path)
        assert pids, "no bridge process found to kill"
    finally:
        await bridge.__aexit__(None, None, None)

    print("[crash] restarting the bridge against the same database")
    async with Bridge(db_path, run_dir / "bridge-crash2.log") as bridge:
        # Phase 4B: the worker session survived the bridge crash. The
        # restarted bridge reattaches its watcher instead of aborting the
        # session and failing the job, so the job runs to its natural
        # conclusion — recoverable work is never destroyed by a restart.
        #
        # NOTE (Phase 4B): this expectation was updated from
        # "FAILED + session aborted by reconciliation" to "COMPLETED +
        # session left alone". The script was NOT re-executed during the
        # Phase 4B implementation (it requires the dedicated worker server
        # and credentials); run it manually before trusting crash recovery
        # in production. The longer timeout accounts for the bounded
        # reconciliation retries (default: 3 attempts, 60 s apart) should
        # the session list lag session discovery.
        status = await bridge.wait_terminal(job_id, CRASH_RECOVERY_TIMEOUT)
        assert (
            status["state"] == "COMPLETED"
        ), f"expected COMPLETED after crash recovery, got {status}"
        result = await bridge.result(job_id)
        assert result.get("result"), f"collected result must be present: {result}"
        print(f"[crash] job {job_id} COMPLETED after restart (reattached)")

        # Phase 4B no longer aborts orphaned sessions, so there is nothing
        # to wait for on the server side; the job's COMPLETED state above
        # already proves the session settled on its own.
        print(f"[crash] session {session_id} left intact (not reconciled away)")
    return {"job_id": job_id, "session_id": session_id}


# --------------------------------------------------------------------- main


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--skip-crash",
        action="store_true",
        help="skip the bridge-crash/recovery scenario",
    )
    args = parser.parse_args()

    run_dir = Path("/tmp/agent-bridge-e2e") / datetime.now(timezone.utc).strftime(
        "%Y%m%d-%H%M%S"
    )
    run_dir.mkdir(parents=True)
    db_path = run_dir / "jobs.db"
    repo = make_disposable_repo(run_dir)
    print(f"run dir:  {run_dir}")
    print(f"database: {db_path}")
    print(f"repo:     {repo}")

    health = worker_server_get("/global/health")
    assert health.get("healthy"), f"worker server unhealthy: {health}"
    print(f"worker server: {WORKER_SERVER} healthy ({health.get('version')})")

    results: dict[str, dict] = {}
    async with Bridge(db_path, run_dir / "bridge.log") as bridge:
        workers = await bridge.tool("worker_list")
        print(
            "[setup] workers: "
            + ", ".join(
                f"{w['worker_id']}({'up' if w['available'] else 'down'})"
                for w in workers["workers"]
            )
        )
        results["success"] = await scenario_success(bridge, repo, run_dir)
        results["cancel"] = await scenario_cancel(bridge, repo)
        results["failure"] = await scenario_failure_server_stop(bridge, repo)

    if not args.skip_crash:
        results["crash"] = await scenario_bridge_crash(db_path, repo, run_dir)

    print("\n=== E2E SUMMARY ===")
    for name, info in results.items():
        print(f"  {name:8s} PASS  {info}")
    print(f"\ninspect: git -C {repo} worktree list")
    print(f"inspect: git -C {repo} branch --list 'agent-bridge/*'")
    print(f"bridge logs: {run_dir}/bridge*.log")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))