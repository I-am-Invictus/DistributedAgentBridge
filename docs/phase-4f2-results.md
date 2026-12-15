# Phase 4F.2 — Deployment Blocker Closure and Autonomous Integration

**Date:** 2026-12-14.
**Type:** Implementation phase. Closes the two deployment blockers identified
by Phase 4F.1 (B1 — no safe git integration executor; B2 — the runtime daemon
never starts the manager dispatcher), verifies the B3 repository-identity
question read-only, and adds the minimal operator-visibility surfaces and
configuration reference needed for unattended hierarchical operation.

**Constraints honored (4F.1 §10):** no production service restarts; the
running bridge (pid 33535) was not touched; no systemd installs; the
production `config/workers.yaml` and `runtime.env` were not modified (the
`workers.yaml` diff in the working tree predates this phase — Phase 3B
`inference_group` work); no live database migration; no llama-swap, inference,
or tunnel changes; no orin access; no paid inference; ForgeCAD/SolidCraft/
SceneForge were read, never modified; nothing was merged into any real
repository; no commit, no push. All integration tests run against disposable
repositories under `tmp_path`.

---

## 1. Executive summary

1. **B1 is closed.** A safe git integration executor
   (`src/agent_bridge/integration.py`) now executes decided integrations:
   evidence prechecks, a detached staging merge, optional verification, and
   landing by fast-forward only (with `update-ref` compare-and-swap
   fallback). It never pushes, never force-updates, never silently resolves
   a conflict, and preserves staging evidence on failure. 20 hermetic tests
   plus a process-level simulation cover it.
2. **B2 is closed.** The runtime daemon now owns the manager dispatcher
   lifecycle (started at boot, supervised, gracefully stopped on SIGTERM) and
   runs a durable integration loop that executes pending integration requests.
   Hierarchical-mode projects are no longer inert under the daemon. The
   process-level simulation (`tests/integration/test_daemon_hierarchical_sim.py`)
   drives the full autonomous loop end to end against a real daemon
   subprocess and exits 0 on SIGTERM with both loops running.
