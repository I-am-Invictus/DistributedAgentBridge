# Phase 4F.1 — Production Readiness Review and Deployment Preflight

**Date:** 2026-12-14.
**Type:** Read-only review. No production service, configuration, registration,
inference process, SSH tunnel, or database was modified. The only change to
this repository is this document. No commits, no pushes, no merges.
**Scope:** Phases 3B and 4A–4E accumulated implementation, live infrastructure
on thor128/thor128-2 (read-only), deployment readiness, the safe-integration
gap, the operator workflow, and the Phase 4F.2 plan.

**Finding classification** (used throughout):

| Tag | Meaning |
| --- | --- |
| **Verified** | Confirmed by a command, file, test, or captured output in this review. |
| **Inferred** | Strongly supported by evidence but not directly confirmed. |
| **Unverified** | Could not be confirmed read-only; needs an operator action or a later phase. |
| **Deployment blocker** | Prevents the intended deployment from working. |
| **Non-blocking limitation** | Does not prevent deployment; recorded for awareness or a later phase. |

---

## 1. Executive summary

1. **The accumulated implementation is sound and green.** 562 hermetic tests
   pass (baseline expectation met exactly), exit code 0. No TODO/FIXME
   artifacts, no accidental files in the working tree, `.gitignore` correctly
   excludes `data/`, `parked/`, and caches. **Verified.**
2. **The port 5807 mystery is resolved.** It was the llama-swap-managed
   `qwen4-35b-a3b` model server (dynamically assigned port), preloaded at
   startup and evicted by the 3600 s idle TTL (last unload 2026-12-13
   15:06:22). It is not running now and nothing needs to be done. **Verified**
   (journal evidence in §7).
3. **Production database is at schema v0 with 4 terminal jobs; no active or
   interrupted jobs.** The v0→v3 migration was exercised against a disposable
   copy of the live database: all data preserved, replay-safe. The live
   database was **not** migrated. **Verified.**
4. **The running bridge process is stale.** The legacy MCP bridge holding the
   production lease (pid 33535) was started 2026-12-13 13:04 and therefore runs
   **pre-Phase-4B code** (all 4B–4E source files were modified later that
   day). It is functional but does not contain any Phase 4B–4E behavior.
   **Verified** (process start time vs. source mtimes).
5. **Two genuine deployment blockers for unattended/hierarchical operation:**
   - **B1 — no safe git integration executor.** Integration decisions are
     recorded and authorized, but no code path executes the actual merge.
     Manual integration works today; unattended integration does not.
   - **B2 — the runtime daemon never starts the manager dispatcher.**
     `build_manager_dispatcher` is only called from tests; the daemon has no
     manager wiring. Hierarchical-mode projects are inert under the daemon
     until this is wired (or decisions come only through the manual principal
     interface). Direct mode is unaffected.
