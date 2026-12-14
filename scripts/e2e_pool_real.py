#!/usr/bin/env python
"""Phase 3B R6: real pool E2E + performance comparison for DistributedAgentBridge.

Drives the bridge through its real MCP stdio interface against BOTH dedicated
OpenCode worker servers (A on :4098, B on :4099) with Qwen4 inference on
thor128-2 via the local tunnel. Every scenario uses a disposable registry,
database, repository, and worktree roots under /tmp/agent-bridge-e2e-pool;
the primary OpenCode server (:4097), the production registry, llama-swap on
thor128-2, and important repositories are never touched. Worker A's unit is
never stopped or restarted; worker B's unit is restarted only in t9a (part of
the acceptance matrix) and is always restored.

Scenario map (docs/phase-3b-revised-plan.md §10.1):
  t1   single-worker operation still functional  (re-runs e2e_opencode_real.py)
  t2   two workers run jobs concurrently         (same task to A and B; both
       RUNNING simultaneously; plus t3: per-job model_used proves both used
       the same inference path)
  t5   worker-level cap                          (2 jobs pinned to capped A:
       second QUEUED at submit, dispatched by the sweep on completion)
  t6   shared-endpoint group cap                 (per-worker caps of 2 leave
       headroom, so the group cap of 2 is the only binding constraint)
  t7   saturation -> backpressure                (5 jobs: never more than the
       group cap RUNNING, full drain, one session per job, bridge responsive)
  t8   independent cancellation                  (cancel B while A runs)
  t9a  worker restart mid-job                    (stop B unit: explicit
       FAILED; start: resubmission runs exactly once)
  t9b  bridge SIGKILL mid-job                    (recovery without double
       dispatch; orphan session reconciled)
  t10  unreachable worker endpoint               (disposable-registry worker on
       a closed local port fails dispatch explicitly; real worker unaffected)
  t11  MCP orchestration compatible with primary (re-runs e2e_concurrent_real.py)
  t12  worktree isolation + review + merge       (per-worker roots, disjoint
       diffs, explicit reviewer merge, branches preserved)
  perf §10.2 baseline (A only, cap 1, sequential) vs treatment (A+B, cap 1
       each, group cap 2, parallel), identical bounded tasks, --reps reps,
       llama-swap /metrics every 5 s, nvidia-smi brackets, worker CPU/RAM.

t4 (different inference configurations) is hermetic-only by decision D7; it is
covered by tests/test_verify_config.py, tests/test_pool.py and
tests/test_result_telemetry.py and is deliberately not run against real
workers here.

Honest-measurement rules (safeguards 4/5): job concurrency and inference
request concurrency are reported as separate quantities; tokens/sec is derived
from OpenCode message tokens and labeled as such; the orchestrating session's
own inference shares the thor128-2 backend, so every phase records idle
brackets. No throughput is assumed — only measured.

Preconditions
  * worker servers running:
      systemctl --user status agent-bridge-opencode-worker
      systemctl --user status agent-bridge-opencode-worker2
  * credentials at ~/.config/agent-bridge/bridge.env (WORKER and WORKER2)
  * Qwen4 inference reachable (SSH tunnel 127.0.0.1:8082 -> thor128-2)

Usage (from the repo root):
    .venv/bin/python scripts/e2e_pool_real.py [--only t2,t5,perf] [--reps 2]

--only accepts scenario ids (t1 t2 t5 t6 t7 t8 t9a t9b t10 t11 t12 perf) or
'all'; the default set runs every pool scenario plus perf (t1/t11 are long
legacy re-runs, opt-in). Worktrees, branches, databases, and logs are
preserved for inspection; the run directory is printed at the end.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_opencode_real import (  # noqa: E402
    CREDS_FILE,
    REPO_ROOT,
    Bridge,
    kill_bridge_processes,
    make_disposable_repo,
    read_db,
    run_git,
    systemctl,
)

RUN_ROOT = Path("/tmp/agent-bridge-e2e-pool")

WORKER_A_ID = "thor128-opencode-qwen4"
WORKER_B_ID = "thor128-opencode-qwen4-b"
WORKER_A_URL = "http://127.0.0.1:4098"
WORKER_B_URL = "http://127.0.0.1:4099"
UNIT_A = "agent-bridge-opencode-worker.service"
UNIT_B = "agent-bridge-opencode-worker2.service"
UNREACHABLE_WORKER_ID = "unreachable-test"

GROUP = "qwen4-thor128-2"
MODEL_USED = "thor2/qwen4-35b-a3b"
METRICS_URL = "http://127.0.0.1:8082/metrics"
SSH_TARGET = "nmc220@thor128-2"

SMALL_TIMEOUT = 300.0
MODULE_TIMEOUT = 600.0
FAILURE_TIMEOUT = 240.0
PERF_TIMEOUT = 900.0
IDLE_S = 20.0
TERMINAL_STATES = {"COMPLETED", "FAILED", "CANCELLED"}


# --------------------------------------------------------------------- utils


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def load_bridge_env() -> dict[str, str]:
    values: dict[str, str] = {}
    for line in CREDS_FILE.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.startswith("#"):
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip()
    return values


def port_listening(port: int) -> bool:
    result = subprocess.run(
        ["ss", "-ltnH", f"sport = :{port}"], capture_output=True, text=True, timeout=10
    )
    return bool(result.stdout.strip())


def nvidia_smi_sample() -> dict | None:
    """Best-effort GPU cross-check on thor128-2 (VRAM reports N/A on this SoC)."""
    try:
        result = subprocess.run(
            [
                "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", SSH_TARGET,
                "nvidia-smi --query-gpu=utilization.gpu,temperature.gpu,power.draw "
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=25,
        )
        if result.returncode != 0:
            return None
        util, temp, power = (part.strip() for part in result.stdout.split(","))
        return {
            "gpu_util_percent": float(util),
            "gpu_temp_c": float(temp),
            "gpu_power_w": float(power),
        }
    except Exception:
        return None


class ServerClient:
    """Read-only HTTP client for one OpenCode worker server (Basic auth)."""

    def __init__(self, name: str, url: str, username: str, password: str) -> None:
        self.name = name
        self.url = url.rstrip("/")
        token = base64.b64encode(f"{username}:{password}".encode()).decode()
        self._headers = {"Authorization": f"Basic {token}"}

    def get(self, path: str):
        request = urllib.request.Request(self.url + path, headers=self._headers)
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.load(response)

    def post(self, path: str):
        request = urllib.request.Request(
            self.url + path, method="POST", headers=self._headers
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            body = response.read()
        try:
            return json.loads(body) if body else None
        except Exception:
            return None

    def _sessions(self) -> list:
        payload = self.get("/api/session?limit=200")
        items = payload.get("data") if isinstance(payload, dict) else payload
        return items or []

    def count_sessions(self, job_id: str) -> int:
        title = f"agent-bridge {job_id}"
        return sum(1 for s in self._sessions() if str(s.get("title") or "") == title)

    def wait_active(self, job_id: str, timeout: float = 180.0) -> str:
        """Wait until the job's session exists and its loop is active.

        Mirrors e2e_opencode_real.wait_session_running: /session/status stays
        empty on 1.18.27, so activity is inferred from the message log — an
        assistant message exists and not all assistant turns are completed.
        """
        deadline = time.monotonic() + timeout
        title = f"agent-bridge {job_id}"
        while time.monotonic() < deadline:
            session_id = None
            try:
                sessions = self._sessions()
            except Exception:
                # Server transiently unreachable (e.g. just restarted); keep
                # polling rather than crashing the whole scenario.
                sessions = []
            for session in sessions:
                if str(session.get("title") or "") == title:
                    session_id = str(session["id"])
                    break
            if session_id:
                try:
                    messages = self.get(f"/session/{session_id}/message")
                except Exception:
                    messages = []
                assistants = [
                    m for m in messages
                    if (m.get("info") or {}).get("role") == "assistant"
                ]
                if assistants and not all(
                    ((m.get("info") or {}).get("time") or {}).get("completed")
                    for m in assistants
                ):
                    return session_id
            time.sleep(1.0)
        raise TimeoutError(
            f"session for job {job_id} never became active on {self.name}"
        )

    def wait_healthy(self, timeout: float = 60.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if self.get("/global/health").get("healthy"):
                    return
            except Exception:
                pass
            time.sleep(1.0)
        raise TimeoutError(f"{self.name} did not become healthy within {timeout}s")


_METRIC_RE = re.compile(r"^llamaswap_([a-z_0-9]+)(\{[^}]*\})?\s+([\d.eE+-]+)\s*$")


class MetricsSampler:
    """Background sampler: llama-swap /metrics + worker process stats + host RAM.

    Samples every ``interval`` seconds in a daemon thread; ``window(t0, t1)``
    returns the samples captured inside a wall-clock range.
    """

    def __init__(self, interval: float = 5.0) -> None:
        self._interval = interval
        self._samples: list[dict] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self._interval + 5)

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                sample = self._scrape()
            except Exception:
                continue
            with self._lock:
                self._samples.append(sample)

    def _scrape(self) -> dict:
        sample: dict = {"ts": time.time()}
        try:
            text = urllib.request.urlopen(METRICS_URL, timeout=4).read().decode()
            for line in text.splitlines():
                match = _METRIC_RE.match(line)
                if not match:
                    continue
                name = match.group(1)
                labels = match.group(2) or ""
                if name == "load_average" and 'interval="1m"' not in labels:
                    continue
                sample[name] = float(match.group(3))
        except Exception:
            sample["metrics_error"] = True
        for key, unit in (("proc_a", UNIT_A), ("proc_b", UNIT_B)):
            try:
                pid = int(systemctl("show", "-p", "MainPID", "--value", unit).strip())
                out = subprocess.run(
                    ["ps", "-o", "pcpu=,rss=", "-p", str(pid)],
                    capture_output=True,
                    text=True,
                    timeout=5,
                ).stdout.split()
                sample[key] = {"pid": pid, "pcpu": float(out[0]), "rss_kb": int(out[1])}
            except Exception:
                sample[key] = None
        try:
            out = subprocess.run(
                ["free", "-m"], capture_output=True, text=True, timeout=5
            ).stdout
            for line in out.splitlines():
                if line.startswith("Mem:"):
                    parts = line.split()
                    sample["host_mem_avail_mb"] = (
                        int(parts[6]) if len(parts) > 6 else int(parts[3])
                    )
                    break
        except Exception:
            pass
        return sample

    def window(self, t0: float, t1: float) -> list[dict]:
        with self._lock:
            return [s for s in self._samples if t0 <= s["ts"] <= t1]


def sample_stats(samples: list[dict], key: str) -> dict | None:
    vals = [s[key] for s in samples if isinstance(s.get(key), (int, float))]
    if not vals:
        return None
    return {
        "min": round(min(vals), 2),
        "avg": round(sum(vals) / len(vals), 2),
        "max": round(max(vals), 2),
        "n": len(vals),
    }


def proc_stats(samples: list[dict], key: str) -> dict | None:
    entries = [s[key] for s in samples if s.get(key)]
    if not entries:
        return None
    return {
        "pcpu_max": round(max(e["pcpu"] for e in entries), 1),
        "rss_kb_max": max(e["rss_kb"] for e in entries),
    }


def mean_or_none(vals: list) -> float | None:
    vals = [v for v in vals if v is not None]
    return round(sum(vals) / len(vals), 2) if vals else None


# ------------------------------------------------------------------ env setup


@dataclass
class Env:
    """Disposable per-scenario environment: repo, DB, registry, worktree roots."""

    base: Path
    repo: str
    db: Path
    registry: Path
    root_a: Path
    root_b: Path
    root_u: Path


def make_env(run_root: Path, name: str) -> Env:
    """Create a fresh disposable environment under ``run_root/name``.

    The worktree roots must exist before any job starts (worktrees.py refuses
    to create missing roots), so they are pre-created here. The repo is a
    throwaway git repository; the DB and registry start empty.
    """
    base = run_root / name
    base.mkdir(parents=True, exist_ok=True)
    repo = make_disposable_repo(base)
    root_a = base / "worktrees" / "a"
    root_b = base / "worktrees" / "b"
    root_u = base / "worktrees" / "u"
    for root in (root_a, root_b, root_u):
        root.mkdir(parents=True, exist_ok=True)
    return Env(
        base=base,
        repo=repo,
        db=base / "jobs.db",
        registry=base / "workers.yaml",
        root_a=root_a,
        root_b=root_b,
        root_u=root_u,
    )


def _worker(
    worker_id: str,
    url: str,
    user_env: str,
    pass_env: str,
    root: Path,
    cap: int | None = None,
    group: str | None = None,
    available: bool = True,
) -> dict:
    entry = {
        "worker_id": worker_id,
        "machine": "thor128",
        "worker_type": "opencode-session",
        "adapter": "opencode",
        "available": available,
        "model": "qwen4-35b-a3b",
        "inference_endpoint": "http://127.0.0.1:8082/v1",
        "metadata": {
            "opencode": {
                "url": url,
                "username_env": user_env,
                "password_env": pass_env,
            },
            "worktree": {"root": str(root)},
        },
    }
    if cap is not None:
        entry["max_concurrent_jobs"] = cap
    if group is not None:
        entry["inference_group"] = group
    return entry


def write_registry(
    path: Path, workers: list[dict], groups: list[dict] | None = None
) -> None:
    """Write a disposable registry YAML matching the production shape."""
    lines: list[str] = []
    if groups:
        lines.append("inference:")
        for g in groups:
            lines.append(f"  - group: {g['group']}")
            lines.append(f"    max_concurrent_jobs: {g['max_concurrent_jobs']}")
    lines.append("workers:")
    for w in workers:
        lines.append(f"  - worker_id: {w['worker_id']}")
        lines.append(f"    machine: {w['machine']}")
        lines.append(f"    worker_type: {w['worker_type']}")
        lines.append(f"    adapter: {w['adapter']}")
        lines.append("    available: " + ("true" if w["available"] else "false"))
        if w.get("max_concurrent_jobs") is not None:
            lines.append(f"    max_concurrent_jobs: {w['max_concurrent_jobs']}")
        if w.get("model"):
            lines.append(f"    model: {w['model']}")
        if w.get("inference_endpoint"):
            lines.append(f"    inference_endpoint: {w['inference_endpoint']}")
        if w.get("inference_group"):
            lines.append(f"    inference_group: {w['inference_group']}")
        lines.append("    metadata:")
        oc = w["metadata"]["opencode"]
        lines.append("      opencode:")
        lines.append(f"        url: {oc['url']}")
        lines.append(f"        username_env: {oc['username_env']}")
        lines.append(f"        password_env: {oc['password_env']}")
        lines.append("      worktree:")
        lines.append(f"        root: {w['metadata']['worktree']['root']}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def setup_ab(env: Env, cap_a: int = 1, cap_b: int = 1, group_cap: int = 2) -> None:
    write_registry(
        env.registry,
        workers=[
            _worker(
                WORKER_A_ID, WORKER_A_URL,
                "OPENCODE_BRIDGE_WORKER_USERNAME", "OPENCODE_BRIDGE_WORKER_PASSWORD",
                env.root_a, cap=cap_a, group=GROUP,
            ),
            _worker(
                WORKER_B_ID, WORKER_B_URL,
                "OPENCODE_BRIDGE_WORKER2_USERNAME", "OPENCODE_BRIDGE_WORKER2_PASSWORD",
                env.root_b, cap=cap_b, group=GROUP,
            ),
        ],
        groups=[{"group": GROUP, "max_concurrent_jobs": group_cap}],
    )


def setup_a_only(env: Env, cap_a: int = 1) -> None:
    write_registry(
        env.registry,
        workers=[
            _worker(
                WORKER_A_ID, WORKER_A_URL,
                "OPENCODE_BRIDGE_WORKER_USERNAME", "OPENCODE_BRIDGE_WORKER_PASSWORD",
                env.root_a, cap=cap_a, group=GROUP,
            ),
        ],
        groups=[{"group": GROUP, "max_concurrent_jobs": 2}],
    )


def setup_unreachable(env: Env, port: int) -> None:
    """Registry with real worker A plus a worker pinned to a closed local port."""
    write_registry(
        env.registry,
        workers=[
            _worker(
                WORKER_A_ID, WORKER_A_URL,
                "OPENCODE_BRIDGE_WORKER_USERNAME", "OPENCODE_BRIDGE_WORKER_PASSWORD",
                env.root_a, cap=1, group=GROUP,
            ),
            _worker(
                UNREACHABLE_WORKER_ID, f"http://127.0.0.1:{port}",
                "OPENCODE_BRIDGE_WORKER_USERNAME", "OPENCODE_BRIDGE_WORKER_PASSWORD",
                env.root_u, cap=1,
            ),
        ],
        groups=[{"group": GROUP, "max_concurrent_jobs": 2}],
    )


# --------------------------------------------------------------------- tasks


def note_task(i: int) -> str:
    return (
        f"Create a file note{i}.txt containing exactly the line 'note {i}' and "
        "nothing else. Do not modify any other file. Finish by reporting the file "
        "you created."
    )


STATS_TASK = (
    "Run the shell commands 'uptime', 'free -m', and 'nproc' in the repository "
    "root, and write their combined output verbatim into stats.txt. Do not add "
    "commentary or modify any other file. Finish by reporting the file you created."
)

FIB_TASK = (
    "Create a Python module fib.py defining fib(n: int) -> int implementing the "
    "iterative Fibonacci sequence with fib(0)=0 and fib(1)=1. Create test_fib.py "
    "using unittest with cases for n=0, 1, 2, 10, and 20. Run 'python -m unittest "
    "-v' from the repository root and fix any failures. Finish by reporting a "
    "concise summary of the files you created and the test results."
)

GCD_TASK = (
    "Create a Python module gcd.py defining gcd(a: int, b: int) -> int using the "
    "Euclidean algorithm. Create test_gcd.py using unittest with cases for "
    "(12,18), (270,192), (17,5), and (0,5). Run 'python -m unittest -v' and fix "
    "any failures. Finish by reporting a concise summary."
)

REV_TASK = (
    "Create a Python module revstr.py defining reverse_words(s: str) -> str that "
    "reverses the order of words in a single-spaced string. Create test_revstr.py "
    "using unittest with cases for a normal sentence, a single word, and an empty "
    "string. Run 'python -m unittest -v' and fix any failures. Finish by reporting "
    "a concise summary."
)

ESSAY_TASK = (
    "Write a very detailed, exhaustive essay of at least 2000 words about the "
    "history of distributed systems into essay.md. Do not stop until the file is "
    "complete and well over 2000 words."
)

ADD_TASK = (
    "Create a Python module add_ops.py defining add(a: int, b: int) -> int. "
    "Create test_add_ops.py using unittest with cases for (2,3), (-1,1), (0,0), "
    "and two large values. Run 'python -m unittest -v' and fix any failures. Only "
    "create add_ops.py and test_add_ops.py; do not touch any other file. When the "
    "tests pass, commit your changes to the current git branch with a descriptive "
    "message. Finish by reporting a concise summary."
)

MUL_TASK = (
    "Create a Python module mul_ops.py defining multiply(a: int, b: int) -> int. "
    "Create test_mul_ops.py using unittest with cases for (2,3), (-1,1), (0,0), "
    "and two large values. Run 'python -m unittest -v' and fix any failures. Only "
    "create mul_ops.py and test_mul_ops.py; do not touch any other file. When the "
    "tests pass, commit your changes to the current git branch with a descriptive "
    "message. Finish by reporting a concise summary."
)

PERF_TASKS = [FIB_TASK, GCD_TASK, REV_TASK]


# --------------------------------------------------------------- db helpers


def ts_seconds(iso: str | None) -> float | None:
    if not iso:
        return None
    return datetime.fromisoformat(iso).timestamp()


def job_row(env: Env, job_id: str) -> dict:
    rows = read_db(env.db, "SELECT * FROM jobs WHERE job_id = ?", (job_id,))
    assert rows, f"job {job_id} not found in {env.db}"
    return rows[0]


def worktree_row(env: Env, job_id: str) -> dict | None:
    rows = read_db(env.db, "SELECT * FROM worktrees WHERE job_id = ?", (job_id,))
    return rows[0] if rows else None


def job_logs_text(env: Env, job_id: str) -> str:
    rows = read_db(
        env.db,
        "SELECT level, message FROM job_logs WHERE job_id = ? ORDER BY id",
        (job_id,),
    )
    return " | ".join(r["message"] for r in rows)


def result_json(env: Env, job_id: str) -> dict:
    row = job_row(env, job_id)
    assert row["result"], f"job {job_id} has no result"
    return json.loads(row["result"])


def queue_wait_seconds(env: Env, job_id: str) -> float | None:
    """Time between job creation and dispatch (started_at), in seconds."""
    row = job_row(env, job_id)
    created = ts_seconds(row["created_at"])
    started = ts_seconds(row["started_at"])
    if created is None or started is None:
        return None
    return started - created


# ----------------------------------------------------------------- monitors


async def monitor_jobs(
    bridge: Bridge, job_ids: list[str], timeout: float, total_cap: int | None = None
) -> tuple[dict[str, str], int]:
    """Poll all jobs until terminal; optionally enforce a concurrent-active cap.

    Returns ``(states, max_running)``: ``states`` maps job_id to its final
    state; ``max_running`` is the maximum number of jobs observed in the RUNNING
    state at any single poll. When ``total_cap`` is given, asserts the number of
    *active* jobs (ASSIGNED/RUNNING/CANCEL_REQUESTED — the states that occupy a
    worker slot) never exceeds it on any poll.
    """
    states: dict[str, str] = {}
    max_running = 0
    active_states = {"ASSIGNED", "RUNNING", "CANCEL_REQUESTED"}
    deadline = time.monotonic() + timeout
    timed_out = True
    while time.monotonic() < deadline:
        running = 0
        active = 0
        all_terminal = True
        for job_id in job_ids:
            state = (await bridge.status(job_id)).get("state")
            states[job_id] = state
            if state in active_states:
                active += 1
                if state == "RUNNING":
                    running += 1
            if state not in TERMINAL_STATES:
                all_terminal = False
        max_running = max(max_running, running)
        if total_cap is not None:
            assert active <= total_cap, (
                f"cap violated: {active} active jobs > {total_cap}; states={states}"
            )
        if all_terminal:
            timed_out = False
            break
        await asyncio.sleep(2.0)
    if timed_out:
        raise TimeoutError(
            f"jobs not terminal within {timeout}s; last states: {states}"
        )
    return states, max_running


async def wait_worker_available(
    bridge: Bridge, worker_id: str, timeout: float = 90.0
) -> dict:
    """Poll worker_list until ``worker_id`` reports available; return its status."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        listing = await bridge.tool("worker_list")
        for worker in listing.get("workers", []):
            if worker.get("worker_id") == worker_id and worker.get("available"):
                return worker
        await asyncio.sleep(2.0)
    raise TimeoutError(f"worker {worker_id} not available within {timeout}s")


