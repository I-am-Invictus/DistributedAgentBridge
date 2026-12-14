# Phase 3B — Revised Implementation Plan: Scalable Local Agent Execution with Independent Inference

**Status:** APPROVED by the operator (2026-12-12) with decisions D1–D9 and six
implementation safeguards (§11.3, §11.4). Execution authorized R1 → R6 in order,
all changes uncommitted, no pushes.
**Supersedes:** the remote-execution direction of
[phase-3a-remote-workers.md](phase-3a-remote-workers.md) (see
[ADR-0001](adr/0001-local-execution-independent-inference.md)).
**Legend:** **[V]** = verified fact · **[R]** = design recommendation ·
**[A]** = assumption needing validation during implementation.

## 1. Executive summary

The permanent principle is that **orchestration, agent execution, and model
inference are independently scalable resources**. Initial deployment: everything
except inference lives on thor128 (bridge, all OpenCode workers, repos,
worktrees, tools, tests); thor128-2 provides Qwen4 inference only through its
existing llama-swap API and changes **nothing**.

What survives from the partial Phase 3B implementation: the
**`OpenCodeSessionDriver` extraction (M1)** — the reusable session engine shared
by every local worker instance — plus **`max_concurrent_jobs`/`capabilities`**
and the **capacity-aware scheduler** (M3 fragments). What does not survive: the
remote-execution modules (protocol, remote adapter, repo dispatcher,
worker-service skeleton, their tests) — **parked** under `parked/phase-3b-remote/`
with an out-of-repo backup, not deleted (D1).

The revised plan adds, in small independently-testable milestones: configuration
ownership + validation via the installed OpenCode API (R2), inference-group
capacity with scheduler enforcement and event-driven dispatch sweeps (R3), lease
heartbeat/TTL with real ownership fencing (R4), a second dedicated OpenCode
worker server on :4099 (R5, D8), and a real E2E + performance-comparison harness
against live Qwen4 inference (R6).

## 2. Confirmed architecture and boundaries

| Boundary | State on thor128 [V] |
|---|---|
| Agent Bridge + SQLite | `agent_bridge` process via `scripts/run-bridge.sh`, MCP stdio server in the primary agent's config |
| OpenCode workers | Dedicated `opencode serve` :4098 (systemd user unit `agent-bridge-opencode-worker`, isolated XDG dirs, own credentials); design scales to N |
| Repos / worktrees / tools / tests | All local; `WorktreeManager` per-job worktrees |
| Inference | thor128-2 llama-swap v255 (`llama.service`), Qwen4-35B-A3B loaded, via existing SSH local-forward tunnel `127.0.0.1:8082 → thor128-2:8081` (bare `ssh -NT -L` process; hardening deferred per D6) |
| Primary agent | OpenCode :4097, provider `thor` → local llama-swap :8080 — **untouched** |

**Invariants:**

1. The bridge orchestrates jobs; it **never proxies, routes, or performs
   inference**.
2. Every worker has independent identity, server process, config, credentials,
   sessions, lifecycle, health, cancellation, recovery, and worktree isolation.
3. Multiple workers **may** share one inference backend; sharing is explicit
   (`inference_group`) and capacity-bounded (group cap, D5).
4. Additional inference servers/models and (future) execution machines are
   additive registry/deployment changes, never orchestration redesigns.
5. Remote agent execution remains possible later via the adapter seam; not built
   now.
6. Preserved untouched: primary OpenCode config (:4097), llama-swap on thor128-2,
   worker A's unit/config (:4098), MCP tool names/signatures, job lifecycle
   semantics, manual Git review/merge, mock-worker support.
7. Never contact orin-1/orin-2; nothing deployed on thor128-2.

## 3. Final process topology