3. **B3 is resolved (read-only).** `/home/nmc220/code/solidcraft` is the
   expected ForgeCAD-lineage repository: `origin` is
   `git@github.com:I-am-Invictus/ForgeCAD.git`, `upstream` is
   `git@github.com:tangency-labs/solidcraft.git`, `docs/DESIGN.md` and a
   project `AGENTS.md` exist, Phase 1A worker commits and
   `agent-bridge/job-*` branches are present, and the workspace crates
   described in the design exist. The 4A open question Q7 ("where is
   ForgeCAD?") is answered: the working repository is this checkout.
4. **Autonomous integration is opt-in per project.** A hierarchical project
   integrates without a second human confirmation only when the operator
   explicitly sets the `autonomous_integration` project-metadata flag.
   Everything else defaults to the existing record-only, manually executed
   path. The flag is part of a closed allow-list enforced at the service
   boundary.
5. **Review evidence now binds to the latest attempt.** A review verdict is
   only accepted when its `attempt_id` matches the task's latest attempt;
   stale or unbound approvals are refused. This closes the 4F.1 §3.3
   inconsistency where a review could authorize an integration for a task
   whose code had since changed.
6. **Operator visibility is complete.** Five new MCP tools (`project_list`,
   `project_update_metadata`, `escalation_list`, `integration_list`,
   `task_integrate`) bring the protocol surface to 27 operations, all
   1:1 with `DaemonClient` methods and MCP tool schemas.
7. **The full suite is green: 606 tests passed** (562 baseline + 44 new),
   exit code 0, ~102 s. No existing assertion was weakened; all adaptations
   were additive (new operation lists, new expected tool counts).
8. **A configuration reference exists.** `config/workers.yaml.example`
   documents every field (including the manager and cost sections) without
   touching the production registry; it is validated to load and to parse
   with the manager/cost sections present.

---

## 2. What was built

### 2.1 B1 — safe git integration executor (`src/agent_bridge/integration.py`)

`IntegrationExecutor` is the single code path that turns a decided
integration into repository state. It is deterministic Python: no inference,
no network, no paid API.

**Pipeline (`integrate(task_id, decided_by)`):**

1. **Precheck** (all failures are recorded, never raised as silent drops):
   - the task is `AWAITING_INTEGRATION` and has an open `requested`
     integration row;
   - the job is `COMPLETED` and the worker worktree exists and is clean;
   - the worker commit is reachable from the job branch;
   - the target repository exists, is a git repository, and the target
     branch's worktree is clean;
   - the review evidence binds to the latest attempt (§2.7);
   - authorization: `decided_by` must be present; the integration-auth
     policy (`manager_routine` vs. `principal`) is enforced via the same
     `IntegrationAuth` used by the record-only path.
2. **Staging merge:** a detached worktree is created under
   `tempfile.mkdtemp(prefix="agent-bridge-int-")/staging`; the worker
   commit is merged into a temp branch with `git merge --no-ff --no-edit`.
   A conflict is recorded as `conflict` and the task escalates; the staging
   worktree is preserved as evidence.
3. **Verification (optional):** if the project metadata carries a
   `verification_command`, it runs in the staging worktree with a timeout.
   No command configured → `{"status": "not_configured"}` (allowed).
   Failure or timeout → `verification_failed`, task escalates, staging
   evidence preserved.
4. **Landing:** the merge is landed into the target branch by
   `git merge --ff-only <merge_sha>` inside the branch's own worktree when
   that is possible; otherwise by
   `git update-ref -m ... refs/heads/<target> <merge_sha> <old_sha>`
   (compare-and-swap — the landing is refused if the tip moved). **No
   `git push` exists anywhere in the executor.**
5. **Finalize:** on success the integration row is updated to `merged` with
   full evidence (`worker_commit`, `target_branch`, `review_ref`,
   `authorization`, `verification`, `landing` ref) and the task transitions
   to `COMPLETED` (`resolve_ready` runs). On `conflict` /
   `verification_failed` / `failed` the row records the failure class and
   the task transitions to `ESCALATED`. The executor never cancels a task
   and never converts a failure into a success.

**Failure classes** (`integration.py:66-71`): `precheck`, `authorization`,
`conflict`, `verification`, `landing`, `infrastructure`. Each maps to a
distinct recorded outcome; none is retried automatically beyond the durable
request's own re-delivery (the request row is idempotent:
`find_pending_integration` + `request_integration` make re-execution safe).

**Recovery:** if the worker commit is already an ancestor of the target tip
(crash between landing and finalize), the executor finalizes the row as
`merged` with `verification.status == "recovered"` and does not re-merge.

**Concurrency:** one executor instance serializes integrations with an
internal lock; the daemon runs a single loop thread, so two integrations
never interleave in the same repository.

**Durable queue:** `TaskManager.request_integration(...)` inserts an
idempotent `requested` row without transitioning the task (the task stays
`AWAITING_INTEGRATION` until the executor finalizes it);
`TaskManager.finalize_integration(...)` is the only writer that updates an
integration row and transitions the task, guarded against terminal rows and
terminal task states. `TaskStore.list_integrations` supports filtering by
status/task/project for the operator surfaces.

### 2.2 B2 — daemon-owned manager dispatcher and integration loop

`src/agent_bridge/runtime/daemon.py`:

- **Startup step 9** builds the manager dispatcher exactly as the service
  does (`build_manager_dispatcher`), tolerating adapter/config failures (the
  daemon still starts; the manager section is simply inert and logged).
  The `RuntimeDaemon` is the **only** lifecycle owner: a second dispatcher
  on the same database is never started (the lease already prevents a second
  daemon; the dispatcher task is started once, here).
- **Supervision:** the dispatcher runs as an asyncio task; completion is
  observed via a done-callback so a crashed dispatcher is visible in the
  daemon log instead of dying silently.
