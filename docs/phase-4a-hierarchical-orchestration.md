# Phase 4A — Hierarchical, Event-Driven Engineering Orchestration

**Status:** Design (no implementation). Prepared 2026-12-13 from a full
audit of the repository, its documentation, the Phase 3B measurement
artifacts, and the *live* deployment state on thor128 (read-only inspection).

**Scope of this phase:** architecture audit and detailed technical design
only. No production source, schema, MCP tool behavior, service,
configuration, or registration was modified while preparing this document.

Companion documents: [architecture.md](architecture.md),
[orchestration.md](orchestration.md),
[opencode-adapter.md](opencode-adapter.md),
[phase-3b-results.md](phase-3b-results.md),
[adr/0001-local-execution-independent-inference.md](adr/0001-local-execution-independent-inference.md).

---

## 1. Executive summary

The first real engineering trial (GPT lead in OpenCode delegating to Qwen4
workers through this bridge) succeeded functionally but was economically and
operationally wasteful:

- ~70% of the user's GPT subscription allowance was consumed in ~1 hour of
  orchestration.
- The frontier model performed routine monitoring: repeated `worker_status`
  polls, interleaved sleep commands, and reprocessing of its accumulated
  tool-call context on every turn.
- Two active jobs were lost to an Agent Bridge restart (direct evidence in
  the live database, §3.3).

The root causes are architectural, not incidental:

1. **Lifetime coupling.** The bridge runs as an MCP *stdio* child of the
   OpenCode session (`~/.config/opencode/opencode.jsonc` registers
   `scripts/run-bridge.sh`; `server.py:38-46` ties startup/shutdown to the
   MCP lifespan). When the session or client goes away, the process that
   owns the job watchers dies with it.
2. **Destructive restart recovery.** On restart, `JobManager.recover_interrupted`
   marks every `RUNNING` job `FAILED` ("work lost") and the OpenCode
   reconciler *aborts* the orphaned sessions — even sessions that had
   already finished successfully (`jobs.py:176-212`,
   `adapters/session_driver.py:235-293`).
3. **Polling is the only notification channel.** There is no event log, no
   wait primitive, and no way for the system to wake an idle model; the only
   contract is "poll `worker_status`" (`orchestration.md` §4). Every poll is
   a frontier-model turn over an ever-growing context.

Phase 4A designs the fix as an **incremental extension**, not a rewrite:

- A **durable engineering task layer** (projects → milestones → tasks →
  dependencies → attempts → jobs) above the existing, unchanged job layer.
- A **durable event log** with cursors, acknowledgments, and replay, so
  consumers react to events instead of polling.
- **Reattach-style restart recovery**: a restarted runtime *collects* results
  from sessions that settled and *reattaches* watchers to sessions still
  running, instead of aborting and failing them.
- A **persistent orchestration runtime daemon** (systemd user unit) that
  owns watchers, monitoring, deadlines, and retries deterministically — no
  LLM inference is required for any routine operation. The MCP stdio server
  becomes a thin client with an in-process fallback, preserving today's
  behavior exactly.
- A **replaceable local engineering manager** (Qwen4 via a dedicated
  OpenCode server) that is *invoked by the daemon on debounced event
  batches* — it never sleeps, never polls, and never needs to be continuously
  active.
- A **model-agnostic principal engineer interface** (GPT, initially manual)
  receiving compact planning/review/escalation packets, never worker
  transcripts.

Three orchestration modes are supported, all sharing one runtime:

