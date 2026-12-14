#!/usr/bin/env python
"""Phase 2C: real concurrency + failure E2E for the DistributedAgentBridge.

Plays the role of the *primary agent* through the bridge's real MCP stdio
interface (same client stack the primary OpenCode session uses) and proves
the full orchestration loop against the live dedicated worker server:

  concurrent  one high-level task split into two independent work packages:
              a real Qwen4 worker implements+tests the geometry module while
              the primary side implements packaging/docs in the main checkout;
              both run concurrently in isolated workspaces; the result is
              reviewed (scope check, diff, independent test run) and the
              worker branch is explicitly merged; the combined project passes.
  conflict    the worker completes after the primary tree changed, and both
              sides appended to the same file: the merge conflicts, the
              primary resolves it keeping both sides' work, tests pass.
  failure     the worker server dies mid-job while the primary keeps working;
              the job fails explicitly (never silently), the worktree is
              preserved, the server recovers.
  cancel      a long job is cancelled; the worker confirms; CANCELLED; the
              worktree is preserved.
  mcp-loss    the bridge process is SIGKILLed mid-job (primary loses MCP
              access); a fresh bridge takes over, reattaches to the
              surviving worker session, collects the result, and new work is
              accepted again (Phase 4B: recoverable work is never destroyed).
  restart     the primary "session" ends gracefully while a job runs; a new
              session's bridge reattaches to the orphaned OpenCode session
              and the job completes — nothing is silently discarded.

Preconditions (same as e2e_opencode_real.py):
  * dedicated worker server running:
      systemctl --user status agent-bridge-opencode-worker
  * credentials at ~/.config/agent-bridge/bridge.env
  * Qwen4 inference reachable (127.0.0.1:8082 tunnel)

Usage (from the repo root):
    .venv/bin/python scripts/e2e_concurrent_real.py [--only a,b,c]

Everything runs in disposable repos under /tmp; the primary OpenCode session,
the primary OpenCode server, and important repositories are never touched.
Worktrees, branches, databases, and logs are preserved for inspection; their
paths are printed at the end.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_opencode_real import (  # noqa: E402
    CRASH_RECOVERY_TIMEOUT,
    WORKER_UNIT,
    Bridge,
    kill_bridge_processes,
    run_git,
    systemctl,
    wait_server_healthy,
    worker_server_get,
)

RUN_ROOT = Path("/tmp/agent-bridge-e2e")

WORKER_TIMEOUT = 900.0
SHORT_TIMEOUT = 180.0
POLL_INTERVAL = 20.0  # sparse: the primary must not tight-loop the bridge


# --------------------------------------------------------------------- utils


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def make_repo(base: Path, files: dict[str, str]) -> str:
    base.mkdir(parents=True, exist_ok=True)
    run_git(str(base), "init", "-b", "main")
    run_git(str(base), "config", "user.email", "e2e@agent-bridge.local")
    run_git(str(base), "config", "user.name", "Agent Bridge E2E")
    for name, content in files.items():
        path = base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    run_git(str(base), "add", ".")
    run_git(str(base), "commit", "-m", "initial commit")
    return str(base)


def write_file(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def run_process(cwd: str, *args: str, timeout: int = 300) -> tuple[int, str]:
    proc = subprocess.run(
        list(args), cwd=cwd, capture_output=True, text=True, timeout=timeout
    )
    return proc.returncode, proc.stdout + proc.stderr


def run_tests(cwd: str) -> tuple[int, str]:
    return run_process(cwd, "python3", "-m", "unittest", "-v")


async def poll_until_terminal(
    bridge: Bridge, job_id: str, timeout: float, interval: float = POLL_INTERVAL
) -> dict:
    """Sparse status polling — each check is logged (token-efficiency proof)."""
    deadline = time.monotonic() + timeout
    checks = 0
    while time.monotonic() < deadline:
        status = await bridge.status(job_id)
        checks += 1
        log(f"  status check #{checks}: {status.get('state')}")
        if status.get("is_terminal"):
            return status
        await asyncio.sleep(interval)
    raise TimeoutError(f"job {job_id} not terminal within {timeout}s")


def extract_function(source: str, name: str) -> str:
    match = re.search(rf"^def {name}\(.*?(?=^def |\Z)", source, re.M | re.S)
    return match.group(0).rstrip() + "\n" if match else ""


def ensure_branch_has_commits(
    repo: str, worktree: dict, files: list[str], job_id: str
) -> None:
    """An OpenCode session may leave its edits uncommitted in the worktree.

    After review, the primary agent commits the reviewed files on the
    worker's branch so the work is mergeable. (The worker is instructed to
    commit itself; this is the deterministic fallback.)
    """
    ahead = int(
        run_git(repo, "rev-list", "--count", f"{worktree['base']}..{worktree['branch']}")
    )
    if ahead == 0:
        log("[review] worker left changes uncommitted; committing the reviewed "
            "files on its branch")
        run_git(worktree["path"], "add", "--", *files)
        run_git(
            worktree["path"],
            "commit",
            "-m",
            f"reviewed {job_id} work (committed by primary agent)",
        )


def resolve_scope_conflicts(repo: str, allowed: set[str]) -> None:
    """Complete a conflicted merge: scope files take the worker side,
    everything else takes the primary side."""
    conflicts = run_git(repo, "diff", "--name-only", "--diff-filter=U").split()
    for name in conflicts:
        side = "--theirs" if os.path.join(repo, name) in allowed else "--ours"
        run_git(repo, "checkout", side, "--", name)
        run_git(repo, "add", "--", name)
    run_git(repo, "commit", "--no-edit")


# --------------------------------------------------------------- scenarios


GEOMLIB_TASK = (
    "Create the geometry utilities for the geomlib package in this repository.\n"
    "\n"
    "Create exactly these two files:\n"
    "1. geomlib/geometry.py - pure functions using only the standard library\n"
    "   (math), each with a docstring and type hints:\n"
    "   - euclidean_distance(x1: float, y1: float, x2: float, y2: float) -> float\n"
    "   - triangle_area(x1: float, y1: float, x2: float, y2: float, x3: float, y3: float) -> float\n"
    "     (shoelace formula; result is always non-negative)\n"
    "   - is_right_triangle(x1: float, y1: float, x2: float, y2: float, x3: float,\n"
    "     y3: float, tolerance: float = 1e-9) -> bool\n"
    "2. test_geometry.py at the repository root - unittest tests with at least\n"
    "   three cases per function, including edge cases: zero distance,\n"
    "   degenerate (collinear) triangle, and a 3-4-5 right triangle.\n"
    "\n"
    "STRICT SCOPE: create/modify ONLY those two files. Do NOT create\n"
    "geomlib/__init__.py or any other file - the package is an implicit\n"
    "namespace package and the primary agent owns packaging.\n"
    "\n"
    "Acceptance: run `python3 -m unittest -v` from the repository root; all\n"
    "tests must pass. Then commit your work on the current branch:\n"
    "`git add geomlib/geometry.py test_geometry.py && git commit -m \"geometry\n"
    "utilities + tests\"`. Do not push and do not create other branches.\n"
    "Report a concise summary of the files created and the test results."
)

PRIMARY_PACKAGE_FILES = {
    "geomlib/__init__.py": (
        '"""geomlib - small geometry utilities (delegated implementation)."""\n'
        "\n"
        '__version__ = "0.1.0"\n'
    ),
    "pyproject.toml": (
        "[build-system]\n"
        'requires = ["setuptools>=68"]\n'
        'build-backend = "setuptools.build_meta"\n'
        "\n"
        "[project]\n"
        'name = "geomlib"\n'
        'version = "0.1.0"\n'
        'description = "Small geometry utility package"\n'
        'requires-python = ">=3.10"\n'
        "\n"
        "[tool.setuptools.packages.find]\n"
        'include = ["geomlib*"]\n'
    ),
    "docs/usage.md": (
        "# geomlib usage\n"
        "\n"
        "```python\n"
        "from geomlib.geometry import euclidean_distance\n"
        "\n"
        "print(euclidean_distance(0, 0, 3, 4))  # 5.0\n"
        "```\n"
    ),
}


async def scenario_concurrent(run_dir: Path) -> dict:
    """§6: one high-level task, two independent packages, real concurrency."""
    base = run_dir / "concurrent"
    base.mkdir(parents=True)
    repo = make_repo(
        base / "repo", {"README.md": "# geomlib\n\nA small geometry utility package.\n"}
    )
    head0 = run_git(repo, "rev-parse", "HEAD")

    async with Bridge(base / "jobs.db", base / "bridge.log") as bridge:
        # (1)(3) the primary receives the overall task, decomposes it, and
        # starts a real Qwen4-powered worker for package A.
        t0 = time.monotonic()
        started = await bridge.start_job(GEOMLIB_TASK, repo)
        job_id = started["job_id"]
        log(f"[1][3] worker_start -> {job_id} (state={started['state']}) "
            f"in {time.monotonic() - t0:.2f}s (returned immediately)")

        # (4)(5) the primary implements package B (packaging + docs) in the
        # main checkout while the worker runs in its own worktree.
        for name, content in PRIMARY_PACKAGE_FILES.items():
            write_file(Path(repo) / name, content)
        readme = Path(repo) / "README.md"
        readme.write_text(readme.read_text() + "\n## Usage\n\nSee docs/usage.md.\n")
        run_git(repo, "add", "-A")
        run_git(repo, "commit", "-m", "primary: package config + docs")
        t_primary = time.monotonic() - t0
        assert not (Path(repo) / "geomlib" / "geometry.py").exists(), (
            "worker files leaked into the primary checkout"
        )
        log(f"[4][5] primary committed packaging/docs at +{t_primary:.1f}s; "
            "worker files absent from primary checkout (isolated workspaces)")

        # (6) the worker completes independently; sparse polling only.
        status = await poll_until_terminal(bridge, job_id, WORKER_TIMEOUT)
        assert status["state"] == "COMPLETED", f"expected COMPLETED, got {status}"
        t_done = time.monotonic() - t0
        assert t_primary < t_done, "primary work must finish before the worker"
        log(f"[6] worker COMPLETED at +{t_done:.1f}s "
            f"(primary finished at +{t_primary:.1f}s -> genuinely concurrent)")

        # (7) the primary retrieves the result once.
        response = await bridge.result(job_id)
        result = response["result"]
        worktree = response.get("worktree")
        assert result is not None and worktree is not None, "result/worktree missing"
        log(f"[7] files_changed: {result['files_changed']}")
        log(f"    worktree: path={worktree['path']}\n"
            f"            branch={worktree['branch']} base={worktree['base']}")
        assert worktree["branch"] == f"agent-bridge/{job_id}"
        assert worktree["base"] == head0, (
            f"base must be the HEAD commit at submit ({head0}), "
            f"got {worktree['base']}"
        )
        assert os.path.isdir(worktree["path"]), "worktree must be preserved"

        # (8) review: scope check, diff inspection, independent test run.
        allowed = {
            os.path.join(worktree["path"], "geomlib", "geometry.py"),
            os.path.join(worktree["path"], "test_geometry.py"),
        }
        unexpected = [f for f in result["files_changed"] if f not in allowed]
        assert not unexpected, f"scope violation: {unexpected}"
        log("[8a] scope check passed: every changed file was authorized")
        ensure_branch_has_commits(
            repo, worktree, ["geomlib/geometry.py", "test_geometry.py"], job_id
        )
        stat = run_git(
            worktree["path"], "diff", "--stat", f"{head0}..{worktree['branch']}"
        )
        log(f"    diff --stat {head0[:8]}..{job_id}:\n{stat}")
        code, out = run_tests(worktree["path"])
        assert code == 0, f"worker tests failed on independent run:\n{out[-2000:]}"
        log(f"[8b] independent test run in worktree: exit=0 "
            f"({[line for line in out.splitlines() if line.startswith('Ran ')][-1]})")

        # (9) explicit integration after review (git-native; no auto-merge).
        merge = subprocess.run(
            ["git", "-C", repo, "merge", "--no-ff", worktree["branch"],
             "-m", f"integrate {job_id}: geometry utilities (reviewed)"],
            capture_output=True, text=True,
        )
        if merge.returncode != 0:
            log("[9] merge conflicted despite scope discipline; resolving "
                "(scope files -> worker side, everything else -> primary side)")
            resolve_scope_conflicts(repo, allowed)
        head_log = run_git(repo, "log", "--oneline", "-1")
        log(f"[9] merged {worktree['branch']} into main: {head_log}")

        # (10) the combined project passes all tests in the primary checkout.
        code, out = run_tests(repo)
        assert code == 0, f"combined tests failed:\n{out[-2000:]}"
        code2, out2 = run_process(
            repo, "python3", "-c",
            "import geomlib; assert geomlib.__version__ == '0.1.0'; "
            "from geomlib.geometry import euclidean_distance; "
            "assert euclidean_distance(0, 0, 3, 4) == 5.0; print('combined OK')",
        )
        assert code2 == 0, f"combined import smoke failed:\n{out2[-1000:]}"
        log("[10] combined project passes: worker tests + primary package + smoke")

        return {
            "job_id": job_id,
            "repo": repo,
            "worktree": worktree["path"],
            "branch": worktree["branch"],
            "primary_seconds": round(t_primary, 1),
            "worker_seconds": round(t_done, 1),
            "files_changed": result["files_changed"],
        }


APP_V0 = (
    '"""Tiny calculator app."""\n'
    "\n"
    "\n"
    "def add(a: float, b: float) -> float:\n"
    '    """Return the sum of a and b."""\n'
    "    return a + b\n"
)

MATH_TASK = (
    "Extend the calculator in app.py.\n"
    "\n"
    "1. Append exactly one new function to the END of app.py:\n"
    "\n"
    "    def multiply(a: float, b: float) -> float:\n"
    '        """Return the product of a and b."""\n'
    "        return a * b\n"
    "\n"
    "2. Create test_multiply.py at the repository root with unittest tests for\n"
    "   multiply (positive, negative, zero).\n"
    "\n"
    "STRICT SCOPE: only app.py (append at the end) and the new test_multiply.py.\n"
    "Do not modify add or any other existing code.\n"
    "\n"
    "Acceptance: `python3 -m unittest -v` passes from the repository root. Then\n"
    "commit your work on the current branch: `git add app.py test_multiply.py\n"
    "&& git commit -m \"add multiply + tests\"`. Do not push and do not create\n"
    "other branches. Report a concise summary."
)

PRIMARY_SUBTRACT = (
    "\n"
    "\n"
    "def subtract(a: float, b: float) -> float:\n"
    '    """Return the difference of a and b."""\n'
    "    return a - b\n"
)


async def scenario_conflict(run_dir: Path) -> dict:
    """§7: worker completes after the primary tree changed; both sides
    appended to the same file; the conflict is resolved keeping both."""
    base = run_dir / "conflict"
    base.mkdir(parents=True)
    repo = make_repo(base / "repo", {"app.py": APP_V0})

    async with Bridge(base / "jobs.db", base / "bridge.log") as bridge:
        started = await bridge.start_job(MATH_TASK, repo)
        job_id = started["job_id"]
        log(f"[conflict] worker started: {job_id}")

        # The primary concurrently changes the same file and commits.
        app = Path(repo) / "app.py"
        app.write_text(app.read_text().rstrip("\n") + "\n" + PRIMARY_SUBTRACT)
        write_file(
            Path(repo) / "test_subtract.py",
            "import unittest\n\n"
            "from app import subtract\n\n\n"
            "class SubtractTest(unittest.TestCase):\n"
            "    def test_subtract(self):\n"
            "        self.assertEqual(subtract(5, 3), 2)\n",
        )
        run_git(repo, "add", "-A")
        run_git(repo, "commit", "-m", "primary: subtract + test")
        log("[conflict] primary committed its own change to the same file")

        status = await poll_until_terminal(bridge, job_id, WORKER_TIMEOUT)
        assert status["state"] == "COMPLETED", f"expected COMPLETED, got {status}"
        response = await bridge.result(job_id)
        worktree = response["worktree"]
        log(f"[conflict] worker COMPLETED after the primary change; "
            f"branch={worktree['branch']} files={response['result']['files_changed']}")

        # Independent verification before touching the merge.
        code, out = run_tests(worktree["path"])
        assert code == 0, f"worker tests failed in worktree:\n{out[-2000:]}"
        log("[conflict] worker tests pass independently in the worktree")
        ensure_branch_has_commits(
            repo, worktree, ["app.py", "test_multiply.py"], job_id
        )

        merge = subprocess.run(
            ["git", "-C", repo, "merge", "--no-ff", worktree["branch"],
             "-m", f"integrate {job_id}: multiply (reviewed)"],
            capture_output=True, text=True,
        )
        if merge.returncode == 0:
            log("[conflict] merge auto-resolved (no overlapping hunks); continuing")
        else:
            log(f"[conflict] merge conflict (expected): {merge.stdout.strip()[:200]}")
            ours = run_git(repo, "show", "HEAD:app.py")
            theirs = run_git(repo, "show", f"{worktree['branch']}:app.py")
            multiply = extract_function(theirs, "multiply")
            assert multiply, "could not extract multiply from the worker version"
            merged = ours.rstrip("\n") + "\n\n\n" + multiply
            (Path(repo) / "app.py").write_text(merged)
            run_git(repo, "add", "app.py")
            run_git(repo, "commit", "--no-edit")
            log("[conflict] resolved: kept primary's subtract AND worker's "
                "multiply; nothing discarded")

        code, out = run_tests(repo)
        assert code == 0, f"combined tests failed after resolution:\n{out[-2000:]}"
        log(f"[conflict] combined tests pass after resolution: "
            f"{[l for l in out.splitlines() if l.startswith('Ran ')][-1]}")
        return {
            "job_id": job_id,
            "repo": repo,
            "worktree": worktree["path"],
            "branch": worktree["branch"],
            "conflicted": merge.returncode != 0,
        }


async def scenario_worker_failure(run_dir: Path) -> dict:
    """§7: the worker server dies mid-job while the primary keeps working."""
    base = run_dir / "failure"
    base.mkdir(parents=True)
    repo = make_repo(base / "repo", {"app.py": "print('hello')\n"})

    async with Bridge(base / "jobs.db", base / "bridge.log") as bridge:
        started = await bridge.start_job(
            "Create hello.py defining greet(name) returning 'Hello, {name}'. "
            "Create test_hello.py with one unittest test. Run "
            "`python3 -m unittest -v` and fix failures.",
            repo,
        )
        job_id = started["job_id"]
        await asyncio.sleep(6)
        log(f"[failure] job {job_id} running; stopping the worker server")
        systemctl("stop", WORKER_UNIT)

        # The primary continues its own work during the outage.
        write_file(Path(repo) / "notes.md", "# Primary notes\n\nWork continued during the worker outage.\n")
        run_git(repo, "add", "-A")
        run_git(repo, "commit", "-m", "primary: notes during outage")
        log("[failure] primary continued and committed its own work")

        try:
            status = await poll_until_terminal(bridge, job_id, SHORT_TIMEOUT, interval=5.0)
            assert status["state"] == "FAILED", f"expected FAILED, got {status}"
            assert status["error"], "failure must be explicit"
            log(f"[failure] job FAILED explicitly: {status['error'][:140]}")
            worktree = status.get("worktree")
            assert worktree and os.path.isdir(worktree["path"]), "worktree must be preserved"
            log(f"[failure] worktree preserved for inspection: {worktree['path']}")
        finally:
            systemctl("restart", WORKER_UNIT)
            wait_server_healthy()
            log("[failure] worker server restarted and healthy; the task can be re-delegated")

        return {"job_id": job_id, "repo": repo, "error": status["error"][:200]}


async def scenario_cancel(run_dir: Path) -> dict:
    """§7: cancellation of a long-running job, worker-confirmed."""
    base = run_dir / "cancel"
    base.mkdir(parents=True)
    repo = make_repo(base / "repo", {"README.md": "# cancel test\n"})

    async with Bridge(base / "jobs.db", base / "bridge.log") as bridge:
        started = await bridge.start_job(
            "Write a 1500-word essay about the history of measurement units "
            "and save it to essay.md. Be thorough.",
            repo,
        )
        job_id = started["job_id"]
        await asyncio.sleep(8)
        cancelled = await bridge.cancel(job_id)
        assert cancelled["accepted"] is True, f"cancel rejected: {cancelled}"
        log(f"[cancel] worker_cancel accepted; state={cancelled['state']}")

        status = await poll_until_terminal(bridge, job_id, SHORT_TIMEOUT, interval=5.0)
        assert status["state"] == "CANCELLED", f"expected CANCELLED, got {status}"
        worktree = status.get("worktree")
        assert worktree and os.path.isdir(worktree["path"]), "worktree must be preserved"
        log(f"[cancel] CANCELLED (worker-confirmed via abort); "
            f"worktree preserved: {worktree['path']}")
        return {"job_id": job_id, "repo": repo, "worktree": worktree["path"]}


async def scenario_mcp_loss(run_dir: Path) -> dict:
    """§7: the primary loses MCP access (bridge killed); a fresh bridge
    takes over, the job fails explicitly, new work is accepted."""
    base = run_dir / "mcp-loss"
    base.mkdir(parents=True)
    repo = make_repo(base / "repo", {"README.md": "# mcp loss test\n"})
    db = base / "jobs.db"

    async with Bridge(db, base / "bridge-a.log") as bridge_a:
        started = await bridge_a.start_job(
            "Write a 1200-word essay about the history of logarithms and save "
            "it to essay.md.",
            repo,
        )
        job_id = started["job_id"]
        pids = kill_bridge_processes(db)
        assert pids, "bridge process not found for SIGKILL"
        log(f"[mcp-loss] bridge pid(s) {pids} SIGKILLed mid-job; MCP access lost")

        try:
            await bridge_a.status(job_id)
            raise AssertionError("tool call should fail after the bridge died")
        except AssertionError:
            raise
        except Exception as exc:
            log(f"[mcp-loss] tool call fails as expected: {type(exc).__name__}: {str(exc)[:110]}")
            log("[mcp-loss] primary explains: MCP connection lost; jobs survive "
                "in SQLite and are recovered by the next bridge")

    async with Bridge(db, base / "bridge-b.log") as bridge_b:
        # Phase 4B: the worker session survived the SIGKILL, so the fresh
        # bridge reattaches and the job runs to its natural conclusion
        # instead of being failed by crash recovery. NOTE: expectation
        # updated from "FAILED (explicit)" to "COMPLETED (collected)"; this
        # script was NOT re-executed during Phase 4B implementation.
        status = await bridge_b.status(job_id)
        assert status["state"] != "FAILED", (
            f"bridge crash must not fail a recoverable job, got {status}"
        )
        deadline = time.monotonic() + CRASH_RECOVERY_TIMEOUT
        while not status.get("is_terminal") and time.monotonic() < deadline:
            await asyncio.sleep(5.0)
            status = await bridge_b.status(job_id)
        assert status["state"] == "COMPLETED", (
            f"expected COMPLETED after reattach, got {status}"
        )
        result = await bridge_b.result(job_id)
        assert result.get("result"), "collected result must be present"
        log(f"[mcp-loss] fresh bridge took over; job {status['state']} with result "
            f"collected from the surviving session")

        started2 = await bridge_b.start_job(
            "Create note.txt containing the single word recovered.", repo
        )
        job2 = started2["job_id"]
        log(f"[mcp-loss] new job {job2} accepted (bridge healthy again); cancelling "
            "to keep the run cheap")
        await bridge_b.cancel(job2)
        return {"job_id": job_id, "repo": repo, "recovered_state": status["state"]}


async def scenario_session_restart(run_dir: Path) -> dict:
    """§7 (Phase 4B semantics): the primary session ends gracefully while a
    job runs; the next session's bridge reattaches to the surviving worker
    session and the job runs to its natural conclusion — it is no longer
    failed and the session is no longer aborted."""
    base = run_dir / "restart"
    base.mkdir(parents=True)
    repo = make_repo(base / "repo", {"README.md": "# restart test\n"})
    db = base / "jobs.db"

    async with Bridge(db, base / "bridge-a.log") as bridge_a:
        started = await bridge_a.start_job(
            "Write a 1500-word essay about the history of calendars and save "
            "it to essay.md.",
            repo,
        )
        job_id = started["job_id"]
        log(f"[restart] session A started {job_id}; session A now ends "
            "(its bridge shuts down with the session)")

    await asyncio.sleep(1.0)

    async with Bridge(db, base / "bridge-b.log") as bridge_b:
        # Phase 4B: the job's session survived the graceful session end;
        # bridge B reattaches instead of failing the job. NOTE: expectation
        # updated from "FAILED (explicit)" to "COMPLETED (collected)"; this
        # script was NOT re-executed during Phase 4B implementation.
        status = await bridge_b.status(job_id)
        assert status["state"] != "FAILED", (
            f"session restart must not fail a recoverable job, got {status}"
        )
        deadline = time.monotonic() + CRASH_RECOVERY_TIMEOUT
        while not status.get("is_terminal") and time.monotonic() < deadline:
            await asyncio.sleep(5.0)
            status = await bridge_b.status(job_id)
        assert status["state"] == "COMPLETED", (
            f"expected COMPLETED after reattach, got {status}"
        )
        log(f"[restart] session B reattached; job {status['state']} with result collected")

        log_text = (base / "bridge-b.log").read_text(errors="replace")
        match = re.search(r"bridge startup: (\{.*?\})", log_text)
        log(f"[restart] bridge B startup summary: {match.group(1) if match else '(see log)'}")
        assert "reattached" in (match.group(1) if match else ""), (
            "startup summary must report the reattachment"
        )

        worktree = status.get("worktree")
        assert worktree and os.path.isdir(worktree["path"]), "worktree must be preserved"
        log(f"[restart] worktree preserved: {worktree['path']}; the result was "
            "collected, nothing was silently discarded")
        return {"job_id": job_id, "repo": repo, "state": status["state"]}


SCENARIOS = {
    "concurrent": scenario_concurrent,
    "conflict": scenario_conflict,
    "failure": scenario_worker_failure,
    "cancel": scenario_cancel,
    "mcp-loss": scenario_mcp_loss,
    "restart": scenario_session_restart,
}


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument(
        "--only",
        help="comma-separated scenario names (default: all)",
    )
    args = parser.parse_args()
    names = [n.strip() for n in args.only.split(",")] if args.only else list(SCENARIOS)
    unknown = [n for n in names if n not in SCENARIOS]
    if unknown:
        parser.error(f"unknown scenario(s): {unknown}; known: {list(SCENARIOS)}")

    run_dir = RUN_ROOT / f"concurrent-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}"
    run_dir.mkdir(parents=True)
    log(f"run dir:  {run_dir}")
    log(f"scenarios: {names}")

    health = worker_server_get("/global/health")
    assert health.get("healthy"), f"worker server unhealthy: {health}"
    log(f"worker server: healthy (opencode {health.get('version')})")

    results: dict[str, dict] = {}
    for name in names:
        log(f"===== scenario: {name} =====")
        try:
            results[name] = await SCENARIOS[name](run_dir / name)
            results[name]["status"] = "PASS"
            log(f"===== {name}: PASS =====")
        except Exception as exc:  # keep going; every scenario is independent
            results[name] = {"status": "FAIL", "error": f"{type(exc).__name__}: {exc}"}
            log(f"===== {name}: FAIL — {type(exc).__name__}: {exc} =====")

    print("\n=== CONCURRENT E2E SUMMARY ===")
    for name, result in results.items():
        compact = {k: v for k, v in result.items() if k != "status"}
        print(f"  {name:11s} {result['status']:4s}  {compact}")
    failures = [n for n, r in results.items() if r["status"] != "PASS"]
    if failures:
        print(f"\nFAILED scenarios: {failures}")
        return 1
    print("\nAll scenarios passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))