- **Integration loop:** a daemon **thread** runs `IntegrationExecutor.
  process_pending()` every `integration_poll_seconds` (default 2.0). A
  thread (not `asyncio.to_thread`) is deliberate: `asyncio.run` waits for
  running `to_thread` calls, and a 600 s verification would stall shutdown
  behind it (measured: a 3 s `to_thread` call delayed process exit by
  3.00 s). The thread checks a stop event each poll.
- **Graceful shutdown:** `_stop_loops()` stops the integration loop
  (grace `integration_stop_grace_seconds`, default 2.0) and the manager
  dispatcher (grace `manager_stop_grace_seconds`, default 5.0) before the
  runtime releases the lease. SIGTERM still exits 0 (verified in the
  process simulation and `test_mcp_daemon_mode.py`).
- **Redelivery:** `poll_once` does not ack the cursor when the manager
  invoke fails, so a batch is redelivered after a restart — the same
  at-least-once semantics the hermetic dispatcher tests assert, now proven
  at process level.

### 2.3 Schema v4 (`src/agent_bridge/storage.py`)

`SCHEMA_VERSION = 4`. Additive, idempotent migration: seven new columns on
`integrations` — `worker_commit`, `target_branch`, `review_ref`,
`authorization`, `verification`, `failure_class`, `rollback_ref` — plus
`idx_integrations_status`. Replaying the migration on a v3 database is a
no-op; the v0→v3 path is unchanged. The production database was **not**
migrated (4F.1 §10.2 procedure still applies at deploy time).

### 2.4 Autonomous integration opt-in

`ProjectManager` metadata is a closed allow-list
(`service.py:PROJECT_METADATA_KEYS`): `autonomous_integration` (bool,
default off) and `verification_command` (str). Both are set through
`project_update_metadata` (new RPC/MCP tool) and are the only inputs to the
autonomous path:

- Decision applier (`manager/decisions.py`): a `merged` integration
  directive on an **autonomous** project opens a durable request
  (`integrations_requested` on the applied decision) instead of only
  recording the decision; on a non-autonomous project the directive keeps
  the existing record-only semantics.
- The daemon integration loop executes whatever requests exist; the request
  row itself carries the authorization evidence, so the executor re-checks
  policy at execution time (a request created before a policy change is
  re-evaluated, not blindly executed).

### 2.5 Operator visibility — five new surfaces (27 operations total)

| Operation | Purpose |
| ---| --- |
| `project_list` | List projects with mode, metadata, and counters. |
| `project_update_metadata` | Set `autonomous_integration` / `verification_command` (allow-list enforced). |
| `escalation_list` | Open escalations with fingerprint, age, and task binding. |
| `integration_list` | Integration rows filtered by status/task/project, with executor evidence. |
| `task_integrate` | Manual execution of one decided integration (synchronous; see §7 caveat). |

All five are registered in `runtime/protocol.py` (27 ops), implemented as
`DaemonClient` methods, exposed as MCP tools with strict params schemas, and
covered by surface-parity tests (`test_runtime_protocol.py`,
`test_server.py`, `test_operator_visibility.py`). `IntegrationPrecheckError`
subclasses `ValueError` so handlers and clients translate it uniformly; the
protocol maps it to `ERROR_CONFLICT`.

### 2.6 Configuration reference (`config/workers.yaml.example`)

An annotated, loadable example covering the worker registry (including
`inference_group`), the `manager` section, and the `cost` section, with the
manager/cost blocks commented out by default. Verified: it loads via
`load_workers` (manager=None, auth=manager_routine when commented) and
parses correctly when uncommented. The production `config/workers.yaml` was
not modified.

### 2.7 Review evidence binding to the latest attempt

`decisions.py` now stamps every review verdict application with
`attempt_id = latest_attempt(task).attempt_id`, and the executor refuses a
review whose `review_ref`/attempt binding does not match the task's latest
attempt (a task that was re-submitted after a failed review cannot be
integrated on the strength of the old approval). Covered by
`test_manager_components.py::test_applier_review_verdict_binds_latest_attempt`
and executor precheck tests.

---

## 3. B3 — ForgeCAD/SolidCraft identity verification (read-only)

All checks were read-only git/file inspections of `/home/nmc220/code/
solidcraft`; nothing in that repository was modified.

