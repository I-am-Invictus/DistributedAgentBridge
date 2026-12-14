# Phase 4B Results — Durable Task Layer, Event Log, and Non-Destructive Recovery

**Date:** 2026-12-13.
**Scope:** Phase 4B of `docs/phase-4a-hierarchical-orchestration.md` (§12 schema,
§18 roadmap item 4B): versioned SQLite migration, durable engineering tasks,
append-only event log, deterministic failure classification, and collect-or-
reattach restart recovery.
**Status:** implemented; hermetic suite green (252 tests); live E2E scenarios
**not executed** (require the dedicated worker server and credentials — see §6).
No commits, no pushes, no service restarts, no production database migration.

Every claim below traces to source, a test, or a command output captured in
this repository. Nothing is estimated.

---

## 1. Executive summary

- **The destructive-restart defect is fixed.** Previously, any bridge restart
  failed every RUNNING job ("interrupted by server restart; work lost") and
  aborted orphaned worker sessions (`JobManager.recover_interrupted`,
  `OpenCodeAdapter.reconcile`). Now a restart *classifies* each interrupted job
  from worker-side evidence: sessions that settled during the outage are
  **collected** (result + telemetry preserved), still-running sessions are
  **reattached** (watcher restarted, job completes normally), cancel requests
  are **honored**, and only genuinely unlocatable sessions become *pending*
  under a bounded retry budget before an explicit, infrastructure-classified
  failure.
- **Durable task layer added** (`projects`, `milestones`, `tasks`,
  `task_deps`, `task_attempts`, `reviews`, `integrations`): tasks survive
  restarts, carry attempt budgets, distinguish infrastructure failures (no
  budget consumed) from worker failures (budget consumed), and gate completion
  behind review and explicit integration decisions. Direct-mode jobs (no
  `task_id`) are unaffected — Phase 4B is strictly additive.
- **Append-only event log** records every job and task transition in the same
  transaction as the state change, with cursor-based deltas, kind filtering,
  and monotonic consumer acknowledgements.
- **Versioned schema**: `PRAGMA user_version` with a replay-safe additive v1
  migration; databases recording a newer version are rejected explicitly.
- **Deterministic error taxonomy** (`infrastructure` / `worker` / `semantic` /
  `cancelled` / `unknown`) with a string-mapping classifier; semantic
  correctness verdicts remain a review-layer decision and are never invented
  by the runtime.
- **Nine new MCP tools** (batched status, bounded await, event deltas, and the
  task layer) on top of the unchanged original five.
- **Tests:** 252 hermetic tests pass (baseline 186; +66). The four tests that
  encoded the destructive behavior were replaced with stronger assertions
  (§5). The two real-E2E scripts were updated to the new expectations and
  marked as not re-executed (§6).

---

## 2. What was built

### 2.1 Schema migration (`src/agent_bridge/storage.py`)

- `SCHEMA_VERSION = 1`; `PRAGMA user_version` guard: a database recording a
  *newer* version raises `SchemaVersionError` and refuses to operate.
- v1 adds `projects`, `milestones`, `tasks`, `task_deps`, `task_attempts`,
  `reviews`, `integrations`, `events`, `manager_state` tables and the additive
  `jobs.error_class` / `jobs.task_id` columns plus `idx_jobs_task_id`.
- Migration is additive, forward-only, and replay-safe: table/index DDL uses
  `IF NOT EXISTS`; job columns are added only when absent (checked against
  `PRAGMA table_info`); the version bump commits with the column step. A crash
  mid-migration leaves the old version and the next startup re-applies
  idempotently.
- The index on `jobs(task_id)` is deliberately created *after* the column step
  (it cannot live in the table-creation script — the column does not exist yet
  at that point).
- `JobStore` exposes `schema_version`, `connection`, and `lock` so `TaskStore`
  can share one connection/lock (single-writer discipline preserved).

### 2.2 Event log (`storage.py`, emitted from `jobs.py`, `taskstore.py`, `service.py`)

- Every job transition emits its event **in the same transaction** as the state
  change (`set_state(..., event=(kind, entity_id, payload))`): a committed
  transition always has its event; a rejected transition can never leave one
  behind (`test_rejected_transition_leaves_no_event`).