# --------------------------------------------------------------- scenarios


async def scenario_t2(ctx: "Ctx") -> dict:
    """Two workers run the same job concurrently; both used the inference path."""
    env = ctx.make_env("t2")
    setup_ab(env, cap_a=1, cap_b=1, group_cap=2)
    async with Bridge(env.db, env.base / "bridge.log", env.registry) as bridge:
        resp_a = await bridge.start_job(STATS_TASK, env.repo, WORKER_A_ID)
        resp_b = await bridge.start_job(STATS_TASK, env.repo, WORKER_B_ID)
        job_a, job_b = resp_a["job_id"], resp_b["job_id"]
        assert resp_a["state"] == "RUNNING", f"job_a not RUNNING at submit: {resp_a}"
        assert resp_b["state"] == "RUNNING", f"job_b not RUNNING at submit: {resp_b}"

        states, max_running = await monitor_jobs(
            bridge, [job_a, job_b], MODULE_TIMEOUT, total_cap=2
        )
        assert states[job_a] == "COMPLETED", f"job_a: {states[job_a]}"
        assert states[job_b] == "COMPLETED", f"job_b: {states[job_b]}"
        assert max_running >= 2, f"never observed both RUNNING (max={max_running})"

        # t3: per-job telemetry proves both used the same inference path.
        for jid in (job_a, job_b):
            res = result_json(env, jid)
            assert res.get("model_used") == MODEL_USED, (
                f"{jid}: model_used={res.get('model_used')!r} != {MODEL_USED!r}"
            )
            assert res.get("output_tokens"), f"{jid}: missing output_tokens"

        # Distinct per-worker worktree roots.
        wt_a = worktree_row(env, job_a)
        wt_b = worktree_row(env, job_b)
        assert wt_a and str(env.root_a) in wt_a["path"], f"job_a worktree: {wt_a}"
        assert wt_b and str(env.root_b) in wt_b["path"], f"job_b worktree: {wt_b}"

        # Primary (shared) repo stayed clean — both workers wrote only to worktrees.
        assert run_git(env.repo, "status", "--porcelain") == "", "primary repo dirty"
    return {"job_a": job_a, "job_b": job_b, "max_running": max_running}