```
┌──────────────────────────────────── thor128 ───────────────────────────────────────┐
│  Primary OpenCode agent :4097  (Qwen via local llama-swap :8080)      [UNTOUCHED]  │
│        │ MCP stdio — 5 tools, signatures unchanged                                   │
│        ▼                                                                             │
│  agent_bridge process (SQLite · scheduler · JobManager · WorktreeManager)            │
│        │ adapters: mock | opencode ×N   ← one adapter instance per registry entry    │
│        │ HTTP + Basic auth (per-worker credentials)                                  │
│        ├───────────────────────────┬──────────────────────────┐                     │
│        ▼                           ▼                          ▼                     │
│  worker A :4098 [EXISTING]   worker B :4099 [NEW, D8]   worker N [future]           │
│  opencode serve 1.18.27      opencode serve 1.18.27                                 │
│  own systemd unit + XDG      own systemd unit + XDG                                 │
│  dirs + opencode.json        dirs + opencode.json                                   │
│  (provider/model/limits)     (provider/model/limits)                                │
│  per-job sessions in per-job git worktrees, per-worker worktree roots               │
│        │                           │                                                │
│        │   OpenAI-compatible inference; each worker talks to its own                 │
│        │   configured baseURL — bridge never sees inference traffic                  │
│        └─────────────┬─────────────┘                                                │
│                      │  via SSH local-forward 127.0.0.1:8082 → thor128-2:8081       │
│                      │  (existing tunnel; D6: documented, not replaced)             │
└──────────────────────┼───────────────────────────────────────────────────────────────┘
                       ▼
┌──────────────────────── thor128-2 — INFERENCE ONLY ─────────────────────────┐
│  llama-swap v255 :8081 → Qwen4-35B-A3B (loaded) · Prometheus /metrics     │
│  No OpenCode · no bridge · no repos · no worktrees · NO CHANGES           │
└─────────────────────────────────────────────────────────────────────────────┘
```

Four clean seams: **bridge → jobs → workers → inference**, with Git workspaces
isolating each job. A future remote-execution adapter reuses the same
`WorkerAdapter`/lifecycle abstractions at the adapter seam.

## 4. Worker execution design

### 4.1 Process topology: one `opencode serve` per worker [R, measured]

OpenCode 1.18.27 *can* multiplex models on one server (`POST /session` `model`;
`POST /api/session/{id}/model` `{model: ModelRef}`; per-message `model`;
verified via `GET /doc`). Rejected on isolation grounds: a shared server shares
one config surface, one session store, one log/cache tree, one crash/OOM domain,
and makes per-worker health inexpressible (`GET /global/health` is per-process).
Measured cost [V]: idle worker RSS ≈ **556 MB**; host has 47 GB available →
2–3 workers ≈ 2–4% of available RAM. Isolation benefits justify the overhead.

### 4.2 Per-worker isolation mechanics

| Concern | Design |
|---|---|
| systemd units | Worker A's unit stays **as-is**; new workers get new static user units cloned from it (port/XDG/credentials changed). Templated `@.service` deliberately not introduced now |
| XDG dirs | Per worker: `~/.config/agent-bridge-worker<N>`, `~/.local/share/…`, `~/.local/state/…`, `~/.cache/…` |
| Credentials | Per server `worker<N>-serve.env` (chmod 600); bridge side distinct `OPENCODE_BRIDGE_WORKER<N>_USERNAME/PASSWORD` in `bridge.env`; registry points at env-var names via `metadata.opencode.username_env/password_env`. Never in YAML/source/logs/metadata |
| Ports | A=4098 (existing), B=4099 — verified free [V] |
| Startup/shutdown | `systemctl --user start/stop/restart`; `Restart=always`, `RestartSec=5`; health monitor covers availability transitions |
| Health | Unchanged: adapter background probe `GET /global/health` → `{healthy, version}` [V], cached `_available` |
| Job↔session link | Unchanged: title `agent-bridge <job_id>`, session `metadata.bridge_job_id`/`bridge_worker_id`, `job_logs` line |
| Bridge-restart recovery | reconcile → recover → dispatch, guarded by the lease (extended in R4, §8) |
| Worker-restart recovery | In-flight jobs stall → explicit FAILED (existing paths); QUEUED wait for health; orphans reconciled at bridge startup (best effort, documented) |
| Cancellation/orphans | Unchanged: cooperative `POST /session/{id}/abort` → worker-confirmed CANCELLED; startup reconcile aborts orphans |
| Worktree isolation | `WorktreeManager` unchanged; each worker gets its **own** `metadata.worktree.root`; branch `agent-bridge/<job_id>`; no auto-merge/delete |
| Registration/removal | Static YAML registry; removal = delete or `available: false` after drain/cancel (runbook note) |