- Kinds in use: `job.created`, `job.assigned`, `job.running`, `job.completed`,
  `job.failed`, `job.cancel_requested`, `job.cancelled`, `job.requeued`,
  `job.reattached`, `job.recovered_from_restart`, `worker.unavailable`,
  `worker.recovered`, `task.created`, and per-target-state task kinds
  (`task.ready`, `task.queued`, `task.running`, `task.review_requested`,
  `task.changes_requested`, `task.integration_pending`, `task.completed`,
  `task.failed_attempts`, `task.blocked`, `task.escalated`, `task.cancelled`).
- Reads: `list_events(since_cursor, kinds, limit)` (cursor = strictly-greater
  id, durable order, capped at 1000), `has_more_events`, `last_event_id`.
- Consumer acknowledgements: `get_consumer_cursor` / `set_consumer_cursor`
  with **monotonic** updates — a stale ack can never move a cursor backwards
  (`test_consumer_cursors_are_monotonic`).

### 2.3 Durable task layer (`src/agent_bridge/taskstore.py`, `tasks.py`)

- `TaskStore` owns task persistence; `TaskManager` is the sole state mutator
  (single source of truth, mirroring the `JobManager` discipline).
- Task states and transitions: `models.ALLOWED_TASK_TRANSITIONS` +
  `is_valid_task_transition`; optimistic concurrency via `expected_state`
  (`TaskConflictError`) so two concurrent claimants produce exactly one winner
  (`test_submit_attempt_claims_atomically`).
- `submit_attempt` commits the claim (READY→QUEUED), the attempt row, and the
  job creation+link atomically with rollback on failure; the returned job
  carries its `task_id`.
- Job-outcome mapping (`on_job_finished`, idempotent):
  - job COMPLETED → task AWAITING_REVIEW (never COMPLETED — a finished job
    only makes implementation *available for review*);
  - job FAILED `infrastructure` → task READY, **attempt budget not consumed**
    (the outcome is unknown; re-running is not a new attempt);
  - job FAILED other classes → budget consumed; READY while budget remains,
    else FAILED_ATTEMPTS;
  - job CANCELLED → task CANCELLED (no silent resubmission).
- Review gate: `approve` → AWAITING_INTEGRATION, `changes` → CHANGES_REQUESTED
  → straight back to READY, `reject` → CANCELLED. Integration gate: `merged` →
  COMPLETED (the only path to task completion, and it unblocks dependents),
  `conflict` → ESCALATED, `rejected`/`skipped` → CANCELLED. The runtime
  records decisions; it never executes git merges itself.
- Dependencies: `task_deps` edges, cycle rejection on add, `resolve_ready`
  promotes PENDING_DEPS tasks whose dependencies are all COMPLETED.
- Crash repair (`reconcile_tasks`, run at service startup): releases claims
  whose attempt never received a job; re-applies outcomes for jobs that
  finished without the task transitioning.

### 2.4 Non-destructive restart recovery (`service.py`, `adapters/session_driver.py`, `jobs.py`)

Startup now runs four phases:

1. **Adapter recovery** — each adapter classifies the non-terminal jobs it
   owns (`ASSIGNED`, `RUNNING`, `CANCEL_REQUESTED`) via
   `WorkerAdapter.recover_jobs(jobs) -> RecoveryReport`:
   - session located and settled → **collected** through the same result path
     as a live watch (`started=None`, so the result carries no fabricated
     duration);
   - session located and still running → **reattached** (watcher restarted);
   - `CANCEL_REQUESTED` → session aborted and the cancel **confirmed**
     (the only abort case — the cancel request survives the restart);
   - session unlocatable or endpoint unreachable → **pending** with a reason.
   The OpenCode driver locates sessions through `GET /api/session` matched by
   the `agent-bridge <job_id>` title convention (the legacy `GET /session`
   list is project-scoped and misses worktree sessions).
2. **Legacy recovery** for jobs whose adapter could not classify them
   (stateless adapters such as the mock): `recover_interrupted(job_ids=...)`
   is now *scoped* to the unresolved set; RUNNING → FAILED
   (`error_class=infrastructure`), ASSIGNED → QUEUED (`job.requeued` event).
   Mock-worker behavior is otherwise unchanged.