async def scenario_t5(ctx: "Ctx") -> dict:
    """Worker-level cap: a second job pinned to a capped worker queues, then drains."""
    env = ctx.make_env("t5")
    setup_a_only(env, cap_a=1)
    async with Bridge(env.db, env.base / "bridge.log", env.registry) as bridge:
        job1 = (await bridge.start_job(note_task(1), env.repo, WORKER_A_ID))["job_id"]
        resp2 = await bridge.start_job(note_task(2), env.repo, WORKER_A_ID)
        job2 = resp2["job_id"]
        assert resp2["state"] == "QUEUED", f"expected job2 QUEUED at submit, got {resp2}"
        logs = job_logs_text(env, job2)
        assert "concurrency cap" in logs, f"job2 missing cap reason: {logs[:300]}"

        states, max_running = await monitor_jobs(
            bridge, [job1, job2], MODULE_TIMEOUT, total_cap=1
        )
        assert states[job1] == "COMPLETED", f"job1: {states[job1]}"
        assert states[job2] == "COMPLETED", f"job2: {states[job2]}"
        assert max_running <= 1, f"worker cap exceeded: max_running={max_running}"

        qw = queue_wait_seconds(env, job2)
        assert qw is not None and qw > 0, f"job2 queue_wait={qw} (expected > 0)"
        # Each job got exactly one session on A (no double dispatch by the sweep).
        assert ctx.a.count_sessions(job1) == 1, f"job1 sessions={ctx.a.count_sessions(job1)}"
        assert ctx.a.count_sessions(job2) == 1, f"job2 sessions={ctx.a.count_sessions(job2)}"
    return {"job1": job1, "job2": job2, "queue_wait": qw, "max_running": max_running}