### 4.3 Code reuse: driver + N adapter instances [R]

`OpenCodeSessionDriver` (M1) is the single session engine. N local workers =
**N `OpenCodeAdapter` instances**, one per registry entry, each constructed with
its own `url`, credential env names, and `WorktreeManager(root=…)`. All
per-worker differences are constructor configuration; zero duplicated engine
code. `BridgeService._build_adapter` already builds one adapter per entry.

## 5. Inference resource and concurrency design

### 5.1 The five concurrency concepts

| # | Concept | Definition | Where it lives | Enforced by |
|---|---|---|---|---|
| 1 | Registered worker count | Registry entries (available vs not) | `workers.yaml` (static) | n/a — candidate set |
| 2 | Max concurrent jobs per worker | Jobs one server runs at once (1 job = 1 session = 1 agentic inference loop) | `WorkerConfig.max_concurrent_jobs` [V] | Scheduler `_pick_worker` [V] |
| 3 | Aggregate concurrent jobs on a shared inference endpoint | In-flight jobs across all workers tagged to one inference group | **New:** top-level `inference:` registry section (group → `max_concurrent_jobs`) + optional `inference_group` on `WorkerConfig` | Scheduler group-cap check (~25-line extension) |
| 4 | Actual inference request concurrency / throughput | Emergent: N jobs ≈ up to N interleaved request streams ([A] loop shape) + OpenCode-internal calls | Not controllable at request level by design | Only indirectly via 2–3. **Measured post-hoc** from message `info.tokens` + timestamps [V] |
| 5 | Endpoint capacity / overload / backpressure | Capacity = llama-swap/llama.cpp config on thor128-2 (not changed this phase); overload = queueing/slow responses → assistant errors or stalls; backpressure = bridge stops dispatching beyond the configured saturation point | Capacity: llama-swap config (authoritative, out of scope). Backpressure: 2–3 + QUEUED + sweeps | Existing explicit-failure paths + R3 queueing |

**Safeguard 4:** concepts 2–3 are *concurrent job limits*; concept 4 is
*inference request concurrency*. The final report keeps them strictly separate.

### 5.2 Enforcement rules [R]

1. Per-worker cap bounds each server's session count (default 1 for Qwen4 workers).
2. Group cap bounds total concurrent jobs per shared inference backend. Workers
   without `inference_group` are uncapped at group level (backward compatible).
   Validation: unknown group → `ConfigError`; declared-but-unused group → warning.
3. Saturation behavior: jobs stay `QUEUED`; **event-driven dispatch sweeps**
   (D4) re-attempt dispatch after every terminal transition and on worker
   availability recovery.
4. Saturation must not crash workers or duplicate jobs: overload surfaces as
   assistant `info.error` → FAILED with message (existing) or `stall_timeout`
   → FAILED (existing); dispatch is idempotent per job; lease fencing (R4)
   prevents double-dispatch across restarts/takeover.
5. Different endpoints independently configurable: new inference server = new
   `inference:` entry + `inference_group` tag; no code change.
6. The bridge does not become an inference proxy/router: group caps count
   *jobs*, not requests or tokens. Initial group cap for `qwen4-thor128-2`:
   **2 — experimental limit, not proven backend capacity** (D5); calibrated by
   R6 measurements.

### 5.3 Measurable / controllable vs observable-only [V unless marked]