3. **Task-layer repair** (`reconcile_tasks`).
4. **Dispatch** of QUEUED jobs (unchanged).

**Bounded reconciliation** for pending jobs: bookkeeping lives in job metadata
(`metadata.recovery = {pending, attempts, first_at, last_at, reason}`), so a
second restart resumes the same budget instead of starting over. A background
loop re-classifies on an interval (default 60 s, configurable); after
`recovery_max_attempts` (default 3) unlocatable jobs are failed explicitly
with an `infrastructure`-classified, restart-aware error and a
`job.recovered_from_restart(action=exhausted)` event — never silently, never
with a fabricated success.

**Recovery-race repair** in `_on_finish`: a job collected during startup
reconciliation may still sit in ASSIGNED (the service never observed the
RUNNING transition). The finish path repairs the edge (mark_running →
complete) instead of dropping the result; a genuinely duplicate finalize is
logged, never raised.

### 2.5 Error classification (`models.classify_job_error`)

Deterministic string mapping of the bridge's controlled failure formats:

| Message shape | Class |
|---|---|
| `opencode connection error: …` | `infrastructure` |
| `dispatch failed: …` | `infrastructure` |
| `… interrupted by server restart …` | `infrastructure` |
| `worker '…' unavailable: …` | `infrastructure` |
| `opencode watcher error: …` | `unknown` |
| stall / wait-bound / no-reply / typed worker errors | `worker` |
| empty/None | `unknown` |

All production `fail_job` call sites classify (service finish path, recovery
exhaustion, scheduler dispatch failure, legacy recovery). `error_class=None`
remains possible only for records predating Phase 4B. The classifier never
returns `semantic` from a message alone — semantic verdicts belong to the
review layers (§11.4 of the 4A design).

### 2.6 MCP tools (`server.py`)

Original five unchanged: `worker_list`, `worker_start`, `worker_status`,
`worker_result`, `worker_cancel`.

Phase 4B additions:

| Tool | Purpose |
|---|---|
| `worker_status_many(job_ids)` | batched status; unknown ids reported in `missing` |
| `worker_await(job_id, timeout_seconds)` | bounded wait for terminal state; **capped at 25 s** (the MCP client registers this bridge with a 30 s tool timeout); timeout returns `pending=True` |
| `worker_events(since_cursor, kinds, limit)` | append-only event deltas with cursor + `has_more` |
| `project_create(name, repo_path)` | durable project container |
| `task_create(title, spec, repo_path, …)` | durable task (READY without deps, PENDING_DEPS with) |
| `task_list(project_id, state, limit)` | filtered listing |
| `task_get(task_id)` | single task with state and budget |
| `task_submit(task_id, worker_id, notes)` | atomic claim + dispatch; QUEUED if no capacity |
| `task_cancel(task_id, reason)` | cancel task and its in-flight job |

---

## 3. Deviations from the 4A design (documented decisions)

1. **`task_create` and `project_create` MCP tools added** although the 4A tool
   list did not include them: without a creation path the task layer is
   unreachable through MCP, which would make 4B untestable and unusable by the
   primary session. They are additive and do not alter any 4A tool.
2. **Event kinds beyond the 4A closed taxonomy**: `job.created`,
   `worker.unavailable`, `worker.recovered`, and the per-target-state `task.*`
   kinds (`task.review_requested`, etc.) were added because consumers need
   granular, filterable streams; the 4A kinds (`job.assigned`, `job.running`,
   `job.completed`, `job.failed`, `job.cancel_requested`, `job.cancelled`,
   `job.requeued`, `task.created`, `job.reattached`,
   `job.recovered_from_restart`) are all present with the documented meanings.
3. **`worker_await` cap of 25 s** (4A said "bounded ≤ 25 s" as a requirement;
   the implementation enforces the cap server-side rather than trusting the
   caller).
4. **Recovery defaults** (3 attempts, 60 s interval) are implementation
   choices within the 4A "bounded retries" requirement; both are constructor
   parameters so tests and deployments can tighten them.
5. **`_on_finish` ASSIGNED-repair** instead of changing the `FinishHandler`
   callback signature: keeps the 4-tuple contract (all existing adapter tests
   unchanged) while fixing the collect-vs-ASSIGNED race.