async def scenario_t6(ctx: "Ctx") -> dict:
    """Shared-endpoint group cap is the only binding constraint (per-worker caps=2)."""
    env = ctx.make_env("t6")
    setup_ab(env, cap_a=2, cap_b=2, group_cap=2)
    async with Bridge(env.db, env.base / "bridge.log", env.registry) as bridge:
        job1 = (await bridge.start_job(STATS_TASK, env.repo, WORKER_A_ID))["job_id"]
        job2 = (await bridge.start_job(STATS_TASK, env.repo, WORKER_B_ID))["job_id"]
        resp3 = await bridge.start_job(STATS_TASK, env.repo, WORKER_A_ID)
        job3 = resp3["job_id"]
        assert resp3["state"] == "QUEUED", f"expected job3 QUEUED (group cap), got {resp3}"
        logs = job_logs_text(env, job3)
        assert "inference group" in logs and "at its cap" in logs, (
            f"job3 missing group-cap reason: {logs[:300]}"
        )

        states, max_running = await monitor_jobs(
            bridge, [job1, job2, job3], MODULE_TIMEOUT, total_cap=2
        )
        assert all(s == "COMPLETED" for s in states.values()), states
        assert max_running <= 2, f"group cap exceeded: max_running={max_running}"
        for jid in (job1, job2, job3):
            n = ctx.a.count_sessions(jid) + ctx.b.count_sessions(jid)
            assert n == 1, f"job {jid} has {n} sessions (expected 1)"
    return {"jobs": [job1, job2, job3], "max_running": max_running}