| | Mechanism | Status |
|---|---|---|
| GPU util %, GPU memory, temp, power (thor128-2) | llama-swap `GET /metrics` via existing tunnel (`llamaswap_gpu_util_percent`, `llamaswap_gpu_memory_used_bytes`, …) | **Measurable now** |
| GPU cross-check | `nvidia-smi` via read-only SSH (verified; NVIDIA Thor, integrated) | Measurable |
| thor128-2 CPU/load/RAM | Same `/metrics` gauges | Measurable |
| thor128 CPU/RAM per worker | `ps`/`free` sampling (idle ≈ 556 MB [V]) | Measurable |
| Per-job token usage | Assistant `info.tokens {input, output, reasoning, cache}` [V] — inside the polled message log | Measurable (R2 telemetry, D9) |
| Per-job model actually used | Assistant `info.model {id, providerID, variant}` [V] | Measurable (R2 verification) |
| Job elapsed / queue waits | Bridge timestamps | Measurable |
| Worker liveness/version | `GET /global/health` [V] | Measurable |
| llama.cpp token throughput metrics | `/props` not routed (verified error); `/metrics` has no token series (verified) | **Not measurable** — tokens/sec derived from OpenCode message tokens instead |
| Per-request latency, true request-level concurrency | Bridge never sees inference requests; no request metrics exposed | **Not measurable** — only job-level concurrency visible |
| llama-swap management API (thor128-2 :8080, 0.0.0.0 [V]) | Exists, not tunneled; would need new tunnel + approval | **Not used** |
| Inference-side capacity knobs | llama-swap/llama.cpp config on thor128-2 | Inspectable; **controlling out of scope** |
| llama-swap overload semantics (queue vs reject) | — | [A] observed in R6 |

## 6. Configuration ownership and validation

### 6.1 Authoritative-source table [R]

| Setting | **Authoritative** | Mirror(s) | Consistency verification |
|---|---|---|---|
| Worker identity | `workers.yaml` | session `metadata.bridge_worker_id` | n/a |
| OpenCode server URL | `metadata.opencode.url` (D2) | — | health probe |
| OpenCode server auth | env files (chmod 600) | env-var *names* in registry | 401 vs 200 on probe |
| Inference provider | worker's `opencode.json` | opaque registry `inference_endpoint` (never dereferenced; field already exists in `WorkerConfig` [V]) | R2: registry vs `GET /config/providers` [V live] |
| Inference base URL | worker's `opencode.json` `provider.options.baseURL` | same opaque string | R2: **string-equality** registry-vs-server-reported (no dereference) |
| Model identifier | worker's `opencode.json` `model` | registry `model` = expected | R2 two-level: configured (`/config/providers`) + **actual per job** (`info.model` [V]) |
| Context/output limits | worker's `opencode.json` `models.*.limit` | none | R2 script reports for the record |
| Worker concurrency | `workers.yaml` `max_concurrent_jobs` | none | Scheduler is the single dispatch point |
| Inference-group identity + capacity | `workers.yaml`: top-level `inference:` + per-worker `inference_group` | none | Load-time validation (unknown group → `ConfigError`; unused → warning) |
| Worktree root | `metadata.worktree.root` (per worker) | `worktrees` table (runtime) | Existing WorktreeManager checks |

No conflicting copies: one authoritative home per value; mirrors are expected
values for verification only.

### 6.2 Validation mechanism [R, API-verified]

**Validate through the installed OpenCode API** — `GET /config/providers`
(verified live on :4098: `Provider {id, name, options, models: {id → Model {…,
limit, api.url}}}`), per-job `info.model` from the message log, and
`GET /global/health`. A generator (registry → opencode.json) was rejected: it
would invert ownership and create a second source of truth. No configuration
framework. **Safeguard 2:** every endpoint used is re-verified against the
installed 1.18.27 API (`GET /doc` + live probes) at implementation time; if an
endpoint proves unsuitable, validation falls back to comparing against the
actual isolated worker config files.

## 7. Working-tree disposition (executed in R1)