---

## 4. Migration and production state

- The production database `data/agent_bridge.db` is **untouched**: verified
  read-only, `PRAGMA user_version = 0` as of this writing. It will migrate
  automatically and additively on the next real bridge startup with 4B code;
  no manual step is required and no data is rewritten.
- The live defect that motivated this phase is recorded in the 4A audit (§2):
  jobs `job-7dc978444af9` and `job-9799eda302e8` were FAILED by the old
  restart path. Those historical rows keep `error_class = NULL` (records
  predating classification); new failures are always classified.
- **No service was restarted, no unit changed, no OpenCode/worker
  registration/llama-swap/model/tunnel/:5807 touched** during this phase.

---

## 5. Tests

Hermetic suite: **252 tests, all passing** (`.venv/bin/pytest`, exit 0;
baseline before Phase 4B: 186).

### 5.1 New test files

| File | Covers |
|---|---|
| `tests/test_migration.py` | fresh-DB schema version, replay safety, newer-version rejection, v0→v1 migration of a database with live rows, accessor properties |
| `tests/test_error_classification.py` | every classifier mapping, closed taxonomy, empty/None → unknown, no semantic invention |
| `tests/test_events.py` | creation/transition/failure/cancel events, atomicity (rejected transition leaves no event), cursor order, kind filter, `has_more`, monotonic consumer cursors, payload round-trip |
| `tests/test_tasks.py` | creation, dependency resolution, cycle rejection, atomic claim, outcome mapping (incl. infrastructure no-budget rule and budget exhaustion), review/integration gates, blocking, cancellation, crash reconciliation, direct-job no-op |
| `tests/test_recovery_reattach.py` | pending bookkeeping survives restart, retry loop collects a late-appearing session, exhaustion fails with infrastructure class, cancel survives restart, mock-worker legacy fallback |

### 5.2 Replaced tests (old destructive expectations → new behavior)

| Old test (encoded the defect) | Replacement |
|---|---|
| `test_restart_recovery_opencode_worker` (asserted FAILED + "restart" after restart) | same name, now asserts the job stays RUNNING, becomes pending, and a `job.recovered_from_restart` event is logged |
| `test_reconcile_aborts_unfinished_sessions` (asserted orphan aborted) | `test_recover_jobs_collects_settled_and_reattaches_running` + `test_recover_jobs_unlocatable_becomes_pending` + `test_recover_jobs_honors_cancel_requests` + `test_recover_jobs_empty_is_noop` |
| `test_service_startup_reconciles_orphans` (asserted FAILED + abort) | `test_service_startup_reattaches_live_session` + `test_service_startup_collects_session_settled_during_outage` |
| `test_reconcile_empty_set_is_noop` | folded into `test_recover_jobs_empty_is_noop` |

The replacements are **stronger**, not weaker: they assert the positive
recovery outcomes (collected result present, watcher reattached, cancel
confirmed) and the explicit-exhaustion path, instead of merely asserting a
failure message.

### 5.3 Preserved behavior (regression evidence)

- Mock-worker tests pass unchanged (`tests/test_server.py`,
  `tests/test_lease.py`, `tests/test_jobs.py`): stateless adapters keep the
  legacy recovery semantics, now infrastructure-classified
  (`test_mock_worker_falls_back_to_legacy_recovery`,
  `test_startup_takes_over_when_lease_owner_dead`).
- Worktree tests green (acceptance criterion 6).
- Lease/ownership tests green: startup skip-while-alive, takeover-when-dead,
  dispatch-stop-on-loss all unchanged.

---

## 6. Real-E2E scripts (updated, NOT executed)

Both scripts encode the old destructive expectations in their crash/restart
scenarios. They were updated to the new semantics and carry in-file NOTEs that
they were **not re-executed** during Phase 4B (they require the dedicated
worker server `agent-bridge-opencode-worker` and credentials at
`~/.config/agent-bridge/bridge.env`; running them also restarts bridge
processes, which this phase was scoped not to do):