async def scenario_t7(ctx: "Ctx") -> dict:
    """Saturation -> backpressure: 5 jobs, never more than the group cap active."""
    env = ctx.make_env("t7")
    setup_ab(env, cap_a=1, cap_b=1, group_cap=2)
    async with Bridge(env.db, env.base / "bridge.log", env.registry) as bridge:
        pins = [WORKER_A_ID, WORKER_B_ID, WORKER_A_ID, WORKER_B_ID, WORKER_A_ID]
        job_ids = [
            (await bridge.start_job(STATS_TASK, env.repo, pin))["job_id"]
            for pin in pins
        ]
        early = {jid: (await bridge.status(jid))["state"] for jid in job_ids}
        running_early = [j for j, s in early.items() if s in ("RUNNING", "ASSIGNED")]
        queued_early = [j for j, s in early.items() if s == "QUEUED"]
        assert len(running_early) <= 2, f">2 running at submit: {early}"
        assert len(queued_early) >= 1, f"no backpressure at submit: {early}"

        states, max_running = await monitor_jobs(
            bridge, job_ids, MODULE_TIMEOUT, total_cap=2
        )
        assert all(s == "COMPLETED" for s in states.values()), states
        assert max_running <= 2, f"group cap exceeded: max_running={max_running}"
        for jid in job_ids:
            n = ctx.a.count_sessions(jid) + ctx.b.count_sessions(jid)
            assert n == 1, f"job {jid} has {n} sessions (expected 1)"
        # The many status polls above also demonstrate the bridge stayed
        # responsive throughout saturation.
    return {"jobs": job_ids, "max_running": max_running, "early": early}


async def scenario_t8(ctx: "Ctx") -> dict:
    """Independent cancellation: cancel B's long job while A's job runs to completion."""
    env = ctx.make_env("t8")
    setup_ab(env, cap_a=1, cap_b=1, group_cap=2)
    async with Bridge(env.db, env.base / "bridge.log", env.registry) as bridge:
        job_a = (await bridge.start_job(STATS_TASK, env.repo, WORKER_A_ID))["job_id"]
        job_b = (await bridge.start_job(ESSAY_TASK, env.repo, WORKER_B_ID))["job_id"]
        await asyncio.to_thread(ctx.b.wait_active, job_b, 180.0)

        cancelled = await bridge.cancel(job_b)
        assert cancelled["accepted"] is True, cancelled

        states, _ = await monitor_jobs(bridge, [job_a, job_b], MODULE_TIMEOUT)
        assert states[job_b] == "CANCELLED", f"expected CANCELLED, got {states[job_b]}"
        assert states[job_a] == "COMPLETED", f"expected A COMPLETED, got {states[job_a]}"

        wt = worktree_row(env, job_b)
        assert wt and os.path.isdir(wt["path"]), "cancelled job's worktree must persist"
        await wait_worker_available(bridge, WORKER_B_ID, 60.0)
    return {"job_a": job_a, "job_b": job_b, "worktree": wt["path"]}


def unit_active(unit: str) -> bool:
    """True when the user systemd unit is active (no exception on inactive)."""
    return (
        subprocess.run(
            ["systemctl", "--user", "is-active", "--quiet", unit],
            capture_output=True,
            text=True,
        ).returncode
        == 0
    )


def ensure_branch_committed(worktree: str, base: str, job_id: str) -> None:
    """Reviewer safety net: make sure the worker's changes are committed.

    Workers are instructed to commit, but if one leaves its changes in the
    working tree the reviewer commits them so the branch can be merged.
    """
    ahead = run_git(worktree, "rev-list", "--count", f"{base}..HEAD").strip()
    if ahead and ahead != "0":
        return
    if run_git(worktree, "status", "--porcelain"):
        run_git(worktree, "add", "-A")
        run_git(
            worktree,
            "commit",
            "-m",
            f"agent-bridge {job_id}: worker changes (reviewer commit)",
        )


async def scenario_t9a(ctx: "Ctx") -> dict:
    """Worker restart mid-job: stop B's unit -> explicit FAILED; start -> rerun once."""
    env = ctx.make_env("t9a")
    setup_ab(env, cap_a=1, cap_b=1, group_cap=2)
    try:
        async with Bridge(env.db, env.base / "bridge.log", env.registry) as bridge:
            job = (await bridge.start_job(ESSAY_TASK, env.repo, WORKER_B_ID))["job_id"]
            await asyncio.to_thread(ctx.b.wait_active, job, 180.0)
            log("t9a: stopping worker B unit mid-job")
            systemctl("stop", UNIT_B)

            status = await bridge.wait_terminal(job, FAILURE_TIMEOUT)
            assert status["state"] == "FAILED", f"expected FAILED, got {status}"
            error = status["error"] or ""
            assert error, "failed job must carry an explicit error"
            log(f"t9a: job FAILED with explicit error: {error[:160]}")

            log("t9a: restarting worker B unit")
            systemctl("start", UNIT_B)
            await asyncio.to_thread(ctx.b.wait_healthy, 90.0)
            await wait_worker_available(bridge, WORKER_B_ID, 90.0)
            # Worker B is reachable again; the interrupted job must not have
            # spawned a second session.
            assert ctx.b.count_sessions(job) == 1, "interrupted job must not re-run"

            job2 = (await bridge.start_job(STATS_TASK, env.repo, WORKER_B_ID))["job_id"]
            status2 = await bridge.wait_terminal(job2, MODULE_TIMEOUT)
            assert status2["state"] == "COMPLETED", f"resubmission: {status2}"
            assert ctx.b.count_sessions(job2) == 1, (
                f"resubmission sessions={ctx.b.count_sessions(job2)}"
            )
            old = await bridge.status(job)
            assert old["state"] == "FAILED", f"old job must stay FAILED: {old}"
            return {"job": job, "job2": job2, "error": error[:160]}
    finally:
        if not unit_active(UNIT_B):
            log("t9a: restoring worker B unit")
            systemctl("start", UNIT_B)


async def scenario_t9b(ctx: "Ctx") -> dict:
    """Bridge SIGKILL mid-job: recovery without double dispatch; rerun once."""
    # A prior scenario (t9a) may have just restarted worker B; wait until it is
    # reachable again before dispatching to it.
    await asyncio.to_thread(ctx.b.wait_healthy, 90.0)
    env = ctx.make_env("t9b")
    setup_ab(env, cap_a=1, cap_b=1, group_cap=2)
    bridge1 = Bridge(env.db, env.base / "bridge1.log", env.registry)
    await bridge1.__aenter__()
    try:
        job = (await bridge1.start_job(ESSAY_TASK, env.repo, WORKER_B_ID))["job_id"]
        await asyncio.to_thread(ctx.b.wait_active, job, 180.0)
        pids = kill_bridge_processes(env.db)
        assert pids, "no bridge process found to kill"
        log(f"t9b: SIGKILLed bridge pids {pids}")
    finally:
        await bridge1.__aexit__(None, None, None)

    # A fresh bridge takes over the lease, reconciles the orphaned session, and
    # marks the interrupted job FAILED; the task must be re-submitted explicitly.
    async with Bridge(env.db, env.base / "bridge2.log", env.registry) as bridge2:
        status = await bridge2.wait_terminal(job, FAILURE_TIMEOUT)
        assert status["state"] == "FAILED", f"expected FAILED after crash, got {status}"
        error = status["error"] or ""
        assert "restart" in error.lower(), f"error must explain the restart: {error}"
        assert ctx.b.count_sessions(job) == 1, "crashed job must not re-run"

        job2 = (await bridge2.start_job(note_task(99), env.repo, WORKER_B_ID))["job_id"]
        status2 = await bridge2.wait_terminal(job2, MODULE_TIMEOUT)
        assert status2["state"] == "COMPLETED", f"resubmission: {status2}"
        assert ctx.b.count_sessions(job2) == 1, (
            f"resubmission sessions={ctx.b.count_sessions(job2)}"
        )
        old = await bridge2.status(job)
        assert old["state"] == "FAILED", f"old job must stay FAILED: {old}"
    return {"job": job, "job2": job2, "error": error[:160]}