| File | Disposition |
|---|---|
| `adapters/opencode.py` | **Keep unchanged** (M1 refactor) |
| `adapters/session_driver.py` | **Keep with adaptation** — docstring only (remote-service wording → local multi-worker framing) |
| `scheduler.py` | **Keep unchanged** (capacity-aware selection) |
| `models.py` | **Surgical revert:** remove `endpoint` (D2) and `RepoMapping`; keep + reword `max_concurrent_jobs`, `capabilities` |
| `config.py` | **Surgical revert:** remove `"remote"` adapter, `repos:` parsing, `BridgeConfig.repos`, `_parse_repos` + dead line :166 |
| `service.py` | **Surgical revert:** remove remote imports, `remote` branch, `_build_remote_adapter` |
| `adapters/remote.py`, `protocol.py`, `remote_repos.py`, `worker_service/` (6 files), `tests/fake_remote_worker.py`, `tests/test_remote_adapter.py` | **Park** → `parked/phase-3b-remote/` (mirrored paths), git-ignored; full tracked-changes patch saved alongside; **backup tarball outside the repo** at `~/.local/share/agent-bridge/backups/` (D1) |
| `docs/phase-3a-remote-workers.md` | **Keep as historical record** + superseded banner → ADR-0001 |
| New in R1 | `docs/adr/0001-*.md`, this document, `parked/phase-3b-remote/README.md`, `/parked/` in `.gitignore` |

**Safeguard 1 honored:** only remote-specific hunks were reverted, via targeted
edits — no whole-file `git checkout`, no discarding of unrelated changes (the
M1 refactor, scheduler capacity logic, and kept model fields survive intact).
`worker_service/service.py`'s known broken import (`.server` missing) travels
with the park; future reuse must complete M4 first (README documents this).

**Recovery procedure** (also in `parked/phase-3b-remote/README.md`): restore
files from the park directory (or the backup tarball), apply
`tracked-changes.patch` or re-add wiring manually per Phase 3A §5/§8, complete
`worker_service/server.py`, un-ignore and re-enable the two parked test files,
re-run the suite.

## 8. Reliability and recovery design

1. **Bridge lease heartbeat/TTL + fencing (R4, D3).** `<db>.lease` extends from
   `{pid, started_at}` to `{lease_id, pid, heartbeat_at, ttl_seconds}`; defaults
   **10 s heartbeat / 60 s TTL**. Ownership is re-checked (lease_id match) before
   every recovery/dispatch action; the heartbeat task revalidates and, on
   mismatch, permanently stops the owner's dispatch activity. Takeover: pid dead
   **or** heartbeat older than TTL. Legacy leases (no `heartbeat_at`) honored
   conservatively while the pid lives. **D3 safeguard:** PID+TTL alone is
   insufficient — a stale owner must be *unable* to dispatch after takeover;
   ownership checks + atomic state transitions are implemented and tested (R4).
2. **No duplicate execution.** Reconcile-before-reassign ordering; per-job
   idempotency (dup-check submit, worktree reuse [V]); `RUNNING → FAILED` at
   restart remains the contract.
3. **Worker restart:** health flip; explicit FAILED for in-flight (stall/error);
   QUEUED drain on recovery; orphan cleanup at startup (best effort).
4. **Cancellation/orphans/worktrees:** unchanged semantics.
5. **Inference failure/overload:** existing explicit paths only; no new failure
   semantics, no silent bridge-side retries.

## 9. Ordered implementation milestones

### R1 — Reconcile working tree + documentation *(this step)*
- **Objective:** clean importable tree; ADR + plan documented; remote work parked
  safely with out-of-repo backup.
- **Files:** surgical reverts (models/config/service), session_driver docstring,
  3A banner, `docs/adr/0001-*.md`, this document, `parked/phase-3b-remote/**`,
  `.gitignore`.
- **Dependencies:** none.
- **Tests/acceptance:** full suite = **119 green**; `import agent_bridge.service`
  clean; no remote-adapter references in active `src/`; parked files intact in
  park + backup tarball; ADR present.
- **Risks/rollback:** `tracked-changes.patch` preserves the full pre-revert diff;
  rollback = re-apply patch / un-park.

### R2 — Inference configuration validation + telemetry
- **Objective:** registry declares expected inference config; bridge verifies it
  against live servers; per-job actual model + tokens captured (D9: optional
  additive fields; MCP signatures and lifecycle unchanged).
- **Files:** `scripts/verify_worker_config.py` (new); `adapters/session_driver.py`
  (accumulate `info.tokens`/`info.model` into the collected result); additive
  result/response fields; hermetic tests. (`WorkerConfig.inference_endpoint`
  already exists [V] — no models.py change needed.)