- `scripts/e2e_opencode_real.py` — `scenario_bridge_crash`: expectation changed
  from "FAILED + session aborted" to "COMPLETED + result collected + session
  left intact"; new `CRASH_RECOVERY_TIMEOUT = 600 s` accounts for the bounded
  reconciliation retries; module docstring and `--skip-crash` help updated.
- `scripts/e2e_concurrent_real.py` — `scenario_mcp_loss` and
  `scenario_session_restart`: expectation changed from "FAILED (explicit)" to
  "reattached → COMPLETED with result"; the restart scenario additionally
  asserts the startup summary reports the reattachment; worktree-preservation
  assertions kept; module docstring updated.

These scripts must be run manually (in disposable `/tmp` repos, per their own
safeguards) before crash recovery is trusted in production. Until then, the
hermetic proofs in §5 are the evidence.

---

## 7. Findings carried over from the 4A audit (recorded, not fixed)

The 4A audit (§2, §17) recorded deployment findings that remain true and
untouched by this phase; they are listed here so the 4B report is
self-contained:

- Both worker servers (`:4098`, `:4099`) use provider baseURL
  `http://127.0.0.1:8082/v1` — an **unsupervised SSH tunnel** to thor128-2
  (4A decision D6 records the risk; no systemd supervision was added).
- thor128 llama-swap `:8080` (qwen4 default alias, `--parallel 2`) and the
  dedicated llama-server `:8083` are **not referenced by any worker config**.
- A second llama-server on `:5807` (same model/flags) has an unconfirmed
  purpose (4A open question Q2).
- The three `remote-model` registry entries are mock adapters, not real
  inference endpoints.

No configuration, registration, model load, tunnel, or port was changed.

---

## 8. Out of scope (deliberately not implemented)

Per the phase boundary: the Phase 4C runtime daemon (`agent-bridge-runtime.service`),
the manager service and `ManagerAdapter`, the principal-engineer escalation
pipeline, `escalations`/`principal_packets`/`metrics_counters` tables, the
manager dispatcher, deadlines/idle detection, and `bridge_metrics`. The schema
migration already creates the `events`/`manager_state` tables the 4C runtime
will use, but no 4C logic depends on them yet.

---

## 9. Acceptance criteria status (4A §20, Phase 4B subset)

| # | Criterion | Status |
|---|---|---|
| 1 | Migration upgrades a v0 DB in place; all existing hermetic tests pass; new tests pass | **Met** — `test_migration.py` proves in-place v0→v1 with live rows; 252/252 hermetic tests pass |
| 2 | Session settled during restart is collected to COMPLETED with result + telemetry (E2E R1, live) | **Implemented + hermetically proven** (`test_service_startup_collects_session_settled_during_outage`, retry-loop collection test); live E2E **pending** (§6) |
| 3 | Still-running session reattached and completes normally (E2E R2, live) | **Implemented + hermetically proven** (`test_service_startup_reattaches_live_session`); live E2E **pending** (§6) |
| 4 | Every FAILED job carries an `error_class`; infrastructure interruptions do not consume task budgets | **Met** — all `fail_job` sites classify; `test_infrastructure_failure_does_not_consume_budget` proves the budget rule |
| 5 | `worker_events`/`worker_status_many`/`worker_await` function within the 30 s client timeout; direct-mode behavior unchanged | **Met** — await capped at 25 s; original five tools untouched and green |
| 6 | Worktree/branch preservation rules unchanged | **Met** — worktree tests green |

---

## 10. Changed files

**Source:** `models.py`, `storage.py`, `jobs.py`, `scheduler.py`, `service.py`,
`server.py`, `adapters/base.py`, `adapters/session_driver.py`; new
`taskstore.py`, `tasks.py`.

**Tests:** new `test_migration.py`, `test_error_classification.py`,
`test_events.py`, `test_tasks.py`, `test_recovery_reattach.py`; updated
`test_opencode_adapter.py`, `test_server.py`, `test_pool.py` (availability
callback signature).

**Scripts:** `e2e_opencode_real.py`, `e2e_concurrent_real.py` (expectations
updated; not executed).

**Docs:** this report; `docs/phase-4a-hierarchical-orchestration.md` (the
approved design, unchanged by this phase).

All pre-existing uncommitted work from Phases 3A/3B/4A is preserved; nothing
was committed, pushed, or merged.