async def scenario_t10(ctx: "Ctx") -> dict:
    """Unreachable worker endpoint: dispatch fails explicitly; real worker unaffected."""
    if ctx.closed_port is None:
        log("t10: no closed local port available; skipping")
        return {"skipped": "no closed port"}
    env = ctx.make_env("t10")
    setup_unreachable(env, ctx.closed_port)
    async with Bridge(env.db, env.base / "bridge.log", env.registry) as bridge:
        job = (
            await bridge.start_job(note_task(7), env.repo, UNREACHABLE_WORKER_ID)
        )["job_id"]
        status = await bridge.wait_terminal(job, FAILURE_TIMEOUT)
        assert status["state"] == "FAILED", f"expected FAILED, got {status}"
        error = status["error"] or ""
        assert "dispatch failed" in error.lower(), f"unexpected error: {error}"
        log(f"t10: unreachable job FAILED: {error[:160]}")

        # The real worker A is unaffected by the dead endpoint.
        job_a = (await bridge.start_job(note_task(8), env.repo, WORKER_A_ID))["job_id"]
        status_a = await bridge.wait_terminal(job_a, MODULE_TIMEOUT)
        assert status_a["state"] == "COMPLETED", f"worker A unaffected: {status_a}"
    return {"job": job, "job_a": job_a, "error": error[:160]}


async def scenario_t12(ctx: "Ctx") -> dict:
    """Worktree isolation + review + merge: disjoint per-worker diffs, explicit merge."""
    env = ctx.make_env("t12")
    setup_ab(env, cap_a=1, cap_b=1, group_cap=2)
    async with Bridge(env.db, env.base / "bridge.log", env.registry) as bridge:
        job_a = (await bridge.start_job(ADD_TASK, env.repo, WORKER_A_ID))["job_id"]
        job_b = (await bridge.start_job(MUL_TASK, env.repo, WORKER_B_ID))["job_id"]
        states, _ = await monitor_jobs(bridge, [job_a, job_b], MODULE_TIMEOUT)
        assert states[job_a] == "COMPLETED", states
        assert states[job_b] == "COMPLETED", states

        wt_a = worktree_row(env, job_a)
        wt_b = worktree_row(env, job_b)
        assert wt_a and wt_b
        path_a, branch_a, base_a = wt_a["path"], wt_a["branch"], wt_a["base"]
        path_b, branch_b, base_b = wt_b["path"], wt_b["branch"], wt_b["base"]

        # Per-worker roots, distinct branches, shared base commit.
        assert str(env.root_a) in path_a, path_a
        assert str(env.root_b) in path_b, path_b
        assert branch_a != branch_b
        assert base_a == base_b, "worktrees must share the base commit"
        assert base_a == run_git(env.repo, "rev-parse", "HEAD")

        # Content-level isolation: each worker touched only its own module.
        ensure_branch_committed(path_a, base_a, job_a)
        ensure_branch_committed(path_b, base_b, job_b)
        add_files = list(Path(path_a).rglob("add_ops.py"))
        assert add_files, "add_ops.py missing in A's worktree"
        assert not list(Path(path_a).rglob("mul_ops.py")), (
            "A's worktree must not contain mul_ops.py"
        )
        assert "def add(" in add_files[0].read_text()
        b_mul = list(Path(path_b).rglob("mul_ops.py"))
        assert b_mul, "mul_ops.py missing in B's worktree"
        assert not list(Path(path_b).rglob("add_ops.py")), (
            "B's worktree must not contain add_ops.py"
        )
        assert "def multiply(" in b_mul[0].read_text()

        # Explicit reviewer integration: merge both branches into the repo's main.
        run_git(env.repo, "merge", "--no-ff", branch_a, "-m", f"review: merge {branch_a}")
        run_git(env.repo, "merge", "--no-ff", branch_b, "-m", f"review: merge {branch_b}")
        assert (Path(env.repo) / "add_ops.py").exists()
        assert (Path(env.repo) / "mul_ops.py").exists()

        # Independent test run in the merged tree (both modules together).
        test_run = subprocess.run(
            [sys.executable, "-m", "unittest", "-v"],
            cwd=env.repo,
            capture_output=True,
            text=True,
            timeout=120,
        )
        out = (test_run.stdout or "") + (test_run.stderr or "")
        assert test_run.returncode == 0, f"merged tests must pass:\n{out[-1500:]}"
        assert "test_add_ops" in out and "test_mul_ops" in out, (
            f"both test modules must run:\n{out[-800:]}"
        )

        # Branches and worktrees preserved for inspection (never auto-cleaned).
        run_git(env.repo, "rev-parse", "--verify", f"refs/heads/{branch_a}")
        run_git(env.repo, "rev-parse", "--verify", f"refs/heads/{branch_b}")
        wl = run_git(env.repo, "worktree", "list")
        assert path_a in wl and path_b in wl
    return {"job_a": job_a, "job_b": job_b, "path_a": path_a, "path_b": path_b}


# ----------------------------------------------------------------- context


@dataclass
class Ctx:
    """Shared state for one run: run root, sampler, worker clients, options."""

    run_root: Path
    sampler: MetricsSampler
    a: ServerClient
    b: ServerClient
    reps: int = 2
    closed_port: int | None = None
    a_pid_before: int | None = None

    def make_env(self, name: str) -> Env:
        return make_env(self.run_root, name)


# ------------------------------------------------------------- perf (10.2)


def _perf_job_records(env: Env, job_ids: list[str], pins: list[str]) -> list[dict]:
    records = []
    for i, (jid, pin) in enumerate(zip(job_ids, pins)):
        row = job_row(env, jid)
        created = ts_seconds(row["created_at"])
        started = ts_seconds(row["started_at"])
        completed = ts_seconds(row["completed_at"])
        queue_wait = (started - created) if (created and started) else None
        run = (completed - started) if (started and completed) else None
        res = json.loads(row["result"]) if row["result"] else {}
        out_tokens = res.get("output_tokens")
        tps = (out_tokens / run) if (out_tokens and run) else None
        records.append(
            {
                "job_id": jid,
                "worker": row["worker_id"],
                "pinned": pin,
                "task_index": i,
                "state": row["state"],
                "queue_wait_s": round(queue_wait, 1) if queue_wait is not None else None,
                "run_s": round(run, 1) if run is not None else None,
                "output_tokens": out_tokens,
                "tokens_per_s_derived": round(tps, 2) if tps is not None else None,
                "model_used": res.get("model_used"),
            }
        )
    return records