- **Dependencies:** R1.
- **Tests:** fake server reports configurable provider/model/limits → match
  passes; mismatch (wrong model / wrong baseURL / unreachable) fails explicitly;
  token accumulation from fake message log; 119 stay green. Live read-only check
  against worker A.
- **Acceptance:** verification script works against live worker A; mismatch tests
  fail the check, not silently; [A1] `info.model` present on real messages —
  confirmed on first real run.
- **Risks/rollback:** additive only; revert = undo R2 edits.

### R3 — Worker pool: inference groups, least-loaded, dispatch sweeps
- **Objective:** N workers share load safely under per-worker and group caps;
  QUEUED jobs drain when capacity frees (D4).
- **Files:** `models.py` (`inference_group`, `InferenceGroupConfig`), `config.py`
  (top-level `inference:` + validation), `scheduler.py` (group cap, least-loaded,
  `_dispatch_sweep()`), `service.py` (sweep wiring on terminal transitions +
  availability recovery), hermetic tests.
- **Dependencies:** R1 (parallel-safe with R2 after R1).
- **Tests:** N fake workers; caps enforced; group cap across workers;
  queue-then-sweep-on-completion; least-loaded ordering; backward compat
  (no groups → old behavior); 119 (+R2) green.
- **Acceptance:** 3 workers capped 1 with group cap 2 never run 3 concurrent
  jobs; a QUEUED job starts automatically when a running job finishes.
- **Risks/rollback:** surgical scheduler change (~40 lines) + full coverage;
  revert = undo R3 edits.

### R4 — Reliability: lease heartbeat/TTL + ownership fencing
- **Objective:** hung owner taken over; stale owner **cannot dispatch** after
  takeover; no duplicate execution across restarts (D3).
- **Files:** `service.py` (lease payload, heartbeat task, `lease_id` fencing,
  ownership checks before recovery/dispatch actions, atomic transitions),
  config defaults (10 s/60 s), hermetic tests.
- **Dependencies:** R1.
- **Tests:** stale-heartbeat takeover; live-pid legacy lease honored; stale owner
  blocked from dispatching post-takeover (ownership check + transition guard);
  restart with orphans → reconcile-before-reassign ordering; no duplicate dispatch
  under simulated double-bridge; existing recovery tests green.
- **Acceptance:** §8 guarantees demonstrated by tests; clean-shutdown release and
  pid-dead takeover unchanged.
- **Risks/rollback:** touches recovery path — highest care; lease format stays
  backward compatible; revert = undo R4 edits.

### R5 — Deployment: worker B (:4099)
- **Objective:** second dedicated OpenCode worker live, sharing Qwen4 inference;
  nothing existing disturbed (safeguard 3: before/after snapshots).
- **Files (deployment):** `~/.config/systemd/user/agent-bridge-opencode-worker2.service`,
  XDG dirs, `~/.config/agent-bridge-worker2/opencode/opencode.json` (provider →
  `127.0.0.1:8082`, qwen4-35b-a3b, limits, `permission: allow`),
  `worker2-serve.env` (generated creds, chmod 600), `bridge.env` additions,
  `config/workers.yaml` entry (:4099, cred env names, worktree root
  `…/worktrees/worker-b`, `max_concurrent_jobs: 1`,
  `inference_group: qwen4-thor128-2`), registry `inference:` section (cap 2, D5).
  Tunnel: **not touched** (D6) — dependency + operational assumptions documented.
- **Dependencies:** R3 (registry fields).
- **Verification:** before/after snapshots of worker A unit + config, primary
  config, llama-swap configs, port listeners, systemd status; health probes on
  :4097/:4098/:4099; `verify_worker_config.py` clean; one real smoke job through
  B in a disposable repo.
- **Acceptance:** B healthy and runnable; A and primary provably undisturbed
  (snapshot diffs empty); removal procedure documented.
- **Risks/rollback:** stop/disable new unit; registry `available: false`; zero
  thor128-2 changes.

### R6 — Real E2E + performance comparison
- **Objective:** prove the finished system against live Qwen4; produce the honest
  1-vs-2-worker comparison (§10.2).
- **Files:** `scripts/e2e_pool_real.py` (new), metrics helper (scrapes llama-swap
  `/metrics` via tunnel; samples `ps`/`free` on thor128), results doc.