| Check | Result |
| --- | --- |
| `origin` remote | `git@github.com:I-am-Invictus/ForgeCAD.git` — **Verified** |
| `upstream` remote | `git@github.com:tangency-labs/solidcraft.git` — **Verified** |
| `docs/DESIGN.md` | Present; describes Part Studio (lines 11–13, 117), Phase 1A-T4 (line 68), Phase 1B objectives A/B (lines 70–72, 549, 761–762) — **Verified** |
| Project `AGENTS.md` | Present — **Verified** |
| Phase 1A worker output | Commit `14bbdae0c4` ("workspace: the manifest data model crate (Phase 1A-T1)") present; `agent-bridge/job-*` branches exist — **Verified** |
| Workspace crates | `crates/workspace` present; `crates/engine/src/{schema,cmd}/workspace.rs` present — **Verified** |
| Migration notes | `docs/decisions/MIGRATION-FROM-FORGECAD.md` present — **Verified** |

**Conclusion:** the repository at `/home/nmc220/code/solidcraft` is the
ForgeCAD-lineage working repository the pilot plan expects (4A Q7 answered).
It is a fork of `tangency-labs/solidcraft` under the I-am-Invictus GitHub
account, with Phase 1A bridge-produced commits already on it. The bounded
pilot (4F.1 §12) can target it; the operator still decides when.

---

## 4. Cost-first orchestration — compliance mapping

Against the 15 canonical principles (`docs/cost-first-orchestration.md`),
for the changes in this phase:

| Principle area | Assessment | Evidence |
| --- | --- | --- |
| Deterministic runtime for monitoring/scheduling | **Supported** | Executor and loops are deterministic Python; no inference in any new code path; 606 tests run credential-free. |
| Local models for routine management | **Supported (unchanged)** | Manager routing/cost policy untouched; the daemon starts the same dispatcher the service builds. |
| External frontier models only for high-value decisions | **Supported (unchanged)** | No new external caller; `authorize_external` remains the single gate. |
| Automatic paid API invocation disabled by default | **Supported** | `economy_hybrid` default profile unchanged; autonomous integration executes git operations, never inference. |
| Local-only operation fully supported | **Supported** | The whole 4F.2 loop (worker commit → manager decision → integration) runs against fake local servers in tests; no cloud dependency added. |
| Bounded retries / no runaway work | **Supported** | Integration requests are idempotent and re-deliverable; verification has a timeout; loops have stop events and grace periods. |
| Measurable engineering output | **Supported (extended)** | `integration_list` now exposes executor evidence (worker commit, verification result, failure class) — the integration outcome is auditable per row. |
| Cost/usage telemetry honesty | **Supported (unchanged)** | No cost model changes; unknown usage still recorded as `usage_unknown`. |

No principle required deferral in this phase. The one honest limitation
carried from 4F.1 §15 (local duration/rework not tracked) is unchanged.

---

## 5. Test evidence

**Full suite: 606 passed, exit 0** (`.venv/bin/pytest`, ~102 s). Baseline
was 562 (4F.1 §2); 44 tests are new:

| File | New | Covers |
| --- | --- | --- |
| `tests/test_integration_executor.py` | 20 | Precheck refusals, staging merge, conflict → ESCALATED, verification failure/not-configured, ff-only and CAS landing, no-push invariant, recovered-commit path, idempotent re-execution, authorization enforcement. |
| `tests/test_operator_visibility.py` | 10 | The five new surfaces: filtering, allow-list enforcement, response shapes, error translation. |
| `tests/test_manager_lifecycle.py` | 8 | Dispatcher build/start/stop, redelivery of unacked batches, integration loop poll/stop, daemon supervision. |
| `tests/integration/test_daemon_hierarchical_sim.py` | 1 | **Process-level**: real daemon subprocess + fake manager/worker OpenCode servers + disposable git repo; full autonomous loop; SIGTERM exit 0 with both loops running. |
| `tests/test_mcp_daemon_mode.py` | +1 | New tools appear on the MCP surface and route through the daemon. |
| `tests/test_manager_components.py` | +4 | Autonomous directive routing, attempt-bound review verdicts, non-autonomous record-only path, metadata allow-list. |