async def _perf_phase(ctx: Ctx, phase: str, rep: int) -> dict:
    """Run one bounded-task phase (baseline=A only; treatment=A+B) for one rep."""
    # A prior phase that timed out would leave orphaned sessions still
    # generating on the shared backend; abort them so this phase's idle
    # baseline and measurements are not contaminated.
    await asyncio.to_thread(cleanup_orphan_sessions, ctx)
    env = ctx.make_env(f"perf-{phase}-r{rep}")
    if phase == "baseline":
        setup_a_only(env, cap_a=1)
        pins = [WORKER_A_ID] * len(PERF_TASKS)
        total_cap = 1
    else:
        setup_ab(env, cap_a=1, cap_b=1, group_cap=2)
        pins = [WORKER_A_ID, WORKER_B_ID, WORKER_A_ID][: len(PERF_TASKS)]
        total_cap = 2

    gpu_idle = nvidia_smi_sample()
    idle_start = time.time()
    await asyncio.sleep(IDLE_S)
    idle_end = time.time()

    async with Bridge(env.db, env.base / "bridge.log", env.registry) as bridge:
        work_start = time.time()
        job_ids = [
            (await bridge.start_job(task, env.repo, pin))["job_id"]
            for task, pin in zip(PERF_TASKS, pins)
        ]
        early = {jid: (await bridge.status(jid))["state"] for jid in job_ids}
        states, max_running = await monitor_jobs(
            bridge, job_ids, PERF_TIMEOUT, total_cap=total_cap
        )
        work_end = time.time()

    assert all(s == "COMPLETED" for s in states.values()), states
    gpu_work = nvidia_smi_sample()

    if phase == "baseline":
        running_early = [j for j, s in early.items() if s in ("RUNNING", "ASSIGNED")]
        assert len(running_early) == 1, f"baseline must run one job at a time: {early}"
        assert max_running == 1, f"baseline must be sequential: max_running={max_running}"
    else:
        assert max_running >= 2, f"treatment should overlap workers: max={max_running}"

    jobs = _perf_job_records(env, job_ids, pins)
    win = ctx.sampler.window(idle_end, work_end)
    idle_win = ctx.sampler.window(idle_start, idle_end)
    wall = work_end - work_start
    total_out = sum(j["output_tokens"] for j in jobs if j["output_tokens"])
    return {
        "phase": phase,
        "rep": rep,
        "env": str(env.base),
        "wall_s": round(wall, 1),
        "max_running": max_running,
        "early": early,
        "jobs": jobs,
        "jobs_per_hour": round(len(jobs) / (wall / 3600), 2) if wall else None,
        "output_tokens_total": total_out,
        "output_tokens_per_hour": round(total_out / (wall / 3600), 1) if wall else None,
        "gpu_idle_nvidia": gpu_idle,
        "gpu_work_nvidia": gpu_work,
        "gpu_util": sample_stats(win, "gpu_util_percent"),
        "gpu_temp_c": sample_stats(win, "gpu_temperature_celsius"),
        "gpu_power_w": sample_stats(win, "gpu_power_draw_watts"),
        "mem_used_bytes": sample_stats(win, "memory_used_bytes"),
        "load_1m": sample_stats(win, "load_average"),
        "proc_a": proc_stats(win, "proc_a"),
        "proc_b": proc_stats(win, "proc_b"),
        "host_mem_avail_mb": sample_stats(win, "host_mem_avail_mb"),
        "idle_gpu_util": sample_stats(idle_win, "gpu_util_percent"),
    }


def _aggregate_perf(phase_results: list[dict]) -> dict:
    jobs = [j for r in phase_results for j in r["jobs"]]
    walls = [r["wall_s"] for r in phase_results]
    total_wall = sum(walls)
    runs = [j["run_s"] for j in jobs if j["run_s"] is not None]
    qws = [j["queue_wait_s"] for j in jobs if j["queue_wait_s"] is not None]
    total_out = sum(r["output_tokens_total"] for r in phase_results)
    gpu_avgs = [r["gpu_util"]["avg"] for r in phase_results if r.get("gpu_util")]
    return {
        "reps": len(phase_results),
        "n_jobs": len(jobs),
        "total_wall_s": round(total_wall, 1),
        "wall_s_per_rep": walls,
        "jobs_per_hour": round(len(jobs) / (total_wall / 3600), 2) if total_wall else None,
        "output_tokens_total": total_out,
        "output_tokens_per_hour": (
            round(total_out / (total_wall / 3600), 1) if total_wall else None
        ),
        "run_s_mean": round(sum(runs) / len(runs), 1) if runs else None,
        "queue_wait_s_mean": round(sum(qws) / len(qws), 1) if qws else None,
        "max_running_per_rep": [r["max_running"] for r in phase_results],
        "gpu_util_per_rep": [r["gpu_util"] for r in phase_results],
        "gpu_util_mean": round(sum(gpu_avgs) / len(gpu_avgs), 1) if gpu_avgs else None,
    }


async def scenario_perf(ctx: Ctx) -> dict:
    """§10.2: baseline (A only, sequential) vs treatment (A+B, parallel), --reps reps."""
    baseline: list[dict] = []
    treatment: list[dict] = []
    for rep in range(1, ctx.reps + 1):
        log(f"perf: rep {rep}/{ctx.reps} — baseline (A only, cap 1, sequential)")
        baseline.append(await _perf_phase(ctx, "baseline", rep))
        log(f"perf: rep {rep}/{ctx.reps} — treatment (A+B, cap 1 each, group 2)")
        treatment.append(await _perf_phase(ctx, "treatment", rep))
    b_agg = _aggregate_perf(baseline)
    t_agg = _aggregate_perf(treatment)
    speedup = inflation = None
    if b_agg["jobs_per_hour"] and t_agg["jobs_per_hour"]:
        speedup = round(t_agg["jobs_per_hour"] / b_agg["jobs_per_hour"], 2)
    if b_agg["run_s_mean"] and t_agg["run_s_mean"]:
        inflation = round(
            (t_agg["run_s_mean"] - b_agg["run_s_mean"]) / b_agg["run_s_mean"] * 100, 1
        )
    notes = [
        "Job concurrency != inference-request concurrency: the Qwen4 backend runs "
        "with --parallel 1, so inference requests serialize regardless of how many "
        "jobs run concurrently.",
        "tokens_per_s_derived = output_tokens / job run time from OpenCode message "
        "token counts; it is not a server-side throughput metric.",
        "The orchestrating session's own inference shares the thor128-2 backend; "
        "idle brackets (idle_gpu_util) characterize background load.",
        "GPU VRAM reports N/A on this integrated SoC; gpu_util/temp/power come from "
        "llama-swap /metrics plus an nvidia-smi bracket.",
    ]
    return {
        "baseline": b_agg,
        "treatment": t_agg,
        "throughput_speedup": speedup,
        "per_job_latency_inflation_pct": inflation,
        "notes": notes,
        "raw_baseline": baseline,
        "raw_treatment": treatment,
    }


# ------------------------------------------------------- legacy re-runs (t1/t11)


def run_legacy_script(script_rel: str, log_path: Path, timeout: float = 3600.0) -> int:
    script = REPO_ROOT / "scripts" / script_rel
    log(f"legacy: running {script_rel} (log: {log_path})")
    result = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=str(REPO_ROOT),
    )
    log_path.write_text(
        result.stdout + "\n--- stderr ---\n" + result.stderr, encoding="utf-8"
    )
    return result.returncode


async def scenario_t1(ctx: Ctx) -> dict:
    log(
        "t1: WARNING — e2e_opencode_real.py's failure scenario temporarily STOPS/"
        "STARTS worker A's unit (restored healthy). Opt-in for this reason."
    )
    log_path = ctx.run_root / "t1_e2e_opencode_real.log"
    rc = await asyncio.to_thread(run_legacy_script, "e2e_opencode_real.py", log_path)
    assert rc == 0, f"e2e_opencode_real.py failed (rc={rc}); see {log_path}"
    return {"script": "e2e_opencode_real.py", "rc": rc, "log": str(log_path)}