- **Dependencies:** R1–R5. Disposable repos under `/tmp` only; never touches the
  primary session or non-disposable repos; runs after all hermetic tests pass.
- **Acceptance:** §10.1 tests 1–12 pass; §10.2 comparison produced with real
  numbers; **safeguard 5:** no throughput-improvement claim before measurement
  shows it.
- **Risks/rollback:** inference is slow — budget minutes per scenario (existing
  E2E precedent); failures leave explicit job states.

## 10. Testing and performance acceptance criteria

### 10.1 Real-world acceptance tests (thor128 + live Qwen4)

| # | Test | Harness |
|---|---|---|
| 1 | Existing single-worker operation functional | `e2e_opencode_real.py` re-run vs worker A |
| 2 | Two workers execute separate jobs concurrently | `e2e_pool_real.py`: same task to A and B, both RUNNING simultaneously |
| 3 | Both workers use the same inference endpoint | Both grouped `qwen4-thor128-2`; per-job `info.model` verification |
| 4 | Different inference configurations | **Hermetic only (D7)** — fake servers with different providers; no real worker redirected to the primary inference service |
| 5 | Worker-level concurrency caps | Hermetic + real: 2 jobs to one capped worker → second QUEUED, starts on completion |
| 6 | Shared-endpoint group cap | Hermetic + real: group cap 2, 3 jobs → third QUEUED until a slot frees |
| 7 | Saturation → controlled backpressure | Real: push group to cap; observe QUEUED + drain; no crashes, no duplicates |
| 8 | Per-worker independent cancellation | Real: cancel on B while A runs → B CANCELLED (worktree preserved), A unaffected |
| 9 | Worker/bridge restart → no duplicate execution | Real: restart B mid-job → explicit FAILED, re-submit runs once; SIGKILL bridge → recovery without double-dispatch |
| 10 | Failed/unavailable inference endpoint | Hermetic fake (provider error) + real via unreachable-port worker config in a disposable registry (llama-swap untouched) |
| 11 | MCP orchestration compatible with primary | `e2e_concurrent_real.py` re-run |
| 12 | Worktrees isolated; review + manual merge | Real: per-worker roots; `git diff base..branch`; explicit merge by primary; branches preserved |

### 10.2 Performance comparison protocol [R]

**Question:** does a second worker sharing the Qwen4 backend improve
completed-work throughput? **No assumption — measured, reported honestly
(safeguard 5).**

- Configurations: (a) baseline — worker A only (cap 1); (b) treatment — A + B
  (cap 1 each, group cap 2). Same task set, same machine, inference unchanged.
- Tasks: two bounded comparable coding tasks per run on a disposable repo;
  identical prompts; baseline sequential through A, treatment parallel across
  A+B; repeat 2–3×.
- Reported: total elapsed; individual job completion times; queue waits;
  **tokens/sec** per job + aggregate (OpenCode message tokens ÷ elapsed [V],
  labeled as derived-from-OpenCode); jobs/hour, output tokens/hour; thor128
  CPU/RAM per worker process; thor128-2 GPU util % + memory via llama-swap
  `/metrics` (sampled ~5 s) with `nvidia-smi` cross-check; contention/saturation
  observations (latency inflation vs baseline, stalls, errors, QUEUED drains).
- **Not reported (not measurable, §5.3):** llama.cpp token metrics, per-request
  latency, true request-level concurrency.
- **Safeguard 4:** concurrent-job limits and inference-request concurrency are
  reported as separate quantities throughout.
- If the treatment shows no throughput gain (plausible when inference-bound),
  that **is** the reported result, with measured GPU utilization explaining why.
  No fabricated values; every number traceable to a captured metric or log.

## 11. Risks, assumptions, decisions

### 11.1 Key risks