Adaptations to existing tests were additive only: `EXPECTED_OPERATIONS`
gained five entries (27), the MCP tool-surface block gained five tools. No
existing assertion was removed or weakened.

**Process simulation detail** (`test_daemon_hierarchical_sim.py`): the
daemon runs as a real subprocess with a config pointing at two fake
OpenCode servers on loopback. The controlled worker's `work_fn` hook
(`tests/fake_opencode.py`, additive — defaults `None` preserve all existing
behavior) makes a real git commit inside the provisioned worktree with zero
inference. The scripted manager's `reply_fn` parses the rendered packet and
answers the review batch with approve + `merged` directive, then an empty
decision. Asserted end state: task `COMPLETED`; one `merged` integration
row with full evidence; the worker commit is an ancestor of `main`; the
committed file is present in the operator working tree; the worker branch
still exists; the manager and worker sessions ran in the expected
directories; `daemon.terminate() == 0`.

---

## 6. Guarantees and invariants

- **No push, ever.** The executor contains no `git push`; landing is
  local-only (ff-only merge or `update-ref` CAS). Publishing is an explicit
  operator action.
- **No silent failure handling.** Every non-success path records a
  failure class and escalates the task; nothing is retried into success.
- **No auto-merge.** Integration executes only a decided, authorized
  directive; autonomous execution requires the explicit per-project opt-in.
- **Evidence preserved on failure.** Staging worktrees, conflict state, and
  verification output remain inspectable after a failed integration.
- **Idempotent durability.** Requests re-deliver safely; recovered commits
  finalize without re-merge; the integration row is the single record.
- **Single lifecycle owner.** Only the `RuntimeDaemon` starts/stops the
  manager dispatcher and integration loop; a second daemon on the same DB
  is refused by the lease.
- **Workers never merge.** Unchanged from 4A: worker branches are created
  and preserved; integration happens in dedicated staging worktrees owned
  by the executor.

---

## 7. Known limitations and deferred items

- **`task_integrate` is synchronous.** A long `verification_command` blocks
  the RPC call for its duration; the daemon's automatic loop is the
  production path (2 s poll, bounded by the verification timeout). The tool
  exists for operators who want immediate, explicit execution.
- **The production database is still at schema v3.** The v4 migration runs
  automatically on next daemon/service start against the live DB — the
  operator should follow the 4F.1 §10.3 backup procedure first.
- **The running bridge (pid 33535) is still stale** (4F.1 §5.4). Restarting
  it onto the new code is an operator decision with the documented rollback
  plan; not performed here.
- **Local duration/rework metrics** remain untracked (carried from 4F.1
  §15, principle 12 partial).
- **The bounded pilot on solidcraft** (4F.1 §12) is unblocked by B3 but not
  started; it needs the operator's go-ahead and the deployment commands
  from 4F.1 §16.

---

## 8. Files changed in this phase

**New:** `src/agent_bridge/integration.py`, `config/workers.yaml.example`,
`tests/test_integration_executor.py`, `tests/test_operator_visibility.py`,
`tests/test_manager_lifecycle.py`,
`tests/integration/test_daemon_hierarchical_sim.py`,
`docs/phase-4f2-results.md` (this document).

**Modified:** `src/agent_bridge/storage.py` (schema v4),
`src/agent_bridge/models.py` (Integration evidence fields),
`src/agent_bridge/taskstore.py` (integration row CRUD + queries),
`src/agent_bridge/tasks.py` (`request_integration`,
`finalize_integration`), `src/agent_bridge/manager/decisions.py`
(autonomous routing, attempt-bound reviews), `src/agent_bridge/service.py`
(executor wiring, metadata allow-list, new list/update methods,
`integrate_task`), `src/agent_bridge/runtime/daemon.py` (dispatcher +
integration loop lifecycle), `src/agent_bridge/runtime/protocol.py` and
`runtime/client.py` (five new operations), `src/agent_bridge/server.py`
(five new MCP tools), `tests/fake_opencode.py` (`reply_fn`/`work_fn` hooks),
`tests/test_manager_components.py`, `tests/test_mcp_daemon_mode.py`,
`tests/test_runtime_protocol.py`, `tests/test_server.py`.