async def scenario_t11(ctx: Ctx) -> dict:
    log(
        "t11: WARNING — e2e_concurrent_real.py's failure scenario temporarily STOPS/"
        "RESTARTS worker A's unit (restored healthy). Opt-in for this reason."
    )
    log_path = ctx.run_root / "t11_e2e_concurrent_real.log"
    rc = await asyncio.to_thread(run_legacy_script, "e2e_concurrent_real.py", log_path)
    assert rc == 0, f"e2e_concurrent_real.py failed (rc={rc}); see {log_path}"
    return {"script": "e2e_concurrent_real.py", "rc": rc, "log": str(log_path)}


# ------------------------------------------------------------- orchestration


CANONICAL = [
    "t1", "t2", "t5", "t6", "t7", "t8", "t9a", "t9b", "t10", "t11", "t12", "perf",
]
# t1/t11 are long legacy re-runs that restart worker A's unit — opt-in only.
DEFAULT_SET = ["t2", "t5", "t6", "t7", "t8", "t9a", "t9b", "t10", "t12", "perf"]
SCENARIOS = {
    "t1": scenario_t1,
    "t2": scenario_t2,
    "t5": scenario_t5,
    "t6": scenario_t6,
    "t7": scenario_t7,
    "t8": scenario_t8,
    "t9a": scenario_t9a,
    "t9b": scenario_t9b,
    "t10": scenario_t10,
    "t11": scenario_t11,
    "t12": scenario_t12,
    "perf": scenario_perf,
}


def cleanup_orphan_sessions(ctx: Ctx) -> None:
    """Abort leftover agent-bridge sessions on the workers (best-effort).

    Each scenario uses its own database, so a bridge's startup-reconcile only
    cleans orphans tied to its own DB. Sessions orphaned by a prior scenario or
    by a dispatch/monitor timeout would otherwise keep generating on the shared
    inference backend and contend with (severely slow down) later scenarios.
    Aborting them between scenarios keeps every phase measuring a clean pool.
    """
    for client in (ctx.a, ctx.b):
        try:
            sessions = client._sessions()
        except Exception:
            continue  # worker unreachable; nothing to clean there right now
        for s in sessions:
            if not str(s.get("title") or "").startswith("agent-bridge "):
                continue
            try:
                client.post(f"/session/{s['id']}/abort")
            except Exception:
                pass


def find_closed_port() -> int | None:
    """First local port that is not listening (for the t10 unreachable worker)."""
    candidates = [4096, *range(4090, 4096), *range(4100, 4110)]
    for port in candidates:
        if not port_listening(port):
            return port
    return None


def preflight(ctx: Ctx) -> None:
    ctx.a.wait_healthy(30.0)
    ctx.b.wait_healthy(30.0)
    log(f"preflight: worker A healthy at {WORKER_A_URL}; worker B healthy at {WORKER_B_URL}")
    try:
        urllib.request.urlopen(METRICS_URL, timeout=5).read()
        log("preflight: llama-swap /metrics reachable")
    except Exception as exc:
        raise RuntimeError(f"llama-swap /metrics unreachable: {exc}") from exc
    ctx.closed_port = find_closed_port()
    log(f"preflight: closed port for t10 = {ctx.closed_port}")
    ctx.a_pid_before = int(
        systemctl("show", "-p", "MainPID", "--value", UNIT_A).strip()
    )
    log(f"preflight: worker A MainPID = {ctx.a_pid_before}")


def postflight(ctx: Ctx, protect_a: bool) -> None:
    ctx.a.wait_healthy(30.0)
    ctx.b.wait_healthy(30.0)
    assert unit_active(UNIT_A), "worker A unit must be active"
    assert unit_active(UNIT_B), "worker B unit must be active"
    a_pid = int(systemctl("show", "-p", "MainPID", "--value", UNIT_A).strip())
    if protect_a:
        assert a_pid == ctx.a_pid_before, (
            f"worker A MainPID changed ({ctx.a_pid_before} -> {a_pid}); pool "
            "scenarios must not restart worker A"
        )
        log(f"postflight: workers healthy; worker A MainPID unchanged ({a_pid})")
    else:
        log(
            f"postflight: workers healthy; worker A MainPID = {a_pid} "
            "(t1/t11 selected — worker A restart expected)"
        )


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--only",
        default=None,
        help="comma-separated scenario ids, or 'all' (default: the default set)",
    )
    parser.add_argument(
        "--reps", type=int, default=2, help="repetitions for the perf comparison"
    )
    args = parser.parse_args()

    if args.only is None:
        selected = list(DEFAULT_SET)
    elif args.only.strip().lower() == "all":
        selected = list(CANONICAL)
    else:
        selected = [s.strip() for s in args.only.split(",") if s.strip()]
        unknown = [s for s in selected if s not in SCENARIOS]
        if unknown:
            parser.error(f"unknown scenario ids: {unknown}; valid: {CANONICAL}")

    run_root = RUN_ROOT / datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    run_root.mkdir(parents=True)
    log(f"run dir: {run_root}")
    log(f"selected scenarios: {selected}")

    creds = load_bridge_env()
    ctx = Ctx(
        run_root=run_root,
        sampler=MetricsSampler(interval=5.0),
        a=ServerClient(
            "A", WORKER_A_URL,
            creds["OPENCODE_BRIDGE_WORKER_USERNAME"],
            creds["OPENCODE_BRIDGE_WORKER_PASSWORD"],
        ),
        b=ServerClient(
            "B", WORKER_B_URL,
            creds["OPENCODE_BRIDGE_WORKER2_USERNAME"],
            creds["OPENCODE_BRIDGE_WORKER2_PASSWORD"],
        ),
        reps=args.reps,
    )

    await asyncio.to_thread(preflight, ctx)
    ctx.sampler.start()

    results: dict[str, dict] = {}
    failures: list[str] = []
    try:
        for scenario_id in selected:
            log(f"=== {scenario_id} ===")
            try:
                # Clean slate before each scenario: abort sessions orphaned by a
                # prior scenario/timeout and wait for both workers to be
                # reachable again (one may have just been restarted).
                await asyncio.to_thread(cleanup_orphan_sessions, ctx)
                await asyncio.to_thread(ctx.a.wait_healthy, 60.0)
                await asyncio.to_thread(ctx.b.wait_healthy, 60.0)
                results[scenario_id] = await SCENARIOS[scenario_id](ctx)
                log(f"=== {scenario_id} PASS ===")
            except Exception as exc:
                failures.append(scenario_id)
                results[scenario_id] = {"error": f"{type(exc).__name__}: {exc}"}
                log(f"=== {scenario_id} FAIL: {exc} ===")
                traceback.print_exc()
            (run_root / "results.json").write_text(
                json.dumps(results, indent=2, default=str), encoding="utf-8"
            )
    finally:
        ctx.sampler.stop()
        protect_a = "t1" not in selected and "t11" not in selected
        await asyncio.to_thread(postflight, ctx, protect_a)

    print("\n=== POOL E2E SUMMARY ===")
    for scenario_id in selected:
        status = "FAIL" if scenario_id in failures else "PASS"
        print(f"  {scenario_id:6s} {status}")
    print(f"\ninspect: {run_root}")
    print(f"results: {run_root / 'results.json'}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))