| Risk | Mitigation |
|---|---|
| R4 touches the recovery path | Surgical change, backward-compatible lease, dedicated regression tests |
| OpenCode API drift (1.18.27 empirical behavior) | M1 gated by full suite; R2 additive from the same message log; `GET /doc` re-check at implementation (safeguard 2) |
| Group-cap misconfiguration starves throughput | Cap 2 experimental (D5), calibrated by R6; sweeps guarantee drain |
| Second worker disturbs existing deployment | R5 touches only new files/units; before/after snapshots (safeguard 3); smoke job in disposable repo |
| Inference tunnel dies (bare `ssh`, no restart [V]) | D6: deferred; documented dependency; health probes + explicit failures make outage visible |
| Parked code lost | Park dir + out-of-repo backup tarball + patches + README (D1) |

### 11.2 Assumptions requiring validation [A]

1. `info.model` reliably present on real assistant messages (schema [V]; live
   behavior confirmed R2/R6).
2. llama-swap/llama.cpp overload semantics under slot contention (observed R6).
3. OpenCode provider request-timeout behavior under slow inference (fallback:
   existing `stall_timeout`).
4. Worker-server memory under load (idle 556 MB [V]; load-time measured R6).
5. Agentic loop ≈ one sequential request stream per job.

### 11.3 Decisions — APPROVED (operator, 2026-12-12)

- **D1 — Parking:** approved `parked/phase-3b-remote/` + README + patch, complete
  source preserved, **and not the only copy**: backup tarball outside the repo
  (`~/.local/share/agent-bridge/backups/`) so normal cleanup cannot lose it.
- **D2 — `WorkerConfig.endpoint`:** removed; `metadata.opencode.url` is the
  authoritative OpenCode server URL.
- **D3 — Lease:** 10 s heartbeat / 60 s TTL approved, **plus** real fencing: PID
  and TTL checks alone are insufficient; a stale owner must not be able to
  dispatch after takeover — ownership checks and atomic state transitions are
  implemented and tested (R4).
- **D4 — Sweeps:** event-driven dispatch sweeps on terminal states and when
  worker capacity becomes available (incl. availability recovery).
- **D5 — Group cap:** initial shared-inference cap **2** for testing — an
  experimental limit, not proven backend capacity.
- **D6 — Tunnel:** systemd hardening **deferred**; existing tunnel not disrupted
  or replaced; its dependency and operational assumptions documented.
- **D7 — Different inference configs:** hermetic tests only; no real worker
  redirected to the primary inference service.
- **D8 — Pool size:** worker **B only** initially; no worker C until the
  two-worker configuration is tested and measured.
- **D9 — Telemetry:** optional model/token fields approved, provided MCP tool
  signatures and job lifecycle semantics remain unchanged.

### 11.4 Implementation safeguards (operator-mandated)

1. R1 reverts only remote-specific hunks in tracked files — no blind whole-file
   restores, no discarding unrelated changes. *(Honored: targeted edits; M1
   refactor, scheduler capacity, and kept model fields intact.)*
2. Every OpenCode API endpoint used for config inspection is verified against the
   installed 1.18.27 API; no assumed endpoints/fields. Fallback: validate against
   the actual isolated worker config files.
3. Worker A (:4098), primary (:4097), and llama-swap preserved; before/after
   configuration comparisons captured (R5).
4. Concurrent job limits reported separately from actual inference request
   concurrency.
5. No throughput-improvement claim until the real comparison demonstrates it.
6. All changes uncommitted; no pushes.

## 12. Explicit out-of-scope items

- Remote agent execution (any form): no worker service on thor128-2, no
  OpenCode/bridge/repo/worktree/git-exchange deployment there, no
  worker-protocol tunnel, no remote filesystem sync.
- Git exchange repositories and remote repo synchronization.
- Distributed inference routing, token accounting, request-level scheduling,
  inference load-balancing beyond job-cap counting.
- Dashboards, distributed database, distributed consensus, Codex.
- Any change to: primary OpenCode config (:4097), llama-swap on thor128-2,
  worker A's unit/config (:4098), the existing SSH inference tunnel (D6), MCP
  tool names/signatures, job lifecycle semantics, manual Git review/merge.
- Contacting orin-1/orin-2; exposing any service publicly.
- Committing or pushing without explicit approval (safeguard 6).
- Dynamic worker registration/discovery, worktree auto-cleanup, console-script
  packaging changes, configuration-management frameworks, worker C (D8).