---

## 9. Recommended next steps (operator decisions — not executed)

1. Review this phase's diff (`git diff` in the working tree; the phase's
   changes are listed in §8) and the process simulation.
2. Decide on the deployment sequence from 4F.1 §16: back up the production
   database, restart the bridge onto the new code (schema v4 migrates
   automatically), and optionally repoint worker A to the idle `:8083`
   backend.
3. Decide whether to run the bounded pilot against
   `/home/nmc220/code/solidcraft` (B3 verified; 4F.1 §12 plan).
4. Commit the accumulated work in the organization proposed by 4F.1 §3.4
   (not executed; no commits were made in this phase).

## 10. Watchdog forensic follow-up

This follow-up preserves both ForgeCAD worktrees and does not retry, merge, or
discard either assignment. Worker A's worktree retains its uncommitted partial
implementation; Worker B's worktree remains unchanged. The authoritative Chief
Engineer session is `ses_d84ea7054ffejVMM1JrKjinzbg`, created at 19:02:20Z on
the primary OpenCode server with no parent session. The alternate
`ses_d84dce112ffejVMM1JrKjinzbg` has no matching local OpenCode log record and
is treated as an incorrect handoff association. Worker session IDs remain
separate and are recorded on their respective jobs.

The failure mechanism was a progress-observation bug, not evidence that the
worker endpoint was dead: the watcher compared compact message shape only,
while tool execution continued and telemetry recorded successful reads, edits,
and shell commands. The watcher now distinguishes endpoint liveness from
meaningful progress, fingerprints raw message/tool state, reconciles a stalled
session before finalizing it, emits `task.worker_stalled` for hierarchical
manager action, and supports a separate configurable assignment wall-clock
budget. Neither setting increases the existing 900-second watchdog.

Cost-first compliance for this follow-up:

1. Implemented and verified: deterministic monitoring, no inference in the
   watchdog; `session_driver.py` and the full pytest suite.
2. Partially implemented: local OpenCode workers remain the routine path;
   production worker configuration is unchanged until approval.
3. Implemented and verified: model invocation remains adapter/config driven;
   no new invocation path was added.
4. Implemented and verified: tests and runtime operation do not require an
   external model or subscription.
5. Implemented and verified: no automatic paid inference was introduced.
6. Implemented and verified: `ManagerDispatcher` remains event-driven and now
   accepts `task.worker_stalled`.
7. Implemented and verified: existing debounce/batching remains in the
   dispatcher; no polling-based inference was added.
8. Implemented and verified: packets remain bounded; telemetry uses compact
   hashes and no raw transcript is exposed.
9. Implemented and verified: stalled sessions are reconciled before failure;
   no retry, reassignment, merge, or discard is automatic.
10. Implemented and verified: worker/session selection remains registry and
    adapter based, with no provider-specific core change.
11. Architecturally supported but not implemented here: future low-cost model
    routing remains in the existing routing policy.
12. Partially implemented: existing token/tool telemetry remains available;
    assignment duration is now bounded, while local cost attribution remains
    deferred.
13. Implemented and verified: execution budgets are configurable per worker;
    existing cost and escalation budgets remain enforced.
14. Implemented and verified: slow inference alone does not trigger paid-model
    escalation or a longer watchdog.
15. Implemented and verified: focused adapter/task/manager tests and the full
   suite pass (`pytest -q`).

The hierarchical follow-up also adds manager-only `task_dispatches`, explicit
`task.delegation_requested` events, authenticated dashboard registration via
the narrow `project_create`/`project_set_mode` runtime operations, and
cumulative usage-total deduplication. The process-level simulation verifies
that an external MCP `task_submit` is rejected for hierarchical work while the
manager can dispatch the same READY task and coordinate the full worker/result/
integration lifecycle.