6. **The target inference topology is feasible** with ample RAM headroom
   (thor128: 66 GiB available; thor128-2: 75 GiB available). Recommended
   initial deployment in §9. The current state (both workers serialized on
   thor128-2's `--parallel 1` backend) works today and is acceptable for a
   bounded pilot; repointing worker A to the idle dedicated `:8083` instance
   is the recommended first improvement (operator decision, 4A Q1).
7. **ForgeCAD does not exist on thor128** (4A open question Q7 remains
   open). The bounded pilot plan in §12 is ready but blocked on the operator
   providing the repository path.
8. **Minor documentation/surface gaps** (non-blocking): `config/workers.yaml.example`
   referenced by the 4E results does not exist; no MCP tools exist for listing
   projects, milestones, or open escalations (§10, §14).

**Overall assessment:** the system is ready for a **bounded, supervised
deployment** (direct mode, manual integration, manual principal decisions)
after the deployment steps in §15. It is **not** ready for unattended
hierarchical operation until B1 and B2 are resolved (Phase 4F.2, §16).

---

## 2. Regression test results

**Verified.** Executed 2026-12-14 from the repository root:

```
.venv/bin/pytest --collect-only   ->  562 tests collected
.venv/bin/pytest -v --tb=no       ->  562 passed in 73.85s   (exit 0)
```

- Matches the expected baseline of 562 passing tests exactly. **No
  discrepancy.**
- Environment: Python 3.12.3, pytest 9.2.0, pytest-asyncio 1.5.0.
- Two observations, both benign:
  - With `-q` the final summary line is sometimes not emitted (a terminal
    reporting quirk of this pytest version under the suite's socket noise);
    `-v` produces the explicit `562 passed` summary. Exit code 0 in all runs.
  - A `ConnectionResetError` traceback from the hermetic fake-OpenCode
    `socketserver` fixture is printed mid-run (a test client closing a
    connection early). It is fixture noise, not a failure; all tests pass.
- The production database was not touched by any test (tests use
  `tmp_path` databases only).

---

## 3. Accumulated source review

**Verified** by direct inspection of the working tree.

### 3.1 What is accumulated (Phases 3B + 4A–4E)

- **Tracked modifications (23 files, +4,226/−718):** core modules
  (`storage.py` migrations v1–v3, `service.py` ownership/recovery/manager
  wiring, `server.py` 22 MCP tools, `models.py` task states + error
  classification, `jobs.py`, `scheduler.py`, `config.py`, `adapters/`),
  `config/workers.yaml` (inference groups + worker B), docs, and the two
  real-E2E scripts.
- **Untracked new code:** `src/agent_bridge/runtime/` (4C daemon: protocol,
  transport, daemon, client), `src/agent_bridge/manager/` (4D/4E: 16 modules),
  `tasks.py`/`taskstore.py` (4B task layer), `adapters/session_driver.py`
  (extracted session engine), `scripts/principal_cli.py`, four runtime/manager
  shell scripts, `deploy/` (2 unit templates), 2 example env files, 12 new
  hermetic test files + `tests/integration/` (3 process-level suites), and all
  phase documentation.
- `parked/phase-3b-remote/` holds superseded Phase 3B remote-execution
  material (per ADR-0001) and is gitignored by design.

### 3.2 Cleanliness checks

- No `TODO`/`FIXME`/`XXX`/`HACK` markers in `src/`. **Verified.**
- Ignored paths are exactly the intended ones (`.venv/`, caches, `data/`,
  `parked/`, `__pycache__/`). No stray binaries or large artifacts.
  **Verified.**
- No incomplete implementations found beyond the two documented blockers
  (B1 git executor — documented in 4E §8; B2 dispatcher wiring — see §8.3).
- Interface consistency: the runtime operation registry (22 operations)
  mirrors the MCP tool surface 1:1 (parity tests green); CLI subcommands
  mirror the principal/cost tools. **Verified** (tests + source).

### 3.3 Inconsistencies found (non-blocking)

1. **`config/workers.yaml.example` is referenced but does not exist**
   (`docs/phase-4e-results.md` §2.8 and §9 step 5). The `cost:` and
   `integration_auth:` config sections it would document exist in code and
   tests, but there is no example file. **Non-blocking limitation.** Fix in
   4F.2 (§16).
2. **Stale infrastructure claims in older docs:** the 4A/4B docs describe the
   `:8082` SSH tunnel as "unsupervised"; it is now a supervised systemd user
   unit (`qwen4-tunnel.service`, `Restart=always`). **Verified**; docs are
   historical records and were not edited in this phase.
3. The 4B doc's expectation that the production DB "will migrate on the next
   real bridge startup with 4B code" has not occurred yet, because the
   running bridge predates 4B (§5.4). **Verified.**

### 3.4 Recommended Git checkpoint and commit organization (NOT executed)

The working tree mixes Phase 3B and 4B–4E changes **inside the same core
files** (`service.py`, `storage.py`, `server.py`, `config.py`, `models.py`
carry changes from several phases). A clean per-phase split would require
`git add -p` surgery with no functional benefit. Recommended organization
(operator executes after review; nothing is committed here):

1. `docs: phase records, ADR-0001, 4A design, runtime-ops doc` —
   `docs/` (all phase docs, adr/, runtime-daemon.md, cost-first
   orchestration), excluding this readiness doc if preferred as a separate
   final commit.
2. `config+deploy: runtime/manager templates and example env files` —
   `deploy/`, `config/manager.example.env`, `config/runtime.example.env`,
   `config/workers.yaml`.
3. `scripts: runtime launch/health, daemon-mode launcher, principal CLI,
   verify_worker_config, e2e scripts` — `scripts/`.
4. `src: Phases 3B+4B–4E core implementation` — all of `src/agent_bridge/`
   (one commit; the phases are interleaved in these files and split only
   with artificial effort).
5. `tests: Phases 3B+4B–4E suites` — all new/modified tests.
6. `chore: gitignore (parked/), AGENTS.md, pyproject console script` —
   `.gitignore`, `AGENTS.md`, `pyproject.toml`.

Alternative: a single checkpoint commit
`feat: Phases 3B–4E — durable tasks, runtime daemon, manager, principal
interface` is also defensible and loses nothing material. **Recommendation:**
options 1–6 for reviewability; the operator decides. No push is proposed
(the branch is 4 commits ahead of `origin/main`; pushing remains a separate
explicit decision).

---

## 4. Current Git state

**Verified** (`git status`, `git log`, `git remote -v`):

- Branch `main`, **4 commits ahead** of `origin/main`
  (`origin` = `git@github.com:I-am-Invictus/DistributedAgentBridge.git`).
- Last commits (all 2026-12-12): `11876ce` primary agent orchestration,
  `537e95c` isolated OpenCode worker execution, `6fd4de1` OpenCode worker
  adapter, `fe2951c` bridge foundation, `dd5f353` initial commit.
- **Staged:** none. **Unstaged:** 23 modified tracked files. **Untracked:**
  ~45 paths (all Phase 3B/4A–4E deliverables listed in §3.1). **Stash:** none.
- No merges, no reverts, no accidental branch state.

---

## 5. Actual infrastructure inventory (thor128)

All findings below are **Verified** by read-only inspection
(`ps`, `ss`, `systemctl --user`, `free`, `df`, `nvidia-smi`, journal, config
files) on 2026-12-14. Credentials were not printed.

### 5.1 Services and processes

| Service | Unit | State | Port | Process (pid) | Notes |
| --- | --- | --- | --- | --- | --- |
| Primary OpenCode server | `opencode-serve.service` | active | **4097** (bound `0.0.0.0`) | opencode 33220 | Serves the operator's primary session; ~2 GB RSS, 50% CPU at review time |
| Worker A OpenCode server | `agent-bridge-opencode-worker.service` | active | **4098** (loopback) | opencode 2297 | Isolated XDG `agent-bridge-worker`; `Restart=always`; responds 401 without creds (up) |
| Worker B OpenCode server | `agent-bridge-opencode-worker2.service` | active | **4099** (loopback) | opencode 2300 | Isolated XDG `agent-bridge-worker2`; `Restart=always`; responds 401 (up) |
| Manager OpenCode server | `agent-bridge-manager.service` (template) | **not installed** | 4100 free | — | 4D template only |
| Runtime daemon | `agent-bridge-runtime.service` (template) | **not installed** | 4310 free | — | 4C template only |
| llama-swap (thor128) | `llama.service` (system) | active | **8080** (all interfaces) | llama-swap 1991 | Config `/etc/llama-swap/config.yaml`; all models currently **unloaded** (lazy-load, TTL 3600 s) |
| Dedicated worker-A inference | `qwen4-worker-a-inference.service` | active | **8083** (loopback) | llama-server 28506 | Qwen4-35B-A3B UD-Q4_K_M, `--parallel 2`, `--ctx-size 524288`, draft-mtp; ~12.4 GB RSS; **zero prompt tokens processed** (idle, unused) |
| SSH tunnel to thor128-2 | `qwen4-tunnel.service` | active | **8082** (loopback) | ssh 24762 | `-L 127.0.0.1:8082:127.0.0.1:8081 nmc220@thor128-2`; `BatchMode`, `ExitOnForwardFailure`, ServerAlive 30/3; **systemd-supervised** (`Restart=always`) — supersedes the "unsupervised" note in 4A/4B docs |
| Legacy bridge (production) | — (MCP stdio child of 4097) | running | n/a | agent-bridge 33535 | Holds the production DB lease (heartbeat current); **pre-4B code** (§5.4) |
| Dormant bridge peers | — | running | n/a | agent-bridge 67304, 67616 | Children of 4097; earlier MCP sessions; idle, no lease (**Inferred** dormant; harmless) |
| opencode-web | `opencode-web.service` | inactive/disabled | — | — | Unrelated to the bridge |
| opencode-model-sync | unit + timer | service dead, timer waiting | — | — | Syncs opencode model list from llama-swap; benign |

Other listeners on thor128 (not bridge-related): 8000, 20241 (loopback),
5201, 6566 (all interfaces), tailscale 443/8443. **Ports 4100 and 4310 are
free** (no listener, connection refused). **Verified.**

### 5.2 Resources

- **RAM:** 122 GiB total, 56 GiB used, **66 GiB available**; swap 2 GiB
  (106 MiB used).
- **Disk (/):** 936 GiB, 437 GiB used, **453 GiB available** (50%).
- **GPU:** NVIDIA Thor (integrated; `nvidia-smi` reports memory N/A — GPU
  memory is system RAM). GPU utilization 0% at review time. Load average
  ~5.2 (the primary OpenCode server is the main consumer).
- **Inference parallelism (actual):**
  - thor128-2 llama-swap `qwen4-35b-a3b`: **`--parallel 1`**, ctx 262144
    (currently loaded on internal port 5800, ~13.7 GB RSS).
  - thor128 dedicated `:8083`: **`--parallel 2`**, ctx 524288 (loaded, idle).
  - thor128 llama-swap `:8080` `qwen4-35b-a3b`: `--parallel 2`, ctx 524288
    (unloaded; lazy-loads on request, TTL-unloads after 3600 s idle).
  - Registry inference group `qwen4-thor128-2`: **cap 2 jobs** across both
    workers (scheduler-enforced). Worker A default cap 2, worker B cap 1.

### 5.3 Active engineering jobs

- **None.** The production database holds 4 jobs, all terminal: 2 COMPLETED
  and 2 FAILED (the FAILED pair are the historical destructive-restart
  losses recorded in the 4A audit; both on `solidcraft`). The lease holder
  is idle. **Verified** (read-only DB query).

### 5.4 The running bridge is stale

- Lease holder pid 33535 started **2026-12-13 13:04:15**. The Phase 4B–4E
  source files carry later mtimes (e.g. `runtime/daemon.py` 16:49,
  `manager/dispatcher.py` 19:30, `storage.py` 21:56, `service.py` 22:48,
  `server.py` 22:59 — all 2026-12-13). The process therefore runs
  **pre-4B code**: it has not migrated the DB (still v0), has no daemon/
  manager/principal behavior, and writes leases without the 4C `role` field
  (observed). **Verified.**
- Consequence: the production MCP surface currently behaves as Phases 1–3B.
  That is stable and supported, but it means **no 4B–4E behavior is live
  until the OpenCode session (or its MCP server) is restarted** — an operator
  action, not a review action.

---

## 6. Actual worker inference mappings

**Verified** by comparing the registry (`config/workers.yaml`), each worker
server's own `opencode.json`, the systemd units, and live connections.

### 6.1 Implementation workers (real)

| Worker | OpenCode server | Model | Inference path (actual) | Registry matches? |
| --- | --- | --- | --- | --- |
| `thor128-opencode-qwen4` (A) | 4098, unit `agent-bridge-opencode-worker`, XDG `agent-bridge-worker` | `thor2/qwen4-35b-a3b` | provider baseURL `http://127.0.0.1:8082/v1` → SSH tunnel → thor128-2:8081 → llama-swap → qwen4 llama-server (**parallel 1**, ctx 262144) | Yes (`inference_endpoint: 8082`, group `qwen4-thor128-2`) |
| `thor128-opencode-qwen4-b` (B) | 4099, unit `agent-bridge-opencode-worker2`, XDG `agent-bridge-worker2` | `thor2/qwen4-35b-a3b` | identical path (8082 tunnel → thor128-2) | Yes |

- **Both workers share one serialized backend** (thor128-2, parallel 1).
  Phase 3B measured 0.71× baseline throughput for two workers on this
  configuration. The registry group cap (2) is therefore headroom above the
  backend's real parallelism — a known, documented trade-off (4A D5).
- The dedicated thor128 `:8083` instance (parallel 2) is **running but
  referenced by no worker config** — consistent with the 4B finding; it is
  the intended target for worker A under the brief's topology (§9).
- Live connection evidence at review time: the primary OpenCode server
  (4097) held an established connection to `127.0.0.1:8082` (this session's
  inference path). `:8083` had no clients and `prompt_tokens_total = 0`.

### 6.2 Mock registry entries (not implementation workers)

- `thor128-2-qwen4` — **mock adapter, `available: true`**. Not an inference
  resource; dispatching to it would produce mock results.
- `orin-1-qwen4`, `orin-2-qwen4` — mock, `available: false`.
- **Risk (non-blocking):** the available mock entry can appear in
  `worker_list` output and be selected accidentally. Recommendation: set
  `available: false` or remove (4A Q6) — operator decision, not made here.

### 6.3 thor128-2 inventory (inference-only)

**Verified** over read-only SSH:

- llama-swap on `127.0.0.1:8081` (system `llama.service`); config
  `/etc/llama-swap/config.yaml`: single model `qwen4-35b-a3b`,
  **`--parallel 1`**, ctx 262144, preloaded on startup, TTL 3600 s.
  Currently loaded (internal port 5800, ~13.7 GB RSS) — serving the tunnel.
- **No OpenCode servers, no bridge, no agent processes.** Confirms
  thor128-2 is inference-only, as intended.
- RAM: 122 GiB total, 46 GiB used, **75 GiB available**; swap unused.
- Disk: 262 GiB used, **627 GiB available**.
- Load average ~3.2. Other listeners (8080/8188 python, 5201, 6566) are
  unrelated services.

---

## 7. Port 5807 investigation

**Resolved — Verified** from `journalctl -u llama.service`:

```
Dec 13 12:16:27  preloading model: qwen4-35b-a3b
Dec 13 12:20:23  <qwen4-35b-a3b> Health check passed on http://localhost:5807/health
Dec 13 13:20:23  <qwen4-35b-a3b> Unloading model, TTL of 3600s reached
Dec 13 14:06:01  <qwen4-35b-a3b> Health check passed on http://localhost:5807/health
Dec 13 15:06:22  <qwen4-35b-a3b> Unloading model, TTL of 3600s reached
```

- **What it was:** the llama-swap-managed `qwen4-35b-a3b` model server.
  llama-swap assigns model-server ports dynamically; 5807 was the port it
  chose. Same model and same flags as the dedicated 8083 instance because
  both derive from the same Qwen4 launch parameters (`base2` macro).
- **Process ID / owner / parent / service:** it was a child of
  `llama.service` (llama-swap, pid 1991, user nmc220) — **no longer running**.
- **Current state:** no listener on 5807 in any state, no process mentioning
  it, and `GET /models` on 8080 reports **all models unloaded**. The model
  was evicted by the 3600 s idle TTL at 15:06:22 on Dec 13 and has not been
  requested since (nothing uses the `:8080` default alias right now).
- **Redundant?** No — it is simply gone, and its lifecycle is normal
  llama-swap behavior (preload + TTL eviction). The 4A open question Q2 can
  be closed. **Recommendation: nothing to do.** Do not restart it; if the
  primary session's default model (`thor/qwen4-35b-a3b` → `:8080`) is used,
  llama-swap will lazy-load it on demand, which is the intended design.
- Note: the 4E document's statement "port 5807's process is unchanged" was
  true as of 2026-12-13; the process exited afterwards via TTL eviction,
  outside any phase activity.

---

## 8. Memory, inference capacity, and target topology

### 8.1 Capacity facts

- thor128: **66 GiB available**; a resident Qwen4 instance costs ~12.4 GB
  (weights, RSS) plus KV cache that grows with context (ctx 524288 is the
  configured maximum; real usage is far lower for typical jobs). **Inferred**
  from RSS measurement + llama.cpp behavior; not load-tested here.
- thor128-2: **75 GiB available**; one Qwen4 instance (~13.7 GB RSS,
  parallel 1, ctx 262144) currently resident.
- Both machines are NVIDIA Thor integrated-GPU systems: **separate inference
  processes on the same machine share one GPU/compute and memory bandwidth**
  — they do not provide independent compute capacity. Only the two *machines*
  are independent. **Verified** (nvidia-smi reports unified memory; the
  Phase 3B measurement already showed serialized-backend scaling limits).

### 8.2 Topology feasibility (brief §5)

The intended topology is **feasible**:

- thor128: primary 4097 (running) + runtime daemon 4310 (port free, template
  ready) + manager 4100 (port free, template ready) + manager inference via
  8080 (llama-swap, lazy-load) + worker A 4098 (running) + worker A inference
  via 8083 (**already running**, idle).
- thor128-2: worker B inference only (already the case; tunnel 8082→8081
  supervised and healthy).
- RAM headroom is ample on both machines for every combination discussed.

### 8.3 Contention analysis (local manager vs. worker A on thor128)

- Manager (`:8080`) and worker A (`:8083`) would be **two separate Qwen4
  processes on the same GPU**: ~25 GB combined weights, shared compute.
  Manager invocations are event-triggered bursts (debounced batches); worker
  A is sustained implementation work. When they overlap, they queue on the
  same GPU — real but bounded contention; neither starves the other
  indefinitely because manager bursts are short and batched.
- **Sharing a single backend on thor128** (e.g. both workers + manager on
  llama-swap `:8080`, parallel 2): saves ~12 GB versus running 8083+8080
  simultaneously and removes one process, but (a) serializes manager + two
  workers on one parallel-2 slot — materially lower useful throughput under
  parallel work; (b) makes `:8080` a single point of failure that also backs
  the primary session's default model; (c) interacts with TTL eviction for
  long-running jobs (**Unverified** — TTL is idle-based, active requests
  presumably keep the model alive, but this was not load-tested).
- **Recommendation:** do **not** consolidate. Adopt the brief's split:
  worker A → dedicated `:8083` (already provisioned), worker B → thor128-2
  (independent machine), manager → lazy-loaded `:8080` (zero resident memory
  when idle — the most cost-efficient choice for an event-driven consumer).
  The ~12 GB saved by consolidation is not worth the throughput and
  robustness loss given 66 GiB available.
- **Interim position:** the *current* topology (both workers via the tunnel)
  is fully functional today and adequate for a bounded pilot with ≤2
  concurrent tasks (group cap). Repointing worker A to `:8083` requires
  editing worker A's `opencode.json` (baseURL 8082→8083) + restarting worker
  A's unit + updating the registry's expected `inference_endpoint` (used by
  `scripts/verify_worker_config.py`) — a production change reserved for
  4F.2 with operator approval (4A Q1/Q5).

### 8.4 Inference-group semantics note

After repointing worker A to `:8083`, the two workers no longer share a
physical backend; the `qwen4-thor128-2` group cap (2) remains a valid global
job cap but its name becomes misleading. Non-blocking; rename or re-document
in 4F.2 if the repoint happens.

---

## 9. Recommended target deployment

**Recommended initial deployment (simplest reliable, cost-efficient):**

| Component | Host | Port | Inference | Status |
| --- | --- | --- | --- | --- |
| Primary OpenCode session | thor128 | 4097 | `thor` → 8080 (lazy) and/or `thor2` → 8082 | running |
| Runtime daemon | thor128 | 4310 (loopback) | n/a (deterministic) | deploy from template (§15) |
| Engineering manager | thor128 | 4100 (loopback) | `:8080` llama-swap (lazy, TTL-evicted) | deploy after 4F.2 wires the dispatcher (B2); optional for the first pilot |
| Worker A | thor128 | 4098 | `:8083` dedicated (after Q1 approval) — interim: 8082 tunnel | running |
| Worker B | thor128 | 4099 | thor128-2 via supervised tunnel 8082→8081 | running |
| thor128-2 | — | 8081 (llama-swap) | Qwen4 parallel 1 | inference-only (correct) |

Rationale:
- Every piece already exists except the two systemd units (templates ready)
  and two env files (to be created by the operator).
- Cost-first: the runtime is inference-free; the manager's lazy-loaded
  backend costs nothing when idle; no automatic external API path exists.
- Throughput: two independent machines for implementation work; the only
  serialization is the manager burst vs. worker A on thor128's shared GPU,
  which is acceptable for event-driven management.
- The topology does **not** change during this review; the worker-A repoint
  is an explicit 4F.2 operator decision.

---

## 10. Production database readiness

All checks were **read-only** (`mode=ro` URI, plus a disposable copy).

### 10.1 Current state

- **Schema version: 0** (`PRAGMA user_version = 0`). Tables: `jobs`,
  `job_logs`, `worktrees`, `sqlite_sequence` only.
- **Jobs: 4** — 2 COMPLETED, 2 FAILED (historical; the FAILED pair are the
  destructive-restart losses documented in 4A §2/§3.3). **No active,
  interrupted, or running jobs.** No jobs carry `error_class` (column does
  not exist yet at v0; new failures will be classified after migration).
- **Worktrees: 4 rows** (all `solidcraft`, `removed_at = NULL` — preserved
  per policy). Worktree directories exist under
  `~/.local/share/agent-bridge/worktrees/`.
- **Size:** main DB 32 KiB + WAL 390 KiB + SHM 32 KiB. Trivial.
- The lease file `data/agent_bridge.db.lease` is **live** (heartbeat current,
  pid 33535, TTL 60 s) — the stale legacy bridge (§5.4).

### 10.2 Migration requirements

- The current code migrates **v0 → v3 automatically and additively** on the
  next startup with 4B+ code (`JobStore.__init__` → `_migrate`).
- **Exercised on a disposable copy of the live database** (sqlite backup API
  → `/tmp/opencode/migtest/prod_copy.db` → `JobStore`): result
  `user_version = 3`, all 21 tables created, **4 jobs / 20 job_logs /
  4 worktrees preserved byte-for-byte**, `error_class` + `task_id` columns
  added to `jobs`, re-initialization (replay) is a no-op. **Verified.**
- The live database was **not** migrated (hard constraint respected).
- Compatibility: the migration is forward-only; a database at v3 is rejected
  by pre-4B code only in the sense that pre-4B code ignores `user_version`
  entirely (it would run against the v3 schema with unknown extra tables —
  **Unverified** and not recommended; see rollback below).

### 10.3 Backup and rollback procedures (prepared, NOT executed)

**Backup (before first migration / before any 4F.2 deployment step):**

```bash
mkdir -p data/backup-$(date +%F)
.venv/bin/python - <<'EOF'
import sqlite3, datetime
dst_path = f"data/backup-{datetime.date.today()}/agent_bridge.db"
src = sqlite3.connect("file:data/agent_bridge.db?mode=ro", uri=True)
dst = sqlite3.connect(dst_path)
src.backup(dst)          # consistent snapshot incl. WAL content
dst.close(); src.close()
print("backup written:", dst_path)
EOF
chmod 444 data/backup-*/agent_bridge.db
```

(The running bridge must keep WAL mode; the backup API is the safe path.
A plain `cp` of the three files while the bridge is live is acceptable only
if all three are copied together and the bridge is then stopped.)

**Rollback:**

- *Code rollback only (staying on v3 schema):* stop the daemon/MCP server,
  revert the checkout, restart. Safe for 4B+ code (v3 is the current
  version). The 4C doc's "rollback is a configuration change" remains true
  within 4B+ code.
- *Rollback to pre-4B code:* **requires restoring the backup** (stop all
  bridge processes → replace `data/agent_bridge.db` with the backup → remove
  `-wal`/`-shm` sidecars → restart). Do not rely on old code running against
  a migrated database. **This is the answer to the brief's question: yes,
  rollback to pre-migration code requires database restoration, not merely
  reverting source.**

---

## 11. Runtime deployment readiness

### 11.1 Artifact review (all present and internally consistent)

| Artifact | Path | State |
| --- | --- | --- |
| Daemon unit template | `deploy/agent-bridge-runtime.service` | Complete: `Type=exec`, env file, `Restart=on-failure`, `TimeoutStopSec=30`, `KillSignal=SIGTERM`, loopback hardening (`NoNewPrivileges`, `ProtectSystem=full`, `PrivateTmp`) |
| Runtime env example | `config/runtime.example.env` | Complete: token (required, fail-closed), host 127.0.0.1, port 4310 |
| Launch script | `scripts/run-runtime.sh` | Sources env file, execs `agent-bridge-runtime` console script |
| Health check | `scripts/runtime-health.sh` | Bearer-token `/health` + `/ready`, exit 0/1 |
| Daemon-mode MCP launcher | `scripts/run-bridge-daemon-mode.sh` | `agent-bridge --mode daemon`, sources runtime env |
| Manager unit template | `deploy/agent-bridge-manager.service` | Complete: port 4100, isolated XDG dirs, own credentials, loopback |
| Manager env examples | `config/manager.example.env` | Bridge-side creds + `manager:` registry-section shape documented |

**Verified by source review.** Entry points, config requirements, ownership
enforcement (lease with `role`, fail-closed second-daemon refusal, read-only
peers, fencing), authentication (bearer token on every endpoint including
`/health`), loopback binding (default), health/readiness endpoints, startup
ordering (ownership → transport → recovery → readiness), graceful shutdown
(SIGTERM → exit 0, worker sessions preserved), recovery (collect-or-reattach),
MCP compatibility (byte-identical tool surface in both modes), and failure
behavior when the daemon is unavailable (clean `RuntimeUnavailableError`,
**no silent fallback**) are all implemented and covered by the 562-test suite.

### 11.2 Deployment gaps found

1. **`~/.config/agent-bridge/runtime.env` does not exist** (directory holds
   only `bridge.env`, `worker-serve.env`, `worker2-serve.env`). The daemon
   refuses to start without a token — by design. Operator must create it.
   **Verified** (directory listing).
2. **`manager-serve.env` and the bridge-side manager env do not exist**; the
   manager server and `manager:` registry section are not deployed. Expected
   (4D is template-only), but relevant if the manager is part of the first
   deployment. **Verified.**
3. **B2 — the daemon does not start the manager dispatcher.**
   `BridgeService.build_manager_dispatcher` is called only from tests
   (`tests/test_server.py`, `tests/test_phase4e_simulation.py`);
   `runtime/daemon.py` contains no manager/dispatcher references at all.
   Consequence: under the daemon, hierarchical-mode projects receive no
   manager decisions; only the manual principal path (`principal_submit`)
   applies decisions. Direct mode is unaffected. **Deployment blocker for
   hierarchical operation; non-blocking for direct mode.** Verified
   (grep + source).
4. **Lease conflict on deployment:** the stale legacy bridge (pid 33535)
   holds a live bridge-role lease. A daemon-role service treats *any* live
   lease as a startup conflict (`OwnershipConflictError`, exit 1). Therefore
   **the legacy bridge must be stopped (restart the primary OpenCode session
   or its MCP server) before the daemon can start.** With current (4E) code
   the reverse is graceful: a legacy server finding a live daemon lease
   becomes a read-only peer. **Verified** (4C design + source; the running
   pre-4B bridge predates the role field and would not honor a daemon lease —
   another reason to restart it first).
5. **Primary session MCP registration still points at legacy mode**
   (`~/.config/opencode/opencode.jsonc` registers
   `scripts/run-bridge.sh`, timeout 30000). Switching to daemon mode is an
   operator config edit (`scripts/run-bridge-daemon-mode.sh --runtime-url
   http://127.0.0.1:4310`). **Verified.**

---

## 12. Real-worker validation plan (Phases 4B–4E)

### 12.1 Outstanding real tests and their safety

| Script / scenario | Covers | Production impact | Window |
| --- | --- | --- | --- |
| `e2e_opencode_real.py` — success, cancel, failure_server_stop | worker execution success; cancellation; explicit failure | Disposable /tmp repo + own bridge process; uses worker A + real local inference; **no production service restarts** | Any time |
| `e2e_opencode_real.py` — bridge_crash | crash + collect/reattach recovery (4B semantics; updated expectations, **never re-executed**) | Same as above; kills only its own bridge process | Any time |
| `e2e_concurrent_real.py` — concurrent, conflict, cancel, mcp-loss, restart | two-worker concurrency; merge conflict; MCP loss; session restart reattachment | Disposable repos/DBs; own bridge processes; uses workers A+B; no unit restarts | Any time |
| `e2e_concurrent_real.py` — **failure** | worker server dies mid-job | **Stops and restarts the production worker unit `agent-bridge-opencode-worker` (4098)** | **Maintenance window required** |
| `e2e_daemon_real.py` — success, detach, crash | daemon-mode MCP; client termination does not cancel; daemon SIGKILL + reattach (4C) | Spawns its **own** daemon subprocess on a disposable port/DB; uses worker A; installs nothing | Any time (key 4C validation) |
| `e2e_pool_real.py` — t1–t12 + perf | full 3B pool matrix; t9a **restarts worker B's unit** | Disposable registry/DB/repos; t9a touches production worker B unit | **Maintenance window** (or run with `--only` excluding t9a) |

All scripts use disposable resources under `/tmp`, their own databases, and
never touch the production lease, the production registry, or important
repositories (verified from docstrings + scenario code). Inference is local
(free); no paid API is involved.

### 12.2 Recommended exact sequence

1. **Hermetic suite** (done): `.venv/bin/pytest` → 562 passed.
2. **Daemon E2E** (highest value, no maintenance window):
   `.venv/bin/python scripts/e2e_daemon_real.py` — validates 4C lifetime
   decoupling, crash reattach, and the daemon transport against the real
   worker. Expect ~10–20 min (three scenarios, real inference).
3. **Single-worker E2E**: `.venv/bin/python scripts/e2e_opencode_real.py` —
   validates the legacy path end-to-end with updated 4B crash expectations.
4. **Concurrent E2E without the failure scenario**:
   `.venv/bin/python scripts/e2e_concurrent_real.py --only concurrent,conflict,cancel,mcp-loss,restart`.
5. **Maintenance window** (coordinate; no active jobs — confirmed none):
   `scripts/e2e_concurrent_real.py --only failure` and
   `scripts/e2e_pool_real.py` (full matrix incl. t9a worker-B unit restart).
6. **Manager/principal live trial** (only after B2 is resolved or with the
   manual principal path): full principal loop against the live daemon via
   `scripts/principal_cli.py --runtime-url http://127.0.0.1:4310 --token …`
   in a disposable repo (4E §9 step 6).
7. Record results in `docs/phase-4f-results.md` (4F.2 deliverable).

Steps 2–4 can run while production services stay up; they consume worker
capacity and local inference only. Steps 5–6 need the operator.

---

## 13. Git integration blocker analysis

### 13.1 What is implemented (Verified)

- **Review gate:** `TaskManager.record_review` (approve/changes/reject) —
  `AWAITING_REVIEW → AWAITING_INTEGRATION` (approve), `→ READY` (changes),
  `→ CANCELLED` (reject).
- **Integration decision recording:** `TaskManager.record_integration`
  records `merged`/`conflict`/`rejected`/`skipped` with `branch`, `base`,
  `merged_commit`, `decided_by`, and transitions the task (`merged →
  COMPLETED`, the only completion path; `conflict → ESCALATED`).
- **Authorization policy:** `IntegrationAuthPolicy` — modes
  `manual`/`manager_routine`/`locked_down`; risk classification
  (`high_risk` metadata or open critical escalation); workers can never
  approve their own work; `manual`/`locked_down` and high-risk integrations
  require an `operator`/`principal` reviewer; a `merged` directive requires
  an existing approving review. Enforced in `DecisionApplier` for both the
  manager path and the principal path.
- **Surfaces:** manager `integration_directives`/`review_verdicts` (4D) and
  principal response actions `review_verdict`/`integration_directive` via
  `critical_review` packets (4E), applied through the same applier.
- **Reusable git primitives:** `WorktreeManager` already performs
  `git worktree add -b <branch> <path> <base-sha>`, immutable base resolution
  (`rev-parse <ref>^{commit}`), dirty-tree refusal (`status --porcelain`),
  branch-existence checks, `worktree prune`, and branch-preserving removal —
  all via a single `_git()` helper with timeouts. The `integrations` table
  already stores `branch`/`base`/`merged_commit` for rollback records.

### 13.2 What is missing (Verified)

- **No executor performs the actual merge.** `record_integration` only
  *records* a decision; nothing runs `git merge`/cherry-pick, verifies the
  expected base commit at merge time, detects conflicts programmatically,
  runs post-merge verification, or persists merge output. The code comments
  state this explicitly ("The runtime records decisions; it never executes
  git merges itself" — `tasks.py:485`, `manager/models.py:175`,
  `integration_auth.py:30`).
- Consequently, today a human must: inspect the worktree diff, run the
  project's tests, perform the merge manually in the target repository, and
  then have the decision recorded (principal response or manager directive).

### 13.3 Minimum implementation required (recommended 4F.2 scope)

A **constrained, review-gated local integration executor** — not a
general-purpose git framework:

1. Allow-listed repositories only (registry-declared project repos).
2. Pre-conditions: task in `AWAITING_INTEGRATION`; an approving review
   exists; `IntegrationAuthPolicy.check` passes (reuse as-is); target repo
   clean (`_ensure_clean` pattern); expected base commit recorded and
   verified (`rev-parse` comparison) before merging.
3. Execute `git merge --no-ff <worker-branch>` (or cherry-pick) in the
   project repo; capture the merge commit SHA; **detect conflicts** and
   abort cleanly (restore pre-merge state via the recorded base) → record
   `conflict` + escalate.
4. **Dry-run by default**; explicit operator authorization per integration
   (ties into `integration_auth` modes and the principal packet flow).
5. Run required verification (project test command) post-merge; record
   pass/fail in the integration row.
6. Persist results through the existing `record_integration` + event log;
   keep `branch`/`base`/`merged_commit` for rollback
   (`git reset --hard <recorded-base>` is the documented undo).
7. **Never push.** Never merge without an approving review. Prevent
   concurrent integration of the same task via the existing optimistic
   state transitions (`expected_state` guards) + a per-repo lock.
8. Reuse `WorktreeManager._git` patterns; no new dependencies.

### 13.4 When must it be resolved?

- **Before the first bounded ForgeCAD pilot: NOT required.** The pilot uses
  **manual integration** (operator merges, then records via
  `principal_submit` with an `integration_directive`). This is within the
  existing implemented workflow.
- **Before unattended development: REQUIRED.** Unattended hierarchical
  operation cannot complete a task without either this executor or a human
  in the loop for every merge.

---

## 14. Operator workflow (as actually implemented)

All steps below use real, implemented interfaces (22 MCP tools via
`agent-bridge`, `scripts/principal_cli.py`, direct git). Nothing here is
invented; gaps are flagged.

| # | Operator need | Actual interface | Notes |
| --- | --- | --- | --- |
| 1 | Create/select project | MCP `project_create(name, repo_path)` | **Gap:** no `project_list` tool — the operator must remember `project_id` (`TaskStore.list_projects` exists but is unexposed). Non-blocking limitation. |
| 2 | Select Economy Hybrid mode | Default profile is `economy_hybrid` (external inference disabled); MCP `cost_status` to verify; MCP `project_set_mode(project_id, "direct"\|"hierarchical"\|"graph-autonomous")` | Hierarchical requires B2 (dispatcher wiring) to be useful; **use `direct` for the first pilot** |
| 3 | Establish a milestone | MCP `principal_export(kind="milestone_plan", project_id=…)` → operator writes the response → `principal_submit` with `milestone_plan` action (creates milestone + tasks); or direct `task_create` | One-response-per-packet semantics |
| 4 | Export a principal engineer packet | MCP `principal_export(...)` or `scripts/principal_cli.py export --kind … --project …` | 6 packet kinds; bounded context; fingerprinted |
| 5 | Submit a principal engineer response | MCP `principal_submit(...)` or `principal_cli.py submit` | Validated against the packet's permitted actions; boundary violations rejected (exit 3 in CLI) |
| 6 | Start local engineering execution | MCP `task_submit(task_id, worker_id)` (atomic claim + job + dispatch) or `worker_start` for direct jobs | QUEUED if no capacity; sweep dispatches later |
| 7 | Close the principal engineer session | **Nothing to close.** The principal interface is stateless per packet (one response per packet); the manager server is stateless-per-batch (no lingering sessions — 4D acceptance criterion 3) | By design |
| 8 | Inspect project progress | MCP `task_list(project_id, state)`, `task_get`, `worker_status_many`, `worker_events(since_cursor, kinds)`, `bridge_metrics`, `principal_status`, `principal_pending` | Event-driven; no polling required |
| 9 | Review pending escalations | MCP `principal_pending` (packets awaiting response); for escalations themselves: `worker_events(kinds=["escalation.created"])` to discover `escalation_id`s | **Gap:** no `escalation_list` tool (`ManagerStore.list_escalations` unexposed). Workaround via events works today. Non-blocking limitation. |
| 10 | Submit escalation resolutions | `principal_export(kind="escalation_resolution", project_id=…, escalation_id=…)` → `principal_submit` with `escalation_resolution` action (`proceed`/`redirect`/`cancel`) | Redirect moves `ESCALATED → READY` |
| 11 | Inspect completed work | MCP `worker_result(job_id)` (result + telemetry); `worker_status` carries the worktree path; `task_list(state="completed")`; review with `git -C <worktree.path> diff <base>..<branch>` | Raw logs stay in the store, never inlined |
| 12 | Manual acceptance testing | Operator runs the project's test suite in the worktree/merged tree; `principal_export(kind="milestone_acceptance")` → submit `accept`/`reject` | The bridge never runs acceptance tests itself |
| 13 | Pause or cancel execution | MCP `task_cancel(task_id, reason)` (cancels task + in-flight job) / `worker_cancel(job_id)` for direct jobs | **No pause primitive** — "pause" = cancel + re-submit later. Non-blocking limitation. |

**Missing operator-facing functionality identified (all non-blocking):**
`project_list`, `milestone_list`, `escalation_list` MCP tools (and matching
runtime operations); a pause primitive; `config/workers.yaml.example`. All
are small additive surfaces for 4F.2 (§16).

---

## 15. Cost-first deployment compliance assessment

Against the 15 canonical principles
(`docs/cost-first-orchestration.md`), for the **proposed deployment**:

| Requirement (brief §11) | Assessment | Evidence |
| --- | --- | --- |
| Zero external inference for deterministic runtime ops | **Supported** | Daemon/runtime are deterministic Python; 562 tests run credential-free (4C/4D/4E results §3) |
| Zero automatic paid API consumption by default | **Supported** | Default profile `economy_hybrid` disables external inference; `authorize_external` is the single gate; no automatic external caller exists (4E §3.1 #3/#5) |
| Event-triggered local manager invocation | **Architecturally supported, deployment gap (B2)** | Dispatcher is event-triggered and verified (4D), but nothing in production starts it (§11.2 item 3) |
| Compact principal engineer packets | **Supported** | Bounded by `cost.max_context_bytes`; omissions reported (4E §3.1 #8) |
| Continued local engineering during GPT quota exhaustion | **Supported** | Local-only operation is first-class; principal packets are manual and persistent; no external dependency in the runtime path (4E §3.1 #4) |
| Bounded retries | **Supported** | Task attempt budgets; infra failures don't consume budget; recovery bounded (3 attempts, 60 s) |
| Deduplicated escalations | **Supported** | Fingerprint dedupe; one open escalation per fingerprint |
| Configurable external model authorization | **Supported** | `cost_policy_set` overrides + `authorize_external` enforcement; hard budgets per period |
| Measurable engineering output | **Partially** | `tasks.integrated`, `milestones.accepted`, `escalations.resolved`, `principal.*` counters; **local duration/rework not tracked** (principle 12 partial, honest omission) |
| Cost/usage telemetry limitations | **Recorded** | No external price feed; cost model is tier ordering; unmeasured usage recorded as `usage_unknown`, never estimated (4E §8) |

**Deployment choices that would unnecessarily increase cost/complexity —
none required; two to avoid:**

- Do **not** run a second permanently-resident Qwen4 on thor128 beyond the
  already-running dedicated `:8083` (e.g. don't pre-load llama-swap's
  qwen4 "just in case"); llama-swap's lazy-load + TTL is the cost-efficient
  behavior for the event-driven manager.
- Do **not** consolidate all inference onto one backend to "save" ~12 GB
  when 66 GiB is available — the throughput/robustness loss outweighs the
  memory saving (§8.3).

No deployment choice in this plan increases inference cost: everything runs
on local hardware; external inference stays disabled by default and gated.

---

## 16. Recommended deployment commands (PROPOSED — NOT executed)

Preconditions: no active jobs (confirmed none); operator approval; backup
taken (§10.3).

```bash
# 0. Backup the production database (see §10.3 for the full snippet)
mkdir -p data/backup-$(date +%F)
#    (sqlite backup-API copy of data/agent_bridge.db)

# 1. Create the runtime env file with a generated token
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
#    -> write into ~/.config/agent-bridge/runtime.env:
#       AGENT_BRIDGE_RUNTIME_TOKEN=<generated>
#       AGENT_BRIDGE_RUNTIME_HOST=127.0.0.1
#       AGENT_BRIDGE_RUNTIME_PORT=4310
chmod 600 ~/.config/agent-bridge/runtime.env

# 2. STOP the stale legacy bridge (required: the daemon refuses to start
#    against a live lease). Operator action: restart the primary OpenCode
#    session, or stop its agent-bridge MCP server. Verify the lease is gone:
ls -la data/agent_bridge.db.lease        # expect: file absent or stale

# 3. Install and start the runtime daemon
cp deploy/agent-bridge-runtime.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user start agent-bridge-runtime
systemctl --user status agent-bridge-runtime
scripts/runtime-health.sh                # expect: health ok, ready yes

# 4. Switch the primary session's MCP registration to daemon mode
#    (operator edits ~/.config/opencode/opencode.jsonc):
#      "command": [".../scripts/run-bridge-daemon-mode.sh",
#                  "--runtime-url", "http://127.0.0.1:4310"]
#    then restart the OpenCode session.

# 5. Validate (§12 sequence): e2e_daemon_real.py, then e2e_opencode_real.py,
#    then e2e_concurrent_real.py --only concurrent,conflict,cancel,mcp-loss,restart
```

Optional (manager, after 4F.2 wires the dispatcher — B2):

```bash
# 6a. Server-side creds + manager server config (isolated XDG dirs)
#     ~/.config/agent-bridge/manager-serve.env  (OPENCODE_SERVER_*)
#     ~/.config/agent-bridge-manager/opencode/opencode.json  (provider -> :8080)
# 6b. Bridge-side creds
cp config/manager.example.env ~/.config/agent-bridge/manager.env   # fill in, chmod 600
# 6c. Install unit, start, verify :4100
cp deploy/agent-bridge-manager.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user start agent-bridge-manager
# 6d. Add the `manager:` section to config/workers.yaml (per the example env)
```

### Rollback commands (PROPOSED — NOT executed)

```bash
# 1. Stop the daemon
systemctl --user stop agent-bridge-runtime
# 2. Revert the MCP registration to legacy (run-bridge.sh, no --mode daemon)
#    and restart the OpenCode session.
# 3. Remove the unit (optional):
rm ~/.config/systemd/user/agent-bridge-runtime.service
systemctl --user daemon-reload
# 4. If reverting to pre-4B code AND the DB was migrated: restore the backup
#    (stop all bridge processes; replace data/agent_bridge.db with the
#    backup; delete -wal/-shm sidecars; restart). See §10.3.
```

Note: within 4B+ code the v3 schema is read identically by both modes, so
steps 1–3 alone are a complete rollback for the daemon deployment.

---

## 17. Risks and blockers

| ID | Finding | Class | Impact | Mitigation |
| --- | --- | --- | --- | --- |
| B1 | No safe git integration executor | **Deployment blocker** (unattended) / non-blocking (manual) | Tasks cannot complete unattended | Manual integration for the pilot; constrained executor in 4F.2 (§13.3) |
| B2 | Daemon never starts the manager dispatcher | **Deployment blocker** (hierarchical mode) | Hierarchical projects are inert under the daemon | Wire dispatcher lifecycle into the daemon (4F.2); or run principal-only decisions |
| B3 | ForgeCAD repo absent on thor128 (4A Q7 open) | **Blocker for the pilot** | Pilot cannot start | Operator provides repo path + cleanliness confirmation |
| B4 | `runtime.env` missing; stale legacy bridge holds the lease | Deployment prerequisite | Daemon refuses to start until both are handled | §16 steps 1–2 |
| B5 | `config/workers.yaml.example` referenced but missing | Non-blocking limitation | No example for `cost:`/`integration_auth:`/`manager:` sections | Create in 4F.2 |
| B6 | No `project_list`/`milestone_list`/`escalation_list` tools; no pause primitive | Non-blocking limitation | Workflow friction (§14) | Add in 4F.2 |
| B7 | Mock worker `thor128-2-qwen4` is `available: true` | Non-blocking limitation | Accidental dispatch to a mock | Operator sets `available: false` or removes (4A Q6) |
| B8 | Running bridge is pre-4B code; DB at v0 | Non-blocking (stability note) | No 4B–4E behavior live; DB not migrated | Restart session (operator); migration is automatic + verified on a copy |
| R1 | Both workers serialized on thor128-2 parallel-1 backend | Non-blocking limitation | Throughput ~0.71× baseline with 2 workers (3B measurement) | Repoint worker A to idle `:8083` (Q1, 4F.2) |
| R2 | GPU is unified-memory integrated; co-located processes share compute | Capacity fact | Manager bursts queue behind worker A on thor128 | Acceptable for event-driven management (§8.3) |
| R3 | TTL eviction of llama-swap models during long gaps | **Unverified** | Could interrupt a long idle-then-resume inference path if manager used 8080 | Load-test in 4F.2 if the manager deploys on 8080; active requests presumably reset the TTL |
| R4 | Worker A's `opencode.json` still points at 8082, not the dedicated 8083 | Config drift vs. target topology | Worker A doesn't benefit from the dedicated instance yet | Operator repoint + registry expectation update (4F.2, Q1/Q5) |

---

## 18. Manual operator checkpoints

Nothing in the deployment path is automated; each of these requires the
operator:

- **CP1 — Commit review:** approve the commit organization (§3.4) and
  execute the commits (or authorize an agent to do so).
- **CP2 — Topology decisions:** answer 4A Q1 (repoint worker A to `:8083`?),
  Q5 (manager inference target `:8080` vs `:8083`), Q6 (mock entries).
- **CP3 — Pilot prerequisite:** provide the ForgeCAD repository path +
  confirm cleanliness (Q7); approve the bounded pilot plan (§19).
- **CP4 — Deployment window:** approve and execute §16 (backup, runtime.env,
  stop legacy bridge, install daemon, switch MCP registration).
- **CP5 — Validation:** run the §12 sequence; review results; schedule the
  maintenance-window scenarios (worker-unit restarts).
- **CP6 — 4F.2 scope approval:** choose git-integration option (a)
  constrained executor vs (b) manual-only (4E §9 step 3); approve B2
  dispatcher wiring.
- **CP7 — External inference (optional, later):** enable only with a hard
  budget + an external usage-measurement source (Q8); verify
  `authorize_external` enforcement before any real call.

---

## 19. Bounded ForgeCAD pilot plan (BLOCKED on B3/CP3)

**Prerequisites:** ForgeCAD repo provided + clean (Q7); deployment per §16
complete (or an explicit decision to pilot on the current legacy bridge);
CP1–CP4 done; no active jobs at start.

**Mode:** `direct` (hierarchical requires B2). Operator acts as principal
engineer; external inference stays disabled (any GPT usage is the operator's
own session usage, measured manually per Q8).

**Scope (small, one milestone, 2–3 tasks):**

1. `project_create("forgecad-pilot", <repo>)`; `project_set_mode(..., "direct")`.
2. `principal_export(kind="milestone_plan")` → submit a response creating
   **one milestone with 2–3 small, independent tasks** (e.g. a utility
   module + its tests + a docs fix). Tasks must not touch the same files.
3. `task_submit` each task (worker A; worker B optionally for one task to
   exercise parallel execution). Workers run in preserved worktrees.
4. **Event-driven review:** watch `worker_events` / `task_list`; when a task
   reaches `AWAITING_REVIEW`, `principal_export(kind="critical_review")` →
   operator reviews the worktree diff (`git -C <worktree> diff <base>..<branch>`),
   runs the project's tests in the worktree, submits `review_verdict`.
5. **Safe integration (manual, per §13.4):** operator merges the approved
   branch in the ForgeCAD repo, runs the regression suite, then records the
   decision via `principal_submit` (`integration_directive: merged` with
   `merged_commit`). Verify the task reaches `COMPLETED`.
6. **Regression testing:** full project test suite on the merged tree.
7. **Manual acceptance:** `principal_export(kind="milestone_acceptance")` →
   submit `accept` or `reject`.
8. **External inference consumption:** record frontier-model usage from the
   operator's subscription/billing source (Q8) for the pilot duration.
   Expected: only the operator's own principal-session turns; **zero
   routine monitoring turns** (the runtime does all monitoring).

**Explicit stopping points:**

- **SP1:** any task fails twice with infrastructure-class errors → stop,
  investigate before continuing.
- **SP2:** an integration produces a merge conflict → stop; resolve manually;
  record via `integration_directive: conflict` (task escalates); do not
  proceed until resolved.
- **SP3:** frontier usage exceeds the operator-agreed cap → stop.
- **SP4:** no large unattended milestone until (a) the pilot succeeds,
  (b) B1 and B2 are resolved, and (c) the operator explicitly authorizes.

**Success criteria:** milestone accepted; ≥2 tasks integrated with recorded
merges; regression suite green post-merge; worktrees/branches preserved;
`bridge_metrics` shows consistent counters; measured frontier usage within
cap; zero production incidents (no service restarts beyond CP4).

---

## 20. Proposed Phase 4F.2 implementation sequence

Ordered by dependency; each item is independently implementable in a
worktree:

1. **Wire the manager dispatcher into the runtime daemon (B2).** Daemon
   startup constructs the dispatcher when a `manager:` registry section
   exists; lifecycle owned by the daemon; graceful shutdown; duplicate
   invocation prevented by the existing single-owner model. Tests: daemon +
   stub adapter end-to-end.
2. **Constrained git integration executor (B1, option (a)).** Per §13.3:
   allow-listed repos, review-gated, base-commit verified, dry-run default,
   conflict detection + clean abort, post-merge verification, persisted
   results + rollback info, per-repo locking, never push. Reuse
   `WorktreeManager._git` patterns. If the operator chooses option (b)
   (manual-only), skip and document.
3. **Operator surface additions (B6):** `project_list`, `milestone_list`,
   `escalation_list` MCP tools + runtime operations + CLI mirrors; optional
   pause primitive. Small, additive, parity-tested.
4. **`config/workers.yaml.example` (B5)** documenting `manager:`, `cost:`,
   `integration_auth:`, and `inference:` sections.
5. **Topology execution (CP2/R4):** repoint worker A to `:8083` (edit its
   `opencode.json`, restart its unit, update registry expectations, re-run
   `scripts/verify_worker_config.py`); decide manager inference target.
6. **Deployment + validation (CP4/CP5):** execute §16; run the §12 E2E
   sequence; record results in `docs/phase-4f-results.md` with the
   per-principle compliance mapping.
7. **Bounded ForgeCAD pilot (§19)** after CP3/CP6.
8. **Optional:** external-inference enablement with budget + measurement
   source (CP7); manager server deployment once 4F.2 item 1 lands.

---

## 21. Completion criteria status (brief §15)

| Criterion | Status |
| --- | --- |
| Accumulated implementation reviewed | Done (§3, §4) |
| Regression suite verified | Done — 562/562 (§2) |
| Actual infrastructure mappings established | Done (§5, §6) |
| Deployment blockers identified | Done — B1–B4 (§17) |
| Safe integration gap understood | Done (§13) |
| Deployment and rollback procedures prepared | Done (§16, §10.3) — not executed |
| Actual operator workflow documented | Done (§14) |
| Next stage has explicit manual checkpoints | Done (§18) |
| Production infrastructure unchanged | **Confirmed** — no service, unit, config, registration, tunnel, inference process, or database was modified during this review |

**Phase 4F.1 is complete. Stopping here for operator review. No deployment
or Phase 4F.2 work begins without explicit authorization.**