1. **Direct** (today's mode, preserved): a primary model delegates and polls
   sparsely; improved with batched status/event tools to cut per-poll cost.
2. **Hierarchical** (the trial's target): principal engineer sets direction;
   local manager makes routine decisions; the runtime executes and monitors.
3. **Graph-autonomous** (optional): the runtime executes a pre-approved task
   dependency graph with no active manager; review gates still require a
   manager or principal engineer decision.

The primary success metric (§13) is **verified engineering output per unit
of frontier-model usage**. Phase 3B already proved the honest constraint that
shapes capacity planning here: worker count scales *agent execution*, not
inference capacity — two workers on the serialized Qwen4 backend delivered
0.71x baseline throughput ([phase-3b-results.md](phase-3b-results.md) §5).

---

## 2. Evidence-backed audit of the existing implementation

All line references are to the current working tree (which carries uncommitted
Phase 3B changes; those were preserved and inspected as-is).

### 2.1 Process model and MCP surface

- The bridge is a single-process MCP **stdio** server
  (`__main__.py:17-52`; `server.py:35-57`). `create_server` wires
  `BridgeService.startup()`/`shutdown()` into the MCP lifespan
  (`server.py:38-46`): **process lifetime == MCP client session lifetime**.
- Five tools, thin handlers over `BridgeService`
  (`server.py:59-110`): `worker_list`, `worker_start`, `worker_status`,
  `worker_result`, `worker_cancel`.
- The primary OpenCode registers it with a **30 s tool timeout**
  (`~/.config/opencode/opencode.jsonc`, `mcp.servers.agent-bridge.timeout =
  30000`). This bounds any future blocking-wait tool design (§8).
- `BridgeService` (`service.py:56-603`) owns the store, `JobManager`,
  `Scheduler`, adapter registry, the recovery lease, and the dispatch-sweep
  machinery. Worker completion arrives through synchronous callbacks
  `_on_event`/`_on_finish` (`service.py:549-574`) fired from in-process
  asyncio watcher tasks.

### 2.2 Job state machine and persistence

- States `QUEUED → ASSIGNED → RUNNING → {COMPLETED|FAILED|CANCEL_REQUESTED}`,
  with cooperative cancellation
  (`models.py:21-56`; transitions validated in `storage.py:136-187`). Only
  `JobManager` mutates state (`jobs.py:32-225`).
- SQLite, WAL, `busy_timeout=5000`, one connection behind an `RLock`
  (`storage.py:78-92`). Three tables: `jobs`, `job_logs`, `worktrees`
  (`storage.py:24-60`). `PRAGMA user_version` is **0** — no migration
  machinery exists yet (verified against `data/agent_bridge.db`).
- `JobResult` already carries per-job telemetry: `model_used`,
  `input_tokens`, `output_tokens`, `reasoning_tokens`
  (`models.py:102-110`), collected from OpenCode assistant messages
  (`session_driver.py:595-641`). This is the raw material for the efficiency
  metrics in §13.

### 2.3 Scheduling, capacity, and determinism

- `Scheduler.dispatch_job`/`dispatch_queued` with least-loaded worker choice
  and two-layer capacity enforcement: per-worker `max_concurrent_jobs` and
  inference-group aggregate caps (`scheduler.py:96-209`;
  `config/workers.yaml:24-26` declares `qwen4-thor128-2` cap 2).
- Event-driven queue drain: terminal transitions and worker-availability
  recovery trigger dispatch sweeps without any external trigger
  (`service.py:576-604`, decision D4). **This is already the event-driven
  seed** the V2 design extends: the runtime reacts to state changes without
  LLM involvement.
- Cancellation is cooperative and worker-confirmed
  (`scheduler.py:218-256`; `jobs.py:131-172`).

### 2.4 OpenCode adapter and completion detection

- `OpenCodeSessionDriver` (`session_driver.py:83-688`) is the reusable
  session engine; `OpenCodeAdapter` (`adapters/opencode.py:44-104`) adds
  per-job worktree provisioning.
- Completion is derived **deterministically** from the message log: settle
  rule = all assistant turns completed + newest has text/error + quiet window
  (`session_driver.py:416-486`). Documented OpenCode 1.18.27 signals
  (`/session/status`, `/wait`, SSE, `/diff`, project-scoped `/session`) are
  empirically dead ([opencode-adapter.md](opencode-adapter.md) §1).
  **Consequence for V2:** event delivery to the runtime must remain
  poll-based *inside the daemon* (zero LLM cost); only *manager/principal*
  invocation can be truly push-based, and only via daemon-initiated HTTP.
- Watcher failures, stalls (900 s default), and the 6 h wait bound are
  configured in `session_driver.py:74-80`.
- Health monitoring: background `/global/health` probe flips cached
  availability and triggers sweeps on recovery
  (`session_driver.py:369-400`; `service.py:601-604`).

### 2.5 Restart recovery — the audited failure mode

Startup sequence (`service.py:310-357`): reconcile → recover → dispatch,
guarded by the v2 lease (`service.py:110-306`; `<db>.lease` carries
`lease_id`, pid, heartbeat; TTL takeover; ownership rechecked before every
phase and sweep).

The recovery semantics are the problem:

1. `adapter.reconcile(stale)` **aborts** OpenCode sessions whose assistant
   turns are not all completed — and, per
   [opencode-adapter.md](opencode-adapter.md) §6, also aborts a session that
   *just finished* but whose completion was never collected
   (`session_driver.py:235-293`).
2. `JobManager.recover_interrupted` marks every `RUNNING` job `FAILED` with
   "interrupted by server restart; work lost, re-submit the task"
   (`jobs.py:176-212`). There is **no path** by which a job whose worker
   session actually completed during the outage can be recovered.
3. The infrastructure interruption is not distinguished from a real worker
   failure: both land as `FAILED` with an untyped error string. No
   `error_class` exists anywhere in the schema.

**Live evidence** (`data/agent_bridge.db`, queried read-only during this
audit):

```
job-7dc978444af9  FAILED  interrupted by server restart; work lost, re-submit the task
job-9799eda302e8  FAILED  interrupted by server restart; work lost, re-submit the task
```

These are the two jobs from the reported trial incident. The worktrees
survive (4 active worktree rows), so the *code* is inspectable — but the job
records, results, and telemetry are lost, and the sessions were aborted.

Phase 3B scenario T9b verified this behavior as *specified* (bridge SIGKILL →
explicit FAILED, no silent retry —
[phase-3b-results.md](phase-3b-results.md) §3 T9b). The specification itself
is what Phase 4B changes.

### 2.6 What is reusable vs. what must extend

| Capability | Location | Phase 4 verdict |
| --- | --- | --- |
| Job state machine + validated transitions | `models.py:21-61`, `storage.py:136-187` | **Reuse unchanged** as the execution layer |
| SQLite store, WAL, multi-process safety | `storage.py:75-92` | **Reuse**; add additive tables + `user_version` migration |
| JobManager transitions/logs | `jobs.py` | **Reuse**; add event emission at transition points |
| Scheduler + capacity caps + sweeps | `scheduler.py`, `service.py:576-604` | **Reuse**; extend with deadlines/retry policies |
| Recovery lease (single-owner dispatch) | `service.py:110-306` | **Reuse**; becomes the daemon's lease; extend to manager lease |
| OpenCode session engine + completion detection | `session_driver.py` | **Reuse**; add *collect-or-reattach* recovery mode |
| Reconcile (abort orphans) | `session_driver.py:235-293` | **Replace** with classify-then-act (§11) |
| Worktree isolation + safety rules | `worktrees.py:8-17,60-155` | **Reuse unchanged** |
| Result telemetry (`model_used`, tokens) | `models.py:102-110`, `session_driver.py:595-641` | **Reuse** as metrics source |
| `RUNNING → FAILED` restart recovery | `jobs.py:176-212` | **Replace** (§11) |
| Event log / cursors / waits | — | **New** (§8, §12) |
| Task layer (projects/milestones/tasks/deps/attempts) | — | **New** (§5, §12) |
| Persistent runtime daemon | — | **New** (§9, §16) |
| Manager adapter | — | **New** (§9) |
| Principal engineer packet interface | — | **New** (§10) |
| Error classification | — | **New** (§11.4) |

### 2.7 Test and verification assets

- Hermetic suite: 14 test modules, 186 tests passing at Phase 3B close
  (`tests/`, including `fake_opencode.py` — a scriptable fake of the
  *empirical* API, `test_lease.py`, `test_pool.py`,
  `test_result_telemetry.py`).
- Real E2E harnesses: `scripts/e2e_opencode_real.py`,
  `scripts/e2e_concurrent_real.py`, `scripts/e2e_pool_real.py` (all in
  disposable `/tmp` repos; never touch the primary session).
- `scripts/verify_worker_config.py` compares registry-expected inference
  endpoints against live worker server configs — reused in §16 for the
  deployment audit below.

---

## 3. Analysis of the first engineering trial

### 3.1 What the trial consumed

The trial ran the **direct mode**: GPT (principal OpenCode session, :4097)
held the orchestration loop itself. Per the trial report and the code's
contract:

- GPT called `worker_start`, then polled `worker_status` repeatedly, with
  `sleep` commands between polls (`orchestration.md` §4 explicitly instructs
  sparse polling — but "sparse" still means every poll is a full frontier
  turn).
- Every turn reprocesses the session's accumulated context. With N polls,
  the marginal cost grows superlinearly as the conversation grows.
- Worker jobs that outlived a bridge restart were destroyed by recovery
  (§2.5), forcing re-delegation — i.e., *more* frontier turns for work
  already done.

### 3.2 Where LLM inference was wasted

| Activity | Should require LLM? | Today |
| --- | --- | --- |
| Waiting for worker completion | No | GPT turns + sleeps |
| Detecting job terminal state | No | GPT polls (`worker_status`) |
| Reading compact status | Marginal | GPT turns over growing context |
| Deciding review/integration | **Yes** | GPT (correctly) |
| Restart reconciliation | No | Deterministic, but *destructive* (§2.5) |
| Queue draining | No | Already deterministic (D4 sweeps) ✓ |

The bridge already proved that routine monitoring can be deterministic
(sweeps, health probes, lease heartbeats). The trial's error was placing the
*monitoring loop* in the frontier model because the architecture offered no
other channel.

### 3.3 The restart incident

Two jobs failed with "interrupted by server restart; work lost" (§2.5 live
evidence). Chain of causation:

1. Bridge process (stdio child of the OpenCode session) terminated with the
   session — watchers died; nothing observed completion.
2. Worker sessions on :4098/:4099 (independent systemd units) kept running
   and may have completed successfully.
3. Next bridge startup aborted/recovered per `recover_interrupted`:
   sessions aborted, jobs FAILED, results discarded, worktrees preserved.
4. The lead had to re-delegate — paying frontier tokens twice for the same
   engineering work.

Note the asymmetry: worker *servers* are already resilient daemons; the
bridge runtime was the only non-resilient component in the job path, and it
was the one holding all observational state.

### 3.4 Lessons encoded into this design

1. Nothing that must survive a session may live in the session.
2. Recovery must *collect* what finished, not destroy what is unobserved.
3. The only acceptable polling is deterministic polling inside the runtime;
   models are invoked on events, not on timers.
4. Frontier usage must be measured, not assumed (§13); cached tokens are not
   free and OpenCode's displayed context utilization is not subscription
   consumption.

---

## 4. Existing architecture diagram

```
┌──────────────────────────── thor128 ────────────────────────────────────────────┐
│                                                                                  │
│  User ──► Primary OpenCode session (:4097, GPT lead)                             │
│              │ MCP stdio child process (dies with the session)                   │
│              ▼                                                                    │
│           agent_bridge process ── lease <db>.lease, SQLite (WAL)                 │
│              │  watchers = in-process asyncio tasks (die with the process)       │
│              │  recovery on startup: abort orphans + RUNNING→FAILED              │
│              │                                                                    │
│              ├─► worker A: opencode serve :4098 (systemd unit, resilient)        │
│              └─► worker B: opencode serve :4099 (systemd unit, resilient)        │
│                       │ both: provider baseURL http://127.0.0.1:8082/v1          │
│                       ▼                                                          │
│           SSH tunnel 127.0.0.1:8082 ──► thor128-2:8081 (llama-swap, Qwen4)       │
│                                                                                  │
│  Also on thor128 (NOT currently used by workers — see §16.3):                    │
│    llama-swap :8080 (qwen4-35b-a3b = default alias, --parallel 2, preloaded)     │
│    dedicated llama-server :8083 (Qwen4, --parallel 2)                            │
│    llama-server :5807 (Qwen4, --parallel 2; purpose unconfirmed)                 │
└──────────────────────────────────────────────────────────────────────────────────┘
```

Characteristics relevant to Phase 4:

- Monitoring/observation state lives only in the ephemeral bridge process.
- The only completion channel is client polling.
- Recovery is abort-and-fail, not collect-or-reattach.
- The two real workers share **one** inference path (thor128-2 via the bare
  tunnel, decision D6); the three `remote-model` registry entries
  (`thor128-2-qwen4`, `orin-1-qwen4`, `orin-2-qwen4`) are **mock** adapters —
  they are not inference resources and must not be counted as capacity
  (`config/workers.yaml:13-48`; orin entries are `available: false`).

---

## 5. Durable engineering task model

### 5.1 Concepts

The task model exists **above** jobs and outlives them. A job is one execution
attempt's vehicle; a task is a unit of engineering intent.

| Entity | Definition | Lifetime |
| --- | --- | --- |
| **Project** | A target repository + product context (e.g. ForgeCAD). | Persistent |
| **Milestone** | Principal-engineer-approved slice of a project plan. | Persistent |
| **Engineering task** | Bounded, reviewable unit of work with acceptance criteria; decomposed from a milestone by the manager (or supplied by the principal engineer). | Persistent |
| **Task dependency** | Directed edge: task B cannot start until task A reaches a terminal-success state. | Persistent |
| **Execution attempt** | One submission of a task to a worker; records attempt number, strategy notes, and the job it created. | Per job |
| **Worker job** | The existing bridge `Job` row — **unchanged**. | Existing |
| **Worker result** | The existing `jobs.result` JSON + worktree mapping — **unchanged**. | Existing |
| **Review** | Manager/principal assessment of a completed attempt (approve / request changes / reject), with findings. | Persistent |
| **Integration decision** | Record of the explicit git integration outcome (merged commit, conflict notes, rejection reason). | Persistent |
| **Escalation** | Deduplicated, severity-classified request for principal-engineer attention. | Persistent until resolved |
| **Completion event** | Append-only row in the event log (§8) marking any meaningful state change. | Append-only |

Key rule: **a worker job failure never destroys or invalidates the task.**
The attempt fails; the task returns to a retryable state (or exhausts its
attempt budget and becomes `FAILED_ATTEMPTS`/`ESCALATED`). The existing
`jobs` table is not duplicated — attempts reference job ids.

### 5.2 Task lifecycle states

```
                         ┌────────────► CANCELLED
                         ▼
PENDING_DEPS ──► READY ──► QUEUED ──► RUNNING ──► AWAITING_REVIEW
   (deps)        (deps      (attempt   (attempt     │
                  met)       queued)    running)    ├─► CHANGES_REQUESTED ──► READY (new attempt)
                                                    ├─► AWAITING_INTEGRATION ──► COMPLETED
                                                    └─► (review rejects → CANCELLED or READY)

  RUNNING ──► attempt failed ──► READY (attempts < max)  |  FAILED_ATTEMPTS (budget exhausted)
  any non-terminal ──► BLOCKED (explicit operator/manager block, with reason)
  any non-terminal ──► ESCALATED (principal engineer engaged; resolution returns it to READY/CANCELLED)
```

State table:

| State | Meaning | Entered by | Exits to |
| --- | --- | --- | --- |
| `PENDING_DEPS` | Waiting on task dependencies | creation with deps | `READY` when all deps terminal-success |
| `READY` | Eligible for decomposition/submission | deps met; changes requested; escalation resolved | `QUEUED`, `BLOCKED`, `CANCELLED` |
| `QUEUED` | An attempt's job is created and queued in the scheduler | attempt submitted | `RUNNING`, `FAILED_ATTEMPTS`* |
| `RUNNING` | Attempt's job is ASSIGNED/RUNNING | job dispatched | `AWAITING_REVIEW`, `READY`, `FAILED_ATTEMPTS`, `ESCALATED`, `CANCELLED` |
| `AWAITING_REVIEW` | Job terminal; result delivered for review | job COMPLETED | `CHANGES_REQUESTED`, `AWAITING_INTEGRATION`, `CANCELLED`, `ESCALATED` |
| `CHANGES_REQUESTED` | Reviewer requires rework with corrected spec | review decision | `READY` |
| `AWAITING_INTEGRATION` | Review approved; explicit git integration pending | review approval | `COMPLETED`, `ESCALATED` (conflict) |
| `COMPLETED` | Integrated and verified (terminal) | integration decision recorded | — |
| `FAILED_ATTEMPTS` | Attempt budget exhausted (terminal unless escalated) | max attempts reached | `ESCALATED` |
| `BLOCKED` | Deliberately parked with reason | manager/operator | `READY`, `CANCELLED` |
| `ESCALATED` | Principal engineer engaged | escalation created | `READY`, `CANCELLED`, `BLOCKED` |
| `CANCELLED` | Terminal | manager/operator/principal | — |

\* `QUEUED → FAILED_ATTEMPTS` occurs only if the job fails before execution
(e.g. dispatch failure) and the budget is exhausted.

Transitions are validated in a `TaskManager` mirroring `JobManager`'s
discipline (single mutator, `ALLOWED_TRANSITIONS` table, store-enforced), per
the repo convention that state machines live in `models.py` and transitions
happen only in the manager.

### 5.3 Dependency semantics

- A dependency edge is `(task_id, depends_on_task_id)`; a task is `READY`
  when every `depends_on` task is `COMPLETED` (success-only by default; an
  optional `on: completed|terminal` modifier per edge supports
  "start after A finishes either way" patterns).
- Cancellation of a dependency propagates: dependents move to `BLOCKED` with
  reason "dependency cancelled" (never silently deleted).
- Cycles are rejected at insertion (topological check), like any DAG queue.

### 5.4 Attempt accounting

- `max_attempts` per task (default 3, configurable per task/project).
- Each attempt records: attempt number, created job id, started/ended,
  outcome classification (§11.4), and a short strategy note (e.g. "corrected
  scope after scope violation").
- Re-dispatch after infrastructure interruption (reattach path, §11) is **not**
  a new attempt — it is the same attempt recovering. This distinction is
  exactly what the current implementation collapses.

---

## 6. Existing → proposed architecture

### 6.1 Proposed architecture diagram

```
┌──────────────────────────────── thor128 ─────────────────────────────────────────────┐
│                                                                                        │
│  Principal engineer (GPT via OpenCode)  ◄── compact packets (manual v1; API later)     │
│        ▲  plans / reviews / escalations          │                                     │
│        │ (escalation packets out; decisions in)  ▼                                     │
│  ┌─────────────────────────────────────────────────────────────────────────────┐      │
│  │  agent-bridge-runtime  (systemd user unit — LONG-LIVED DAEMON)              │      │
│  │    TaskManager + dependency resolver        (new, additive)                 │      │
│  │    JobManager + Scheduler                   (existing, unchanged core)      │      │
│  │    Adapter registry + watchers              (existing session engine)       │      │
│  │    Deterministic monitor: deadlines, idle detection, retries, classification│      │
│  │    Event log emitter (append-only, cursors, acks)                           │      │
│  │    Manager dispatcher: debounced event batches ──► manager adapter          │      │
│  │    Escalation pipeline: dedupe, severity, packet rendering                  │      │
│  │    Metrics counters                                                    │      │
│  │    SQLite (WAL) + lease (existing) ── reattach-style restart recovery       │      │
│  └───────┬──────────────────────────────────────────────────────┬─────────────┘      │
│          │ localhost control API (127.0.0.1, token)             │ prompt_async        │
│          ▼                                                      ▼                     │
│  ┌─────────────────────────────┐              ┌──────────────────────────────────┐   │
│  │ MCP stdio server (thin)     │              │ Manager OpenCode server (:4100,  │   │
│  │ 5 existing tools + additive │              │ new systemd unit; Qwen4 via      │   │
│  │ tools; in-process fallback  │              │ thor128 :8080 llama-swap)        │   │
│  │ when no daemon is running   │              │ invoked per event batch; never   │   │
│  └─────────────────────────────┘              │ continuously active; no sleeps   │   │
│                                               └──────────────────────────────────┘   │
│          │ HTTP (existing protocol)                    │                             │
│          ▼                                                     │ inference           │
│  worker A :4098, worker B :4099 (systemd units, worktrees)     ▼                     │
│          │                                      llama-swap :8080 (Qwen4, --par 2)    │
│          ▼                                      (+ optional repoint to :8083 —       │
│   SSH tunnel :8082 ──► thor128-2:8081            open question Q1, §17)             │
└────────────────────────────────────────────────────────────────────────────────────────┘
```

### 6.2 The three waiting modes (explicit distinction)

The design keeps three fundamentally different kinds of "waiting" separate:

1. **A model waiting inside an active session** — *eliminated*. No model
   sleeps or polls in this architecture.
2. **A deterministic process waiting for events** — the daemon. It polls the
   OpenCode message log exactly as today (`session_driver.py:416-448`) and
   watches its own event log; this costs zero inference.
3. **A model session invoked only when a decision is required** — the
   preferred mode. The daemon invokes the manager (or renders a principal
   packet) at the moment meaningful events occur, with a compact context
   packet, then goes dormant until the next batch.

MCP cannot spontaneously resume an inactive OpenCode model session (the MCP
client processes tool responses, not server-initiated wakeups; OpenCode 1.18.27's
event streams are empirically dead — [opencode-adapter.md](opencode-adapter.md)
§1). Therefore push-notification to a *model* is impossible with current
components, and the daemon-initiated invocation in mode 3 is the only
push channel that exists. This is a hard constraint the design accepts, not
a limitation to engineer around.

---

## 7. Component responsibilities

### 7.1 Layer 1 — Principal engineer (GPT via OpenCode)

- Invoked **only** for: milestone planning, architecture decisions, critical
  reviews, escalations (§10).
- Receives compact packets: milestone summary, task list with statuses,
  acceptance criteria, review findings, escalation fingerprints — never worker
  transcripts, never raw logs (raw logs remain in `job_logs`, fetched only on
  explicit demand).
- Returns structured decisions (§10.3) that the runtime persists and acts on.
- v1 invocation is manual (operator pastes the rendered packet into the GPT
  session and records the decision via a CLI command); a future API-based
  invocation is evaluated separately (§10.5) and is not a dependency of any
  phase.

### 7.2 Layer 2 — Local engineering manager (Qwen4, replaceable)

- Consumes approved milestone plans; decomposes into tasks with acceptance
  criteria, dependencies, and attempt budgets; submits tasks (runtime turns
  READY tasks into jobs).
- Reviews worker results (via compact result packets), decides
  approve/request-changes/reject, coordinates integration decisions, runs
  regression verification directives.
- Escalates only through the deduplicated pipeline (§10.4) — routine
  implementation problems (test failures, scope slips, stalled attempts) are
  resolved by the manager within its attempt budgets.
- **Replaceability:** the manager is reached only through the `ManagerAdapter`
  interface (§9.1). Swapping Qwen4 for another local model, or the manager for
  a human operator console, changes only the adapter implementation and
  registry entry.
- **Never continuously active:** invoked per debounced event batch
  (§9.3); between batches it does not exist as a running session.

### 7.3 Layer 3 — Deterministic orchestration runtime (this repo)

All of the following are deterministic; none requires LLM inference:

- Durable task queue + dependency tracking (§5).
- Worker registration/discovery (existing YAML registry, `config.py:71-115`).
- Capacity management (existing per-worker + inference-group caps,
  `scheduler.py:178-209`).
- Scheduling, job lifecycle, completion/failure detection (existing).
- Worker health monitoring (existing health loop, extended with deadlines).
- **Execution deadlines and idle detection** (new; §11.3): every RUNNING job
  carries a deadline derived from task policy; a job exceeding its deadline
  without message-log progress is classified and acted on deterministically.
- **Retry policies** (new): attempt re-submission with bounded count and
  backoff; infrastructure interruptions reattach, never consume budget (§5.4).
- **Restart reconciliation** (§11): collect-or-reattach.
- **Event persistence + notification** (§8): append-only event log, cursors,
  acks, replay.
- **Escalation tracking** (§10.4): fingerprints, dedupe, severity, state.
- **Operational metrics** (§13): counters derived from events and job rows.
- **Manager dispatch** (§9.3): debounce, batch, invoke, persist decisions,
  prevent duplicates.

Boundary rule (from the task brief, encoded as policy): the runtime may
detect that a job is stalled, timed out, or infrastructure-interrupted; it
must never decide whether an implementation is *technically correct*. Those
are semantic decisions reserved to the manager/principal layers.

### 7.4 Layer 4 — Implementation workers

Unchanged: dedicated `opencode serve` units (:4098/:4099), per-job git
worktrees on `agent-bridge/<job_id>` branches, Qwen4 inference. Workers keep
no knowledge of the task layer; they receive the same self-contained task
text as today. Scaling out remains additive (new unit + registry entry).

---

## 8. Event delivery design

### 8.1 Mechanism evaluation (against actual capabilities)

| Mechanism | Verdict | Rationale |
| --- | --- | --- |
| **Durable completion events** (append-only `events` table) | **Adopt — foundation** | Survives restarts; queryable; cheap; works with SQLite/WAL already in place. |
| **Persistent event cursors + acknowledgments** | **Adopt** | Consumer (manager, MCP client, metrics) advances a cursor after processing; replay-after-restart falls out naturally. |
| **Daemon-initiated manager invocation** (HTTP `prompt_async` to a manager OpenCode server on new events) | **Adopt — the wake-up mechanism** | The only push channel compatible with current components (§6.2 mode 3). |
| **Blocking wait / long-poll MCP tool** (`worker_await`) | **Adopt narrowly** | Bounded by the client's 30 s tool timeout (`opencode.jsonc`); useful in direct mode to collapse N status polls into fewer calls, but cannot replace event-driven operation. Default wait ≤ 25 s, returns `{state, pending}`. |
| **Batched status/events MCP tools** (`worker_status_many`, `worker_events`) | **Adopt** | Cuts per-poll frontier cost in direct mode: one call returns many jobs' deltas since a cursor. |
| **Event subscriptions (SSE)** from OpenCode | **Reject** | Empirically dead on 1.18.27 (heartbeats only) — [opencode-adapter.md](opencode-adapter.md) §1. |
| **MCP server→client notifications to wake a model** | **Reject** | The OpenCode MCP client does not resume idle model turns on server notifications; nothing in the installed stack acts on them. Unverified beyond absence of evidence — treated as unavailable. |
| **Model-issued sleep commands** | **Eliminate** | The anti-pattern this phase exists to remove. |

### 8.2 Event log

New table `events` (append-only; `id` is the cursor):

```
events(id INTEGER PK AUTOINCREMENT,
       ts TEXT NOT NULL,            -- ISO 8601 UTC
       kind TEXT NOT NULL,          -- see taxonomy below
       entity_type TEXT NOT NULL,   -- job | task | worker | escalation | milestone
       entity_id TEXT NOT NULL,
       project_id TEXT,             -- nullable; links to task layer
       payload TEXT NOT NULL,       -- compact JSON (no raw logs, no transcripts)
       severity TEXT NOT NULL DEFAULT 'info')
CREATE INDEX idx_events_entity ON events(entity_type, entity_id);
```

Event kinds (closed taxonomy, emitted only at state-change points):

- `job.assigned`, `job.running`, `job.completed`, `job.failed`,
  `job.cancel_requested`, `job.cancelled`, `job.reattached`,
  `job.recovered_from_restart`
- `task.ready`, `task.queued`, `task.review_requested`,
  `task.changes_requested`, `task.integration_pending`, `task.completed`,
  `task.failed_attempts`, `task.blocked`, `task.escalated`, `task.cancelled`
- `worker.available`, `worker.unavailable`, `worker.recovered`
- `deadline.exceeded`, `attempt.exhausted`
- `escalation.created`, `escalation.resolved`
- `manager.batch_delivered`, `manager.decision_recorded`
- `principal.packet_rendered`, `principal.decision_recorded`

Emission points are the existing transition methods in `JobManager`
(`jobs.py:81-172`) plus the new `TaskManager`; each transition appends its
event in the same SQLite transaction as the state change (atomicity: no
event without state change, no state change without event).

### 8.3 Consumption patterns

- **Manager (push):** the daemon's `ManagerDispatcher` watches for
  un-acked, decision-relevant events (`job.completed`, `job.failed`,
  `task.review_requested`, `deadline.exceeded`, `escalation.created`, …),
  debounces (§9.3), renders a compact batch, invokes the manager adapter,
  persists the decision, and acks the cursor.
- **MCP clients (pull):** additive tool `worker_events(since_cursor,
  kinds?, limit?)` returns compact deltas; `worker_status_many(job_ids)`
  returns batched status. Existing five tools unchanged.
- **Metrics (pull):** counters derived from the event log (§13).
- **Replay after restart:** consumers store their cursor (manager cursor in
  `manager_state`; MCP client cursor is client-side); on restart they resume
  from the last ack. Events are never deleted (retention policy: prune only
  terminal-project events older than a configurable horizon, operator-
  initiated).

### 8.4 Acknowledgments and idempotency

- Manager batches carry a `batch_id` (uuid) and the event-id range they
  cover; the manager's decisions are recorded with the `batch_id`.
- Redelivery of an un-acked batch is allowed (at-least-once); manager actions
  must be idempotent — enforced by the runtime rejecting a second decision
  for the same `batch_id` (unique constraint) and by task transitions being
  validated (§5.2).

---

## 9. Manager invocation design

### 9.1 `ManagerAdapter` interface (replaceable seam)

```python
class ManagerAdapter(ABC):
    worker_id: str
    async def is_available(self) -> bool: ...
    async def invoke(self, packet: ManagerPacket) -> ManagerDecision:
        """Deliver one event batch + compact state; return the decision.
        Implementations may create a fresh session per invocation."""
    async def shutdown(self) -> None: ...
```

`ManagerPacket` (compact, bounded): project id, milestone context (≤ 2 KB),
task table deltas since last ack, review items with result summaries
(`JobResult.summary` ≤ 600 chars as collected today,
`session_driver.py:80`), escalation items, and the batch's event range.
`ManagerDecision`: structured JSON (task submissions, review verdicts,
integration directives, escalation requests, questions for the principal
engineer). Both are pydantic models validated at the boundary; the manager's
free-text reasoning is *not* persisted beyond a short rationale field.

Initial implementation: `OpenCodeManagerAdapter` — drives a **dedicated
manager OpenCode server** (new systemd unit, proposed port 4100, isolated
XDG dirs and credentials, mirroring the worker-A pattern,
[opencode-adapter.md](opencode-adapter.md) §4) whose provider points at
`http://127.0.0.1:8080/v1` (thor128 llama-swap, Qwen4 default alias). The
manager never shares a server with workers or the primary session.

### 9.2 Session strategy: stateless-per-batch (recommended)

- Each invocation creates a **fresh** OpenCode session with the packet as the
  prompt; the daemon watches it to settle (reusing the existing completion
  detection, `session_driver.py:416-486`) and collects the decision.
- Rationale: eliminates context-exhaustion recovery entirely (a long-lived
  manager session would eventually need compaction/resume logic); every
  invocation is bounded and cheap; the persistent state lives in the SQLite
  task layer, not in a conversation.
- The manager's *identity* is its system prompt + registry config, not a
  session. Recovery after a crashed invocation: the batch remains un-acked
  and is redelivered (§8.4).
- A persistent-session variant is a valid alternative adapter implementation
  (same interface) if measurement later shows per-batch cold-start cost
  dominating; it is not the default.

### 9.3 Wake-up, debouncing, and overlap prevention

- **Trigger:** new decision-relevant events since the last ack.
- **Debounce:** the dispatcher waits a configurable quiet window (default
  10 s) after the first qualifying event before rendering a batch, so a
  burst of completions produces one invocation, not N.
- **Single in-flight invocation:** a manager lease (same lease-file pattern
  as the bridge lease, `service.py:110-306`, keyed `<db>.manager.lease`)
  guarantees one dispatcher per database; within the daemon, batches are
  serialized (one `invoke` at a time per project).
- **Duplicate prevention:** `batch_id` uniqueness + validated task
  transitions (§8.4) mean a redelivered batch cannot double-apply decisions.
- **Decision persistence:** the daemon writes the decision into the task
  layer (task submissions → new tasks/attempts; review verdicts → task
  transitions; integration directives → integration records) *before*
  acking the cursor. A crash between decision and ack causes redelivery,
  which is idempotent.

### 9.4 What the manager must not do

- Must not poll worker status (the runtime delivers results).
- Must not sleep or wait (invocation is synchronous from the runtime's
  perspective).
- Must not merge, push, or delete git state (integration is recorded as a
  decision; execution of git commands follows §14).
- Must not escalate routine failures (§10.4 gates escalations).

### 9.5 Preservation of direct mode

Nothing in this section is required for direct orchestration: the GPT lead
can keep using the five existing tools (plus the new batched tools). The
manager layer is engaged only when a project is registered in hierarchical
mode (§13.2 modes).

---

## 10. Principal engineer interface

### 10.1 Model-agnostic, manually invoked in v1

The interface is a **packet protocol**, not a transport. The runtime renders
packets (markdown + embedded JSON decision template) into an
`escalations/` directory and logs a `principal.packet_rendered` event; the
operator delivers the packet to the GPT session (OpenCode) manually. Decisions
come back via a CLI command (`agent-bridge principal resolve <packet-id>
--decision <json|file>`), which validates and persists them. No automated
access to a ChatGPT subscription is assumed or required.

### 10.2 Request types (inputs)

| Type | Contents (compact) |
| --- | --- |
| `milestone_plan_request` | Project context, candidate task list with estimates/dependencies, open questions, acceptance criteria draft |
| `architecture_decision_request` | Decision question, constrained options with tradeoffs, affected tasks/repos, current architectural constraints |
| `critical_review_request` | Milestone diff summary, review findings, test evidence, risk list |
| `escalation_request` | Escalation fingerprint, severity, attempt history (summaries only), deterministic failure signals, manager's analysis, specific ask |

Size discipline: every packet renders under a bounded budget (default 8 KB);
the renderer truncates summaries and links (by job id) to the durable store
rather than inlining transcripts or logs.

### 10.3 Response types (outputs)

| Type | Schema (validated) |
| --- | --- |
| `approved_plan` | milestone id, task list (title, scope, acceptance criteria, deps, attempt budget), sequencing notes |
| `architecture_decision` | decision id, chosen option, rationale (bounded), constraints to encode |
| `review_findings` | per-item verdict (approve/request-changes/reject), findings, required corrective actions |
| `escalation_resolution` | escalation id, resolution (proceed/redirect/cancel), directives, severity downgrade if applicable |

All responses are persisted (`principal_decisions` table) and emit
`principal.decision_recorded` events; the runtime acts on them
deterministically (e.g. an `approved_plan` materializes tasks).

### 10.4 Escalation deduplication and severity

- **Fingerprint:** `sha1(project_id + task_id + failure_class +
  normalized_error_message)`; a second occurrence within the open-escalation
  window increments a counter instead of creating a new packet.
- **Severity classification** (deterministic signals only):
  - `critical`: attempt budget exhausted; scope violation detected (changed
    files ⊄ authorized scope, checkable from `files_changed` vs task spec);
    integration conflict the manager cannot resolve; identical failure ≥ 3
    attempts.
  - `warning`: deadline exceeded once; worker unavailable beyond a threshold;
    manager explicitly requests attention.
  - `info`: recorded for the metrics pipeline only; **no packet rendered**.
- Routine implementation problems (a failing test, a stalled attempt, a
  retryable dispatch error) never escalate: they are consumed by the manager
  within attempt budgets. Escalation is the exception path, by construction.

### 10.5 Future API-based invocation (evaluated separately, not scheduled)

An OpenAI-compatible API route to a frontier model could replace manual
delivery. It is deliberately **out of Phase 4 scope**: it changes the cost
model (per-token billing vs subscription), requires credential management
outside this repo's conventions, and is not a dependency of any phase here.
The packet protocol is transport-agnostic precisely so this can be added
later without redesign.

---

## 11. Restart recovery design

### 11.1 Answers to the audit questions (§2.5)

| Question | Current answer (evidence) |
| --- | --- |
| Is MCP process lifetime coupled to job lifetime? | **Yes.** stdio child of the OpenCode session (`server.py:38-46`; `__main__.py:51`); watchers are in-process asyncio tasks. |
| Do active jobs survive MCP server termination? | **No** — they survive as DB rows in RUNNING, but observation dies and recovery destroys them (§2.5). |
| Do worker processes survive bridge restarts? | **Yes** — worker OpenCode servers are independent systemd units; their sessions keep running. |
| Can existing reconciliation reattach? | **No** — `reconcile()` aborts (`session_driver.py:235-293`); `recover_interrupted` fails (`jobs.py:176-212`). |
| Can multiple bridge instances share the DB safely? | **Partially** — WAL + busy timeout + lease guard recovery ownership (`storage.py:86-90`; `service.py:200-306`); residual gaps documented in `architecture.md` §8.10 (non-atomic heartbeat CAS; non-owner dispatch discipline is operational). |
| Is duplicate scheduling possible? | Mitigated by the lease (single dispatcher) and per-worker/group caps; a read-only peer can still dispatch what it accepts via `worker_start` (documented gap). |
| Are worker output/worktree state recoverable? | **Worktrees yes** (preserved, `worktrees.py`); **results no** (discarded on recovery). |
| Is infrastructure interruption distinguished from worker failure? | **No** — both are untyped `FAILED` strings. |

### 11.2 Target recovery: collect-or-reattach

On runtime startup (daemon or fallback in-process), for every non-terminal
job, per adapter:

```
for job in non-terminal jobs:
    session = adapter.locate_session(job)          # title convention, existing
    if session is None:
        mark recovery_pending(job, reason="session not found")   # bounded retries (§11.3)
    elif session.settled_with_result:
        collect_result(job, session)               # NEW: same collector as the watcher
        emit job.completed / job.failed + job.recovered_from_restart
    elif session.still_running:
        reattach_watcher(job, session)             # NEW: resume _watch() on the live session
        emit job.reattached
    else:  # settled with error / aborted
        fail_with_classification(job, ...)         # explicit, typed
```

Key changes vs. today:

1. **Collection before destruction.** A session that settled during the
   outage is collected through the existing `_collect` path
   (`session_driver.py:496-536`) — result, telemetry, and files_changed are
   recovered, not discarded.
2. **Reattach instead of abort.** A still-running session gets a new watcher
   (the engine already supports watching an arbitrary session id); the job
   stays `RUNNING`. Abortion becomes a last resort only when the job is
   cancelled or the deadline expires.
3. **Bounded uncertainty.** "Session not found" (the reconciler's known
   blind spot — the session list can lag minutes,
   [opencode-adapter.md](opencode-adapter.md) §6) no longer fails the job
   immediately: the job enters `recovery_pending` with a retry counter
   (default 3 attempts over a 15-minute window); only after exhaustion is it
   failed with an explicit infrastructure-classified error.
4. **State machine unchanged.** No new job states; `RUNNING` simply means
   "being observed" again after reattach. Recovery metadata lives in job
   `metadata` (additive JSON) — no schema change to `jobs` beyond the new
   optional `error_class` column (§12).

### 11.3 Deterministic monitoring additions

- **Execution deadlines:** every job dispatched under the task layer carries
  `deadline_at` (task policy; default = task's `wait_timeout`). Exceeding it
  without message-log progress emits `deadline.exceeded`; the runtime then
  either aborts + requeues (attempt consumed) or escalates, per policy.
  Jobs without a task-layer parent keep today's behavior (wait_timeout only).
- **Idle detection:** the watcher already snapshots the message log
  (`session_driver.py:426-448`); the monitor adds a coarser "no log change
  for N minutes" signal independent of the stall timeout, surfaced as an
  event (not a failure) so the manager sees progress anomalies.
- **Failure classification (§11.4)** feeds retry policy: infrastructure
  classes retry without consuming attempt budget (with backoff); worker/
  semantic classes consume budget.
- **Duplicate execution prevention:** unchanged — lease-guarded single
  dispatcher, per-job session map, worktree idempotency
  (`worktrees.py:60-77`).

### 11.4 Failure classification taxonomy

New additive column `jobs.error_class TEXT` (nullable; set on FAILED and on
recovery-pending transitions):

| Class | Meaning | Examples | Retry policy |
| --- | --- | --- | --- |
| `infrastructure` | Bridge/server/tunnel died; worker outcome unknown | bridge restart, worker unreachable, session not found after retries | Reattach/retry; **no** attempt-budget consumption |
| `worker` | The worker itself failed | assistant `info.error`, stall timeout, no assistant reply | Consumes attempt budget; manager decides rework |
| `semantic` | Work completed but is wrong/out-of-scope | scope violation, review rejection, failing verification | Consumes budget; changes-requested path |
| `cancelled` | Cooperative cancellation | `worker_cancel` confirmed | n/a |
| `unknown` | Unclassifiable | — | Treated as `worker`, flagged for manager |

Classification is deterministic (string/shape matching on existing error
sources) — the runtime never claims to understand *whether* an implementation
is correct; `semantic` verdicts come exclusively from review layers.

### 11.5 What survives what (target)

| Interruption | Jobs | Worker sessions | Results | Manager state |
| --- | --- | --- | --- | --- |
| Principal engineer session ends | unaffected (daemon) | unaffected | unaffected | unaffected |
| Manager session ends mid-invocation | unaffected | unaffected | unaffected | batch un-acked → redelivered |
| MCP client disconnect | unaffected | unaffected | unaffected | unaffected |
| MCP server restart | unaffected (thin client reconnects) | unaffected | unaffected | unaffected |
| Runtime daemon restart | **reattached/collected** (§11.2) | unaffected | recovered | cursors persist; un-acked batches redelivered |
| Worker server restart | job fails `infrastructure`; task requeues per policy | lost (session gone) | worktree preserved | manager notified via event |
| Host reboot | all recover from SQLite + worktrees on next startup | lost | worktrees preserved | resumes from cursors |

---

## 12. Persistence and schema changes

All changes are **additive**; existing tables and rows are untouched. A
`PRAGMA user_version` migration runner (currently 0 in the live DB) is
introduced in Phase 4B; each phase bumps the version by one.

### 12.1 New tables (Phase 4B/4C)

```sql
-- Task layer (4B)
CREATE TABLE projects (
    project_id TEXT PRIMARY KEY, name TEXT NOT NULL,
    repo_path TEXT NOT NULL, metadata TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL);

CREATE TABLE milestones (
    milestone_id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects,
    title TEXT NOT NULL, plan_ref TEXT,          -- principal packet/decision id
    status TEXT NOT NULL,                        -- draft|approved|active|done
    created_at TEXT NOT NULL);

CREATE TABLE tasks (
    task_id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects,
    milestone_id TEXT REFERENCES milestones,
    title TEXT NOT NULL, spec TEXT NOT NULL,     -- the worker-facing task text
    acceptance_criteria TEXT NOT NULL DEFAULT '[]',
    state TEXT NOT NULL,                         -- §5.2 taxonomy
    max_attempts INTEGER NOT NULL DEFAULT 3, attempts_used INTEGER NOT NULL DEFAULT 0,
    deadline_policy TEXT,                        -- JSON: wait/deadline params
    authorized_files TEXT,                       -- JSON list; scope-violation check
    metadata TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);

CREATE TABLE task_deps (
    task_id TEXT NOT NULL REFERENCES tasks,
    depends_on TEXT NOT NULL REFERENCES tasks,
    on_event TEXT NOT NULL DEFAULT 'completed',  -- completed|terminal
    PRIMARY KEY (task_id, depends_on));

CREATE TABLE task_attempts (
    attempt_id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks,
    attempt_no INTEGER NOT NULL, job_id TEXT REFERENCES jobs,
    state TEXT NOT NULL,                         -- submitted|running|succeeded|failed|interrupted
    error_class TEXT, notes TEXT,
    created_at TEXT NOT NULL, ended_at TEXT);

CREATE TABLE reviews (
    review_id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks,
    attempt_id TEXT REFERENCES task_attempts, reviewer TEXT NOT NULL,  -- manager|principal|operator
    verdict TEXT NOT NULL,                       -- approve|changes|reject
    findings TEXT, created_at TEXT NOT NULL);

CREATE TABLE integrations (
    integration_id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks,
    status TEXT NOT NULL,                        -- pending|merged|conflict|rejected|skipped
    branch TEXT, base TEXT, merged_commit TEXT,
    conflict_notes TEXT, rejection_reason TEXT,
    decided_by TEXT NOT NULL, created_at TEXT NOT NULL);

CREATE TABLE escalations (
    escalation_id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects,
    task_id TEXT REFERENCES tasks, fingerprint TEXT NOT NULL,
    severity TEXT NOT NULL,                      -- info|warning|critical
    status TEXT NOT NULL,                        -- open|packet_rendered|resolved
    occurrences INTEGER NOT NULL DEFAULT 1,
    packet_path TEXT, resolution_ref TEXT,
    created_at TEXT NOT NULL, resolved_at TEXT);
CREATE UNIQUE INDEX idx_escalations_open_fp
    ON escalations(fingerprint) WHERE status != 'resolved';

-- Event log (4B)
CREATE TABLE events ( ... );                     -- §8.2
CREATE TABLE manager_state (                     -- cursors + leases metadata
    consumer TEXT PRIMARY KEY,                   -- 'manager', per-consumer rows
    cursor INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL);

CREATE TABLE principal_packets (
    packet_id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects,
    kind TEXT NOT NULL,                          -- §10.2 types
    status TEXT NOT NULL,                        -- rendered|answered|acted
    path TEXT NOT NULL, request_json TEXT NOT NULL,
    response_json TEXT, created_at TEXT NOT NULL, answered_at TEXT);

CREATE TABLE metrics_counters (                  -- §13
    name TEXT PRIMARY KEY, value INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL);
```

### 12.2 Additive columns to `jobs` (4B)

```sql
ALTER TABLE jobs ADD COLUMN error_class TEXT;        -- §11.4 (nullable)
ALTER TABLE jobs ADD COLUMN task_id TEXT;            -- nullable FK-by-convention
CREATE INDEX idx_jobs_task_id ON jobs(task_id);
```

No existing column changes; old rows keep `error_class = NULL` and
`task_id = NULL` (direct-mode jobs). The `worktrees` table is untouched.

### 12.3 Migration and compatibility

- Migration runner: `storage.py` gains `_migrate(conn)` keyed on
  `user_version`; each phase's migration is idempotent and forward-only.
- A database created by the current code (version 0) upgrades in place; a
  database written by new code is **not** readable by old code once version
  > 0 only in the sense that old code ignores new tables/columns (SQLite
  tolerates extra columns/tables) — old code continues to work on new DBs
  for all existing operations. Rollback = run old code; no data loss.
- No destructive migration exists in any phase.

---

## 13. MCP compatibility strategy

### 13.1 Existing tools: unchanged

The five tools keep identical signatures, semantics, and response schemas
(`server.py:59-110`). Direct-mode orchestration (the trial's mode) continues
to work without any new component running.

### 13.2 Additive tools (new, optional)

| Tool | Phase | Purpose |
| --- | --- | --- |
| `worker_status_many(job_ids)` | 4B | Batched status — one call replaces N polls (direct-mode cost cut) |
| `worker_events(since_cursor, kinds?, limit?)` | 4B | Compact event deltas since a cursor |
| `worker_await(job_id, timeout_s≤25)` | 4B | Bounded wait honoring the 30 s client timeout; returns `{state, pending}` |
| `task_list(project_id, state?)` / `task_get(task_id)` | 4B | Task-layer visibility |
| `task_submit(task_id)` / `task_cancel(task_id)` | 4B | Manager/operator control of the task layer |
| `bridge_metrics()` | 4C | Counters (§13.4) |
| `principal_pending()` | 4E | Open escalation/packet list |

All new tools are additive; clients that ignore them are unaffected.

### 13.3 Orchestration modes

| Mode | Who drives | Runtime requirement |
| --- | --- | --- |
| **Direct** | Primary model via the 5 (+batched) tools | None beyond today (in-process fallback keeps working) |
| **Hierarchical** | Principal engineer (packets) + manager (event batches) + runtime | Daemon recommended (4C); manager server (4D) |
| **Graph-autonomous** | Runtime executes an approved task DAG; review gates still need manager/principal decisions | Daemon (4C); approved plan (4E) |

Mode is a property of the project row (`projects.metadata.orchestration_mode`),
not of the process — all three coexist in one runtime.

### 13.4 Metrics (efficiency observability)

Counters derived deterministically from events + job rows (no LLM):

- `principal.invocations`, `manager.invocations`, `manager.batches_redelivered`
- `worker.attempts`, `worker.attempts_infra_recovered` (reattach savings)
- `tasks.completed`, `tasks.failed_attempts`, `tasks.escalated`
- `recovery.reattached`, `recovery.collected`, `recovery.failed`
- Timing histograms (from timestamps already stored): queue wait
  (`created_at→started_at`), execution, review (job completed → review
  recorded), integration (review → integration recorded)
- `events.processed_without_llm` (every event handled by runtime/daemon logic)
- `worker.tokens_in/out/reasoning` summed from existing `JobResult`
  telemetry (`models.py:102-110`) — worker-side cost visibility
- `useful_concurrency`: max observed simultaneous RUNNING jobs vs. inference
  group cap (Phase 3B showed the gap: 0.71x throughput at 2 workers)

**Honesty constraints (from the brief, encoded as policy):** cached tokens
are never reported as free; OpenCode's displayed context utilization is never
reported as subscription consumption; frontier-usage measurement in Phase 4F
must use an externally verifiable source (subscription dashboard or API
billing), not bridge-internal estimates. The headline metric is
**verified engineering output (tasks completed with passing independent
verification) per frontier-model invocation**.

---

## 14. Git isolation and integration strategy

### 14.1 Unchanged invariants

Everything in `worktrees.py:8-17` is preserved verbatim: clean-repo
precondition, never overwrite branches, never implicit removal, never delete
branches, never merge, worktree root outside the repo. The runtime gains **no**
git write capabilities beyond worktree creation/removal that already exist.

### 14.2 New: persistent integration tracking

The `integrations` table (§12.1) records, per task: worker base commit and
branch (already in `worktrees`), resulting commit, review status, integration
status, rejection reason, and conflict notes. This makes the review→integrate
loop auditable and lets the manager resume an interrupted integration
decision after a restart — the *decision* is persistent; the *git execution*
remains an explicit action.

### 14.3 Integration execution rules

- The runtime **never** merges based on job completion alone (hard rule from
  the brief). `AWAITING_INTEGRATION` means a human/manager decision is
  recorded and pending execution.
- Integration execution is performed by an agent/human with git-native
  commands per [orchestration.md](orchestration.md) §6 (commit reviewed
  files on the worker branch, merge or cherry-pick from a clean primary
  checkout, re-run the full suite). The runtime may *verify* preconditions
  (primary checkout clean; branch exists; base matches) and record outcomes,
  but performs no merges, pushes, resets, or deletions itself.
- Automatic destructive git operations remain forbidden in all modes,
  including graph-autonomous mode.
- User changes are preserved: the dirty-repo refusal
  (`worktrees.py:193-203`) is unchanged and now also guards the
  integration-precondition check.

---

## 15. Security and failure considerations

### 15.1 Security

- **Control API (new, 4C):** localhost-only (127.0.0.1), bearer token from
  `~/.config/agent-bridge/runtime.env` (chmod 600, same convention as
  `bridge.env`); no authentication surface beyond localhost is introduced.
- **Credentials:** unchanged discipline — env vars only, never in the
  registry, DB, or logs (`service.py:494-524`;
  [opencode-adapter.md](opencode-adapter.md) §3). The manager server's
  credentials follow the worker pattern (`worker-serve.env`).
- **Prompt-injection surface:** manager/principal packets contain worker
  *summaries* (already truncated to 600 chars, `session_driver.py:80`) and
  file lists — never raw transcripts — limiting untrusted-content injection
  into decision-making models. Manager decisions are schema-validated;
  free-text fields are size-bounded and never executed.
- **Escalation packets** may contain repository content summaries; they are
  written under the user's home with default permissions and referenced by
  path, never committed to any repo.
- No new network exposure: workers already bind 127.0.0.1; the only new
  listener is the localhost control API.

### 15.2 Failure considerations

- **Daemon crash:** systemd `Restart=always` (worker-unit pattern); on
  restart, §11.2 recovery runs; un-acked manager batches redeliver.
- **Tunnel death (D6):** unchanged operational assumption — workers stay
  "healthy" while inference fails; jobs then fail `infrastructure`-classified
  at the assistant-error level and requeue per policy. The monitor's
  deadline/idle events make this visible without LLM involvement. (Open
  question Q1 offers a structural fix.)
- **Split-brain:** the existing lease guards recovery/dispatch; the manager
  lease (§9.3) guards manager invocation; the documented residual gaps
  (`architecture.md` §8.10) are unchanged in scope but narrowed in practice:
  with the daemon as the single dispatcher, MCP clients no longer dispatch
  in-process unless the daemon is absent (fallback mode), and fallback mode
  logs a warning when it detects a live lease holder.
- **Event-log growth:** append-only; retention pruning is operator-initiated
  and never automatic in Phases 4B–4E.
- **Semantic overreach guard:** the runtime's failure classifications are
  bounded to §11.4; no runtime component renders correctness verdicts.

---

## 16. Deployment architecture

### 16.1 Verified current state (read-only inspection, 2026-12-13)

| Component | Observed state | Note |
| --- | --- | --- |
| Primary OpenCode | `opencode-serve.service` active, :4097 (0.0.0.0) | GPT lead; registers the bridge MCP server (30 s tool timeout) |
| Worker A | `agent-bridge-opencode-worker.service` active, :4098 | provider `thor2` → `http://127.0.0.1:8082/v1` |
| Worker B | `agent-bridge-opencode-worker2.service` active, :4099 | identical provider config; cap 1 |
| Inference tunnel | bare `ssh -NT -L 127.0.0.1:8082:127.0.0.1:8081 nmc220@thor128-2` (pid 24762, since 12:55) | decision D6: unsupervised |
| thor128 llama-swap | :8080 (0.0.0.0), v255; `qwen4-35b-a3b` = **default alias**, `--parallel 2`, ctx 524288, preloaded at startup | `/etc/llama-swap/config.yaml` |
| thor128 dedicated llama-server | :8083, Qwen4-35B-A3B UD-Q4_K_M, `--parallel 2` | **not referenced by any worker config** |
| thor128 second llama-server | :5807, same model/flags | purpose unconfirmed (Q2) |
| thor128-2 | inference-only via tunnel; its llama-swap parallelism not captured (Q3) | Phase 3B harness note recorded `--parallel 1` |
| Bridge runtime | stdio child of the OpenCode session; live lease `data/agent_bridge.db.lease` (pid 33535) | the coupling §11.1 documents |
| Registry | 2 real opencode workers (group `qwen4-thor128-2`, cap 2) + 3 mock entries (orin-1/2 unavailable) | mocks are not inference resources |

**Deployment-assumption corrections vs. the Phase 4 brief:**

1. "thor128 hosts a primary Qwen4 inference instance through port 8080" —
   **confirmed** (llama-swap :8080, qwen4 default alias, `--parallel 2`).
2. "thor128 hosts a dedicated Qwen4 worker inference instance through port
   8083" — **confirmed to exist** (`--parallel 2`), **but no registered
   worker currently uses it**: both worker servers point at the :8082 tunnel
   to thor128-2. The brief's implication that workers run on :8083 does not
   match the live configuration.
3. "Do not assume three ready worker registrations represent three
   independent inference resources" — **confirmed**: the three
   `remote-model` entries are mock adapters (two unavailable); the two real
   workers share one inference path and one group cap.
4. Manager inference target: the brief assigns the manager to thor128 :8080 —
   consistent with the verified llama-swap default; the design uses it (§9.1).

### 16.2 Target deployment (Phases 4C–4E)

New systemd **user** units on thor128 (all following the existing worker-unit
pattern: isolated XDG dirs, env file, `Restart=always`):

| Unit | Port | Purpose |
| --- | --- | --- |
| `agent-bridge-runtime.service` | control API 127.0.0.1:4310 (token) | long-lived orchestration runtime (daemon) |
| `agent-bridge-manager.service` | OpenCode server 127.0.0.1:4100 | local engineering manager (Qwen4 via :8080) |

Existing units unchanged. The MCP stdio server entry in
`~/.config/opencode/opencode.jsonc` keeps pointing at `run-bridge.sh`; the
script's server detects a live runtime (control-API health probe) and proxies,
else runs in-process (today's behavior). No OpenCode configuration change is
required for the fallback path; the proxy path is a code change only.

### 16.3 Capacity planning note

Phase 3B measured 0.71x throughput for 2 workers on the serialized thor128-2
backend. The existence of two `--parallel 2` Qwen4 instances on thor128
(:8080 via llama-swap, :8083 dedicated) is a *potential* capacity change,
but repointing workers is a deployment decision outside Phase 4A scope
(open question Q1). Until then, the honest operating point remains: worker
count scales execution capacity, not inference capacity; the scheduler's
group cap is the binding constraint.

---

## 17. Alternative architectures and tradeoffs

### A1. Keep stdio-only; add smarter polling (rejected)

Cheapest, but cannot fix lifetime coupling (§11.1) or push notifications
(§6.2); the trial's cost profile persists. Rejected as the target
architecture; its incremental pieces (batched tools, `worker_await`) are
adopted for direct mode anyway.

### A2. Persistent runtime daemon + thin MCP client (**adopted**)

- **Pros:** fixes lifetime coupling; watchers/monitoring survive sessions;
  enables push-style manager invocation; reuses the lease + WAL machinery
  already proven (Phase 2C/3B); MCP fallback preserves today's behavior
  exactly; systemd pattern already deployed for workers.
- **Cons:** one more long-lived process (~small RSS; the bridge is Python +
  SQLite, far lighter than a 556 MB OpenCode server); a localhost control API
  adds a (small, token-guarded) attack surface; two code paths (daemon vs.
  fallback) must be kept behaviorally equivalent — mitigated by making the
  fallback a pure proxy-target-less instantiation of the same `BridgeService`.
- **Why over A3:** A3 keeps the runtime in the MCP process but adds a separate
  monitor daemon — two processes sharing write access to job state, with the
  lease's residual gaps (§11.1) now spanning *different* responsibilities.
  Single-owner (daemon owns everything; MCP is a client) is the cleaner
  invariant and matches the existing "JobManager is the only mutator"
  convention.

### A3. In-process runtime + separate watchdog daemon (rejected — see A2)

### A4. Event-driven via OpenCode SSE/event system (rejected)

Empirically dead on 1.18.27 (heartbeats only —
[opencode-adapter.md](opencode-adapter.md) §1). If a future OpenCode enables
the experimental event system, the daemon's internal polling can be swapped
for subscriptions behind the same watcher interface; the event *log* design
is unaffected.

### A5. Manager as a long-lived persistent session (deferred option)

Saves per-batch cold start; requires context-compaction and resume logic,
and reintroduces "session must stay alive" fragility. Deferred; the
`ManagerAdapter` interface keeps it a drop-in alternative (§9.2).

### A6. Automated GPT API invocation as principal engineer (out of scope)

Changes the cost model and credential handling; not a dependency of any
phase; the packet protocol is transport-agnostic (§10.5).

### A7. Rewrite the bridge around the task layer (rejected)

The brief requires backward compatibility and incremental delivery; the
existing job layer is sound (§2.6) and the task layer composes above it
without touching job semantics.

---

## 18. Incremental implementation roadmap

Sequence adjusted from the brief's proposal: **restart-recovery (reattach)
moves up into 4B**, because it is the highest-value fix for the observed
trial failure, requires no new process, and is independently testable. The
daemon (brief's 4C) stays where proposed.

### Phase 4A — Architecture audit and design (this document)

Deliverable: this design + audit report. No code changes.

### Phase 4B — Durable tasks, events, and non-destructive recovery

Scope:
1. `user_version` migration runner; task-layer tables (§12.1) + `jobs`
   additive columns (§12.2).
2. `TaskManager` + dependency resolver + attempt accounting (§5).
3. Event log: emission at transition points, cursor reads (§8.2).
4. **Collect-or-reattach recovery** (§11.2) replacing abort-and-fail;
   `error_class` classification (§11.4).
5. Additive MCP tools: `worker_status_many`, `worker_events`, `worker_await`,
   `task_list`, `task_get`, `task_submit`, `task_cancel` (§13.2).
6. Hermetic tests + extended E2E (restart scenario now expects
   reattach/collection).

Acceptance criteria: see §20 (4B). System stays fully working; direct mode
unchanged; old DBs upgrade in place.

### Phase 4C — Persistent runtime daemon + deterministic monitoring

Scope:
1. `agent-bridge-runtime.service` (systemd user unit) running the runtime as
   a daemon with the localhost control API (§16.2).
2. MCP server becomes thin client with in-process fallback + lease-awareness
   warning (§13).
3. Deadlines, idle detection, retry/backoff policies (§11.3).
4. Metrics counters + `bridge_metrics` (§13.4).
5. E2E: daemon restart under load; MCP client disconnect; split-brain
   (daemon + fallback simultaneously) behavior.

Acceptance criteria: §20 (4C).

### Phase 4D — Local engineering manager adapter

Scope:
1. `ManagerAdapter` + `OpenCodeManagerAdapter` (§9.1).
2. Manager OpenCode server unit (:4100, Qwen4 via :8080) — deployment step
   requiring operator approval (new unit; does not touch existing units).
3. ManagerDispatcher: debounce, batch render, invoke, decision persistence,
   ack/replay (§9.3); manager lease.
4. Hierarchical mode end-to-end in a disposable repo: manager decomposes a
   plan, reviews results, records integration decisions.

Acceptance criteria: §20 (4D).

### Phase 4E — Principal engineer interface

Scope:
1. Packet rendering + `principal_packets` table + resolve CLI (§10.1–10.3).
2. Escalation pipeline: fingerprints, dedupe, severity, routing (§10.4).
3. Graph-autonomous mode: runtime executes an approved DAG with review gates.
4. Metrics: principal/manager invocation counts, escalation frequency.

Acceptance criteria: §20 (4E).

### Phase 4F — End-to-end validation, performance evaluation, ForgeCAD

Scope:
1. Full hierarchical trial on a disposable replica of a real task set, with
   frontier-usage measurement from an external source (§13.4 honesty
   constraints).
2. Comparison against the trial baseline: frontier invocations, wall time,
   verified output, recovery events.
3. ForgeCAD deployment (pending operator confirmation of repo path and
   cleanliness; brief forbids modifying ForgeCAD/SceneForge during 4A).
4. Decision review: whether to repoint worker inference (Q1) based on
   measured contention.

Acceptance criteria: §20 (4F).

Every phase leaves the system working: 4B is additive in-process; 4C adds a
daemon with a proven fallback; 4D/4E add optional layers engaged only by
project mode.

---

## 19. Detailed testing strategy

### 19.1 Hermetic (no real servers) — extends `tests/` (186 tests today)

- `test_tasks.py` (new): task state machine transitions (all legal +
  rejected edges), dependency gating (ready-on-completion, cycle rejection,
  cancellation propagation), attempt accounting (budget, infra-retry
  non-consumption), review/integration records.
- `test_events.py` (new): emission atomicity (event iff transition), cursor
  reads, replay after simulated restart, ack/idempotency (duplicate batch
  rejected), retention query.
- `test_recovery_reattach.py` (new, extends `fake_opencode.py`): the four
  §11.2 branches — settled-with-result (collected), still-running (reattached,
  watcher resumes, completion later collected), not-found (bounded retries
  then classified failure), settled-with-error (typed failure). Plus:
  session-list lag simulation (fake's known lag behavior).
- `test_error_classification.py` (new): each §11.4 class from real error
  shapes captured in Phase 2B/3B E2E logs.
- `test_deadlines.py` (new): deadline exceeded → event → policy action;
  idle detection without false positives on the 6-minute quiet-turn behavior
  documented in [opencode-adapter.md](opencode-adapter.md) §1.
- `test_manager_dispatcher.py` (new): debounce window, single in-flight,
  batch redelivery idempotency, decision persistence before ack, manager
  lease fencing (mirror of `test_lease.py` patterns).
- `test_migration.py` (new): version-0 DB → each successive version; old
  code reading new DB; no data loss.
- Existing suites (`test_jobs`, `test_scheduler`, `test_pool`, `test_lease`,
  `test_opencode_adapter`, `test_worktrees`, …) must stay green unmodified
  except where a recovery-behavior assertion is *intentionally* updated (the
  abort-and-fail tests become collect-or-reattach tests — flagged explicitly
  in the phase's change list).

### 19.2 Real E2E — disposable repos only (existing harness pattern)

- Extend `scripts/e2e_concurrent_real.py` scenario set:
  - **R1:** bridge SIGKILL while a job is mid-flight; worker session allowed
    to finish during the outage; restart → result **collected** (not FAILED).
  - **R2:** bridge SIGKILL; worker still running at restart → reattached;
    completion collected afterwards.
  - **R3:** worker server restart mid-job → `infrastructure`-classified
    failure; task requeues; resubmission completes (generalizes T9a).
  - **R4:** MCP client disconnect/reconnect with daemon running → jobs
    unaffected (new in 4C).
  - **R5 (4D):** manager invocation on a burst of 3 completions → exactly one
    manager session, one batch, decisions applied once.
  - **R6 (4E):** escalation dedupe — same failure twice → one open
    escalation, occurrences = 2.
- All E2E keep current safety rules: disposable `/tmp` repos, never the
  primary session, never non-disposable repositories, explicit preconditions.

### 19.3 Validation gates per phase

- `.venv/bin/pytest` green (hermetic).
- Relevant real E2E scenario green against the live worker servers.
- `scripts/verify_worker_config.py` passes (registry/server consistency).
- No regression in direct mode: run the existing single-job E2E
  (`e2e_opencode_real.py`) at least once per phase.

---

## 20. Acceptance criteria per implementation phase

### Phase 4A (this phase)

- [x] This document exists with evidence-backed audit (§2), trial analysis
  (§3), designs (§5–§16), roadmap (§18), testing strategy (§19), and
  acceptance criteria (here).
- [x] No production source, schema, MCP behavior, service, config,
  registration, OpenCode config, llama-swap, model load, thor128-2 deployment,
  orin access, or ForgeCAD/SceneForge touched.
- [x] All pre-existing staged/uncommitted changes preserved (verified:
  working tree untouched apart from this document).

### Phase 4B

1. Migration runner upgrades a version-0 DB in place; all 186+ existing
   hermetic tests pass; new hermetic tests (§19.1) pass.
2. A job whose OpenCode session settles during a bridge restart is
   **collected** to COMPLETED with result + telemetry on the next startup
   (E2E R1) — proven against the live worker.
3. A job whose session is still running at restart is reattached and
   completes normally (E2E R2).
4. Every FAILED job carries an `error_class`; infrastructure interruptions
   no longer consume task attempt budgets.
5. `worker_events`/`worker_status_many`/`worker_await` function within the
   30 s client timeout; direct-mode E2E unchanged in behavior.
6. Worktree/branch preservation rules unchanged (existing worktree tests
   green).

### Phase 4C

1. Runtime runs as `agent-bridge-runtime.service`; survives MCP client
   disconnect and OpenCode session restart with jobs unaffected (E2E R4).
2. Daemon SIGKILL → systemd restart → collect-or-reattach recovery completes
   with zero job loss for sessions that settled or kept running.
3. Fallback mode (daemon absent) behaves exactly like today's stdio server;
   fallback-with-live-lease logs the ownership warning.
4. Deadlines and idle detection produce events without any LLM inference
   (verified by absence of manager/principal invocations in the event log
   during a stalled-job scenario).
5. `bridge_metrics` returns the §13.4 counters with sane values after a
   mixed workload.

### Phase 4D

1. Manager server unit deployed with approval; isolated from workers and
   primary session (verify: distinct XDG dirs, credentials, port; worker A
   MainPID unchanged before/after — Phase 3B safeguard pattern).
2. A burst of N completions produces exactly one manager invocation
   (E2E R5); decisions applied exactly once under forced redelivery.
3. Manager is never active between batches (no lingering session; verified
   via the manager server's session list).
4. Hierarchical E2E in a disposable repo: plan → decompose → execute →
   review → integration decision recorded; git state integrated only by
   explicit reviewer action.
5. Manager swap test: a stub `ManagerAdapter` (hermetic) passes the same
   contract tests as the OpenCode one (replaceability proof).

### Phase 4E

1. Escalation pipeline: duplicate failures dedupe to one open escalation
   (E2E R6); routine failures never render packets (verified in a scenario
   with retryable test failures).
2. Packet size bounded (≤ configured budget); packets contain no raw logs or
   transcripts (asserted in tests).
3. Principal decisions round-trip: render → resolve CLI → persisted →
   runtime acts (task materialization from an approved plan).
4. Graph-autonomous mode executes an approved DAG with zero manager
   invocations until a review gate.

### Phase 4F

1. Hierarchical trial on a disposable replica completes with measured:
   frontier invocations, manager invocations, worker attempts, recovery
   events, verified tasks completed — against the trial baseline (§3.1).
2. Frontier usage measured from an external source; no claims based on
   cached-token or context-utilization proxies.
3. Target: frontier-model invocations for routine monitoring reduced to
   **zero** in hierarchical mode (architecturally guaranteed; verified by
   event-log inspection), and total frontier usage per verified task
   demonstrably below the trial's.
4. ForgeCAD deployment executed only with explicit operator authorization,
   after all prior criteria pass.

---

## 21. Open questions for the operator

| # | Question | Why it matters |
| --- | --- | --- |
| Q1 | Should the two worker servers be repointed from the thor128-2 tunnel (:8082) to a local thor128 instance (:8083 dedicated, or :8080 llama-swap default)? Both are `--parallel 2` locally; the tunnel is unsupervised (D6) and the Phase 3B backend was recorded as `--parallel 1`. | Changes real worker capacity, removes a fragility, and affects the §16.3 planning note. Deployment decision; out of 4A scope. |
| Q2 | What is the llama-server on thor128 :5807 (same Qwen4 model, started 14:05)? | Unknown resource; must be accounted for before capacity claims. |
| Q3 | Confirm thor128-2's current llama-swap parallelism (Phase 3B recorded `--parallel 1` from a harness note; config not captured). | Group-cap calibration (D5). |
| Q4 | Approve new units/ports: runtime control API :4310, manager server :4100, unit names `agent-bridge-runtime` / `agent-bridge-manager`. | Phase 4C/4D deployment prerequisites. |
| Q5 | Approve manager inference target thor128 :8080 (llama-swap default alias) vs. :8083 for the manager server. | Brief says :8080; :8083 exists and is dedicated. Operator choice. |
| Q6 | Keep or clean the three mock registry entries (`thor128-2-qwen4`, `orin-1/2`)? | They are not inference resources; clarity for capacity accounting. |
| Q7 | ForgeCAD repo path + cleanliness state for Phase 4F. | 4F prerequisite; brief forbids modification during 4A. |
| Q8 | External source for frontier-usage measurement in 4F (subscription dashboard? API billing?). | §13.4 honesty constraint; needed before any cost claim. |

---

## 22. Recommended next step

**Phase 4B** (durable tasks, events, and collect-or-reattach recovery),
pending operator review of this document and answers to Q1–Q8 where they
affect 4B scope (only Q6 mildly; 4B is otherwise independent of the
deployment questions).