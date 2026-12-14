# Phase 4D Results — Local Engineering Manager

**Date:** 2026-12-13.
**Scope:** Phase 4D of `docs/phase-4a-hierarchical-orchestration.md` (§12
roadmap item 4D; acceptance criteria §20 (4D)): a local, event-driven
*engineering manager* that sits above the persistent runtime daemon. It is
invoked only for meaningful engineering decisions (never by periodic polling),
receives compact bounded decision packets, returns validated structured
decisions, and drives the durable task layer — with durable manager state,
idempotent replay, cost-first telemetry, and escalation *preparation* only.
**Status:** implemented; full suite green (**427 tests**: 359 baseline +
68 new hermetic). No commits, no pushes, no service restarts, no production
database write, no systemd unit installed, no worker/inference/credential
change, no Phase 4E functionality. The manager is **optional and disabled by
default** (absent a `manager:` registry section and a `hierarchical` project).

Every claim below traces to source, a test, or a command output captured in
this repository. Nothing is estimated.

---

## 1. Executive summary

- **The manager is a thin, replaceable seam.** A new `manager` package
  (`src/agent_bridge/manager/`) defines the `ManagerAdapter` interface and two
  implementations: a hermetic `ScriptedManagerAdapter` (tests) and the
  `OpenCodeManagerAdapter` (a dedicated manager OpenCode server). Both pass the
  **same** contract tests (`tests/test_manager_adapter_contract.py`), proving
  replaceability (acceptance criterion 5).
- **Event-driven, never polled.** `ManagerDispatcher` watches the durable event
  log and invokes the manager **only** when decision-relevant events exist for
  a `hierarchical` project. Non-qualifying events are consumed without any
  inference; a `direct`-mode (or unregistered) project is never touched
  (acceptance criterion 2; principles 1, 6).
- **Bursts collapse; decisions apply exactly once.** A burst of completions
  produces **one** invocation with one bounded packet, and a redelivered batch
  reuses its persisted decision instead of re-applying it (deterministic
  `batch_id` + `UNIQUE` decision row + persist-before-ack). Verified in the
  dispatcher suite and the end-to-end simulation (acceptance criterion 2;
  principle 9).
- **Compact, bounded context.** `ManagerPacket` carries deltas and summaries
  only — never transcripts or raw logs — and is hard-capped to a configurable
  byte budget (principle 8).
- **Structured, validated decisions.** `ManagerDecision` uses closed
  vocabularies (`Literal` verdicts/statuses/severities) and bounded strings;
  `DecisionApplier` maps each element deterministically onto existing task-layer
  operations and records stale references in `skipped` instead of aborting.
- **Git is integrated only by an explicit reviewer action.** The runtime
  *records* integration decisions; it never runs a merge. The simulation proves
  `main` is untouched after a recorded `merged` decision and changes only when a
  reviewer explicitly merges (acceptance criterion 4; Phase 4A §14).
- **The manager is never active between batches.** `OpenCodeManagerAdapter` is
  stateless-per-batch: a fresh session per invocation, no watcher, no
  background health loop; a settled session is not an active one (acceptance
  criterion 3).
- **Cost-first telemetry.** `MetricsStore` + the `bridge_metrics` tool report
  maintained counters (manager invocations, redeliveries, escalations prepared)
  merged with counters derived deterministically from the event log and job
  token totals — never estimated (principle 12).
- **Additive and backward compatible.** Schema v2 adds four tables; the runtime,
  task layer, and every existing test are unchanged. Without a `manager:` config
  section the system behaves exactly as before Phase 4D.

---

## 2. What was built

### 2.1 Manager package (`src/agent_bridge/manager/`)

| Module | Responsibility |
| --- | --- |
| `models.py` | The decision protocol: `ManagerPacket` (bounded input) and `ManagerDecision` (validated output) plus `TaskSubmission`, `ReviewVerdict`, `IntegrationDirective`, `EscalationRequest`, `TaskDelta`, `ReviewItem`, `EscalationItem`, `EscalationRecord`. Closed vocabularies via `Literal`; hard bounds (`MILESTONE_CONTEXT_LIMIT`, `REVIEW_SUMMARY_LIMIT`, `RATIONALE_LIMIT`). |
| `adapter.py` | `ManagerAdapter` ABC: `worker_id`, sync `is_available()`, async `invoke(packet)`, async `shutdown()`. The replaceability seam. |
| `packet.py` | `render_manager_packet` (markdown + embedded decision template, guaranteed ≤ budget), `extract_decision_json`, `parse_decision`. |
| `decisions.py` | `DecisionApplier`: the only path from a decision to task state. Maps `task_submissions` → `create_task` (topological, by `key`), `review_verdicts` → `record_review`, `integration_directives` → `record_integration`, `escalation_requests` → tracker. Defensive: stale references go to `skipped`. |
| `escalation.py` | `EscalationTracker` (**prepare-only**): deterministic fingerprint, dedupe against open escalations, severity from deterministic signals only. Principal routing/rendering is Phase 4E. |
| `store.py` | `ManagerStore` (shares the JobStore connection/lock): escalations, batches, decisions, idempotent upsert/insert. |
| `metrics.py` | `MetricsStore`: maintained counters + counters derived from events/job rows; `all()` merged snapshot. Honesty policy: omit rather than estimate. |
| `dispatcher.py` | `ManagerDispatcher`: the event-driven loop — watch, mode-gate, debounce, render, invoke, persist-before-ack, apply, submit, ack, metrics. |
| `opencode_adapter.py` | `OpenCodeManagerAdapter`: stateless-per-batch manager over a dedicated OpenCode server; reuses the session driver's empirically-verified completion detection. |

### 2.2 Schema v2 migration (`src/agent_bridge/storage.py`)

`SCHEMA_VERSION` 1 → 2; four additive tables (no existing table/column altered
or dropped), replay-safe and forward-only:

- `escalations` — deduplicated escalation records; a partial unique index
  (`idx_escalations_open_fp`) enforces one open escalation per fingerprint;
  `detail` is a compact JSON handoff for Phase 4E (never raw logs).
- `manager_batches` — one row per delivered batch, keyed by deterministic
  `batch_id`.
- `manager_decisions` — the structured decision per batch; `batch_id UNIQUE` is
  the idempotency guard (§8.4).
- `metrics_counters` — cost-first operational counters.

Verified by `tests/test_migration.py` (fresh DB at v2 with all four tables; a
v1 database with live rows migrates in place; v2 migration is replay-safe).

### 2.3 Orchestration mode, service, and config integration

- **Mode is a project property.** `projects.metadata.orchestration_mode` ∈
  `direct | hierarchical | graph-autonomous` (`tasks.ORCHESTRATION_MODES`).
  `TaskStore.update_project_metadata`, `TaskManager.set_project_mode`, and the
  `BridgeService.set_project_mode` / `project_set_mode` MCP tool set it. Only
  `hierarchical` projects engage the manager; all three modes coexist in one
  runtime (Phase 4A §13.3).
- **Service wiring.** `BridgeService` gains a `MetricsStore`, `bridge_metrics()`,
  and `build_manager_dispatcher(adapter, **kwargs)` — a factory that wires the
  dispatcher to the service's task layer, event log, metrics, and escalation
  store. The dispatcher is **not** started automatically; its lifecycle is owned
  by the caller (the persistent daemon or a harness).
- **MCP tools (additive).** `project_set_mode` and `bridge_metrics` join the
  existing tool surface; names/schemas/behavior of all prior tools are unchanged.
  They work in **both** runtime modes: the Phase 4C invariant that the runtime
  operation registry mirrors the MCP tool surface 1:1 is preserved — two new
  operations (`project_set_mode`, `bridge_metrics`) were added to
  `runtime/protocol.py` (strict params + result models, handlers, registry) and
  two matching methods to `DaemonClient`, so the thin-client (daemon) path is
  first-class, not an afterthought. The registry now carries 16 operations
  matching the 16 MCP tools.
- **Registry config.** An optional top-level `manager:` section
  (`config.ManagerConfig`) carries the manager server URL, credential env-var
  names, packet budget, debounce/poll intervals, consumer prefix, batch size,
  and trigger event kinds. `ManagerConfig.build_adapter()` constructs the
  `OpenCodeManagerAdapter`. Absent the section, `BridgeConfig.manager is None`
  and the manager is disabled (fully backward compatible). The production
  `config/workers.yaml` is **unchanged**.

### 2.4 Deployment templates (NOT installed)

| Artifact | Purpose |
| --- | --- |
| `deploy/agent-bridge-manager.service` | systemd **user** unit template for a dedicated manager OpenCode server (port 4100, isolated `agent-bridge-manager` XDG dirs, own credentials). |
| `config/manager.example.env` | Bridge-side manager credentials (`OPENCODE_MANAGER_*`) + the `manager:` registry-section shape. |

No unit is installed, no service started, no port opened, no MCP client config
changed. See §5.

---

## 3. Cost-first orchestration — compliance mapping

The canonical **15 cost-first orchestration principles** are authoritative and
preserved in `docs/cost-first-orchestration.md`. Each principle is mapped below
to one of the five status categories defined there (§5 of that document), with
supporting references. **No compliance is claimed without evidence.** Phase 4D's
scope is the local engineering manager; principal-packet rendering, graph-
autonomous DAG execution, model routing, and budget control (Phase 4E/future)
are recorded as supported-but-not-implemented or deferred where applicable.

Status vocabulary: **Implemented and verified** · **Partially implemented** ·
**Architecturally supported but not implemented** · **Deferred to a specific
future phase** · **Unsupported or requiring an architectural change**.

| # | Principle (abbreviated) | Status |
| --- | --- | --- |
| 1 | Deterministic ops run without LLM inference | Implemented and verified |
| 2 | Prefer local inference for reliable engineering work | Architecturally supported but not implemented |
| 3 | External invocation optional, authorized, budget-controlled | Partially implemented |
| 4 | Fully operational without external model credentials/quotas | Implemented and verified |
| 5 | No automatic paid API consumption by default | Implemented and verified |
| 6 | Manager invocations event-triggered, not polled | Implemented and verified |
| 7 | Batch decisions/completion events | Implemented and verified |
| 8 | Compact task-specific context, not full histories/transcripts | Implemented and verified |
| 9 | Prevent duplicate execution/retries/escalation | Implemented and verified |
| 10 | Interchangeable providers, configurable selection | Implemented and verified |
| 11 | Route to lowest-cost capable model | Deferred to a specific future phase |
| 12 | Track invocations, tokens, cost, quota, duration, rework, output | Partially implemented |
| 13 | Configurable spending limits / inference disablement | Partially implemented |
| 14 | Never escalate to a pricier model just because cheaper is slower | Deferred to a specific future phase |
| 15 | Preserve quality/correctness/regression verification | Implemented and verified |

### 3.1 Evidence per principle

**1. Deterministic operations run without LLM inference — Implemented and
verified.** The entire manager loop except the single batched
`ManagerAdapter.invoke` is deterministic: `ManagerDispatcher` (watch/mode-gate/
debounce/render/persist/ack), `DecisionApplier` (decision → task state),
`EscalationTracker` (fingerprint/dedupe/severity), and `MetricsStore` perform no
inference. The hermetic suite runs the full loop with the stub adapter and **no
model credentials of any kind**. Evidence: `src/agent_bridge/manager/
dispatcher.py`, `decisions.py`, `escalation.py`, `metrics.py`;
`tests/test_manager_dispatcher.py` (13), `tests/test_manager_components.py`
(28), `tests/test_manager_simulation.py` (4) — all hermetic.

**2. Prefer local inference — Architecturally supported but not implemented.**
The manager seam is provider-agnostic: `OpenCodeManagerAdapter` only knows a
server URL; the manager's model/provider is configured in that server's own
`opencode.json`, and the deployment template
(`deploy/agent-bridge-manager.service`) points it at **local** inference. No
automatic local-preference or local-vs-external routing *behavior* exists in
code (that is model routing, principle 11). Evidence:
`src/agent_bridge/manager/opencode_adapter.py` (URL-only),
`deploy/agent-bridge-manager.service` (local-inference provider note),
`docs/architecture.md` §1.

**3. External invocation optional, authorized, budget-controlled — Partially
implemented.** *Optional:* the manager is disabled without a `manager:` registry
section, and only `hierarchical` projects invoke it
(`tests/test_config.py::test_manager_section_absent_is_none`,
`tests/test_manager_dispatcher.py::test_direct_mode_project_is_never_managed`).
*Authorized:* the adapter requires configured credentials and surfaces a clean
error on `401` (`opencode_adapter._auth`/`_create_session`). *Budget-controlled:*
**no budget mechanism exists** (Phase 4E/future). Evidence:
`src/agent_bridge/config.py` (`ManagerConfig`), `manager/dispatcher.py`
(`hierarchical_projects` gate), `manager/opencode_adapter.py`.

**4. Fully operational without external model credentials/quotas — Implemented
and verified.** The runtime, task layer, and MCP surface operate with no manager
and no model credentials. A configured-but-unreachable manager degrades
gracefully: the batch is left un-acked and redelivered, never lost, and the
runtime keeps serving. Evidence:
`tests/test_manager_dispatcher.py::test_adapter_unavailable_leaves_batch_unacked`,
`::test_invoke_error_leaves_batch_for_redelivery`; the full 427-test suite runs
credential-free.

**5. No automatic paid API consumption by default — Implemented and verified
(orchestration layer).** The manager is opt-in twice over (registry section +
project mode); the default project mode is unset/`direct`, so nothing invokes any
model automatically. The deployment template uses local inference, not a paid
API. Evidence: `src/agent_bridge/config.py` (manager optional),
`manager/dispatcher.py` (mode gate), `tests/test_manager_dispatcher.py`
(gating tests), `config/manager.example.env`.

**6. Manager invocations event-triggered, not polled — Implemented and
verified.** `ManagerDispatcher.poll_once` invokes the manager **only** when
decision-relevant events (`DEFAULT_MANAGER_EVENT_KINDS`) exist for a
`hierarchical` project; otherwise it consumes the events without inference. The
`run_until_stop` loop polls the *event log* deterministically but never invokes a
model on a timer. Evidence: `manager/dispatcher.py` (`_is_qualifying`,
`poll_once`), `tests/test_manager_dispatcher.py::
test_non_qualifying_events_consumed_without_invocation`,
`::test_auto_select_ignores_projects_without_qualifying_events`,
`tests/test_manager_simulation.py`.

**7. Batch decisions/completion events — Implemented and verified.** Debounce
collapses a burst of completions into **one** invocation carrying one bounded
packet; related decisions are batched and applied together. Evidence:
`manager/dispatcher.py` (debounce + re-read),
`tests/test_manager_dispatcher.py::test_burst_of_completions_produces_one_invocation`,
`tests/test_manager_simulation.py::test_burst_of_completions_one_invocation`
(5 completions → 1 invocation, 1 packet with 5 review items).

**8. Compact task-specific context — Implemented and verified.** `ManagerPacket`
carries deltas/summaries only (never transcripts or raw logs, which stay in
`job_logs`); `render_manager_packet` is hard-capped to the configured byte
budget, and review summaries are capped at `REVIEW_SUMMARY_LIMIT`. Evidence:
`manager/models.py` (bounds), `manager/packet.py` (budget),
`tests/test_manager_components.py` (budget + no-raw-log assertions),
`AGENTS.md` ("Keep MCP responses compact; raw logs stay in the store").

**9. Prevent duplicate execution/retries/escalation — Implemented and
verified.** Duplicate *decision application* is prevented by the deterministic
`batch_id` + `UNIQUE` decision row + persist-before-ack: a redelivered batch is
recognized and never re-applied. *Repeated escalation of unchanged problems* is
prevented by the escalation fingerprint dedupe (one open escalation per
fingerprint). *Redundant investigation* is prevented by event-driven, batched
invocation. Evidence:
`tests/test_manager_dispatcher.py::test_decision_applied_exactly_once_under_forced_redelivery`,
`tests/test_manager_simulation.py::test_decision_exactly_once_under_redelivery`,
`tests/test_manager_components.py` (escalation dedupe),
`manager/store.py` (`upsert_open_escalation`), `manager/escalation.py`
(`compute_fingerprint`). *Scope note:* duplicate task **dispatch** remains
prevented by Phase 4C's exclusive ownership; 4D adds manager-level dedupe.

**10. Interchangeable providers, configurable selection — Implemented and
verified.** `ManagerAdapter` is a pluggable seam: the stub and OpenCode
adapters pass the identical contract suite. The manager's provider/model enters
only through the manager server's own config and the registry URL — the core
hardcodes no provider. Evidence:
`tests/test_manager_adapter_contract.py` (5 — same contract for both adapters),
`manager/adapter.py`, `config.py` (`manager:` section), `AGENTS.md` §Conventions.

**11. Lowest-cost capable model routing — Deferred to a specific future
phase.** The manager uses a single configured model; per-task model routing is
Phase 4E/future functionality. (The registry's `model`/`inference_group` fields
and the manager URL are the hooks it will use.)

**12. Track invocations/tokens/cost/quota/duration/rework/output — Partially
implemented.** `MetricsStore` maintains `manager.invocations`,
`manager.batches_redelivered`, `escalations.prepared`, and derives
`worker.attempts`, `tasks.completed`, `tasks.failed_attempts`,
`tasks.escalated`, `recovery.*`, `events.*`, and worker token telemetry
(`worker.tokens_in/out/reasoning`) deterministically from the event log and job
rows; `bridge_metrics` exposes the merged snapshot. Estimated cost, quota
consumption, rework, and verified-output-per-dollar are **intentionally omitted
rather than estimated** (honesty policy, Phase 4A §13.4). Evidence:
`manager/metrics.py` (`KNOWN_COUNTERS`, `_EVENT_KIND_COUNTERS`),
`service.py::bridge_metrics`, `server.py::bridge_metrics`,
`tests/test_manager_components.py` (metrics),
`tests/test_manager_simulation.py` (`manager.invocations == 3`).

**13. Configurable spending limits / inference disablement — Partially
implemented.** *External inference disablement* is supported two ways: omit the
`manager:` registry section (manager `None`, no invocation) and/or keep projects
out of `hierarchical` mode. *Hard spending limits and escalation budgets* do not
exist (Phase 4E/future). Evidence: `config.py` (manager optional),
`dispatcher.py` (mode gate), `tests/test_config.py`,
`tests/test_manager_dispatcher.py` (gating).

**14. Never escalate to a pricier model because a cheaper one is slower —
Deferred to a specific future phase.** Phase 4D introduces no model-escalation
behavior. Its `EscalationTracker` prepares *engineering* escalations (to the
principal, Phase 4E) from deterministic signals; it never selects a model.

**15. Preserve quality/correctness/regression verification — Implemented and
verified.** No cost-saving measure trades away correctness: decisions are
validated at the boundary (closed vocabularies, bounded strings), applied
defensively (stale references recorded, not raised), git integration is gated
behind an explicit reviewer action, and the full regression suite is preserved
and expanded (359 → 427 tests, all green). Evidence: `.venv/bin/pytest`
(427 passed), `manager/models.py` (validation), `manager/decisions.py`
(defensive apply), `tests/test_manager_simulation.py::
test_git_integration_requires_explicit_reviewer_action`.

### 3.2 Summary and deferrals

- **Implemented and verified (9):** principles 1, 4, 5, 6, 7, 8, 9, 10, 15.
  Phase 4D is where the event-triggered (6), batched (7), and dedupe (9)
  manager principles become real behavior.
- **Partially implemented (3):** principles 3, 12, 13 — the implemented portions
  are optional/authorized manager invocation, config-level disablement, and
  deterministic invocation/task/token telemetry; budget control, cost/quota/
  rework/verified-output metrics, and spending limits remain.
- **Architecturally supported but not implemented (1):** principle 2 — the seam
  is provider-agnostic and the template uses local inference; no automatic
  local-preference behavior.
- **Deferred to a specific future phase (2):** principles 11, 14 — model routing
  and escalation policy are Phase 4E/future.
- **Unsupported or requiring an architectural change (0):** none.

---

## 4. Test evidence

Full suite: **427 passed** (`.venv/bin/pytest -k "not e2e"`, ~70 s). The e2e
scripts are excluded (they require live servers/inference, §6).

### 4.1 New hermetic tests (68)

| File | Tests | Covers |
| --- | --- | --- |
| `tests/test_manager_dispatcher.py` | 13 | Mode gating (direct/unregistered never managed); burst → 1 invocation; exactly-once under forced redelivery (+ redelivered metric); consumption without invocation; auto-select; adapter-unavailable / invoke-error leave batch un-acked; post-decision submission; debounce; deterministic `batch_id`; oldest-event project selection. |
| `tests/test_manager_components.py` | 28 | Model bounds; packet budget + JSON extraction/parsing; store idempotency; escalation fingerprint/severity/dedupe; metrics maintained + derived; applier DAG/staleness/submit/escalation/questions. |
| `tests/test_manager_simulation.py` | 4 | End-to-end hierarchical loop (plan → decompose → execute → review → integration); git integrated only by explicit reviewer action; burst → 1 invocation; exactly-once under redelivery. |
| `tests/test_manager_adapter_contract.py` | 5 | Same contract for stub + OpenCode adapters; stateless-per-batch (fresh session per invoke, all sessions idle); invalid reply / server error → `ManagerInvokeError`. |
| `tests/test_config.py` | +8 | `manager:` section absent → `None`; valid/defaults; missing URL / non-mapping / bad event_kinds / bad numeric → `ConfigError`; `build_adapter()`. |
| `tests/test_migration.py` | +3 | Fresh DB at v2 with the four manager tables; v1 DB with live rows migrates in place; v2 migration replay-safe. |
| `tests/test_server.py` | +5 | `project_set_mode` (valid / invalid mode / unknown project) and `bridge_metrics` MCP tools (legacy mode); `build_manager_dispatcher` factory wiring; `test_tools_registered` extended. |
| `tests/test_mcp_daemon_mode.py` | +2 | `project_set_mode` and `bridge_metrics` over the daemon transport (thin-client path); tool-surface parity test still green. |

Supporting fixtures: `tests/manager_stub.py` (`ScriptedManagerAdapter`, now with
a `queue()` method for multi-batch simulations) and an additive
`reply_text` hook in `tests/fake_opencode.py`.

### 4.2 Baseline preserved

All 359 pre-existing tests still pass, including the runtime daemon, ownership,
task-layer, storage, and MCP suites. The production database
(`data/agent_bridge.db`) was **not** written by any test or script; schema v2
runs only against disposable `tmp_path` databases.

---

## 5. Deployment artifacts (templates — nothing installed)

| Artifact | Purpose |
| --- | --- |
| `deploy/agent-bridge-manager.service` | systemd **user** unit template: dedicated manager OpenCode server, port **4100**, isolated `agent-bridge-manager` XDG dirs, own credentials (`manager-serve.env`), loopback hardening. Mirrors the worker-server isolation pattern (`docs/opencode-adapter.md` §4). |
| `config/manager.example.env` | Bridge-side credentials (`OPENCODE_MANAGER_USERNAME/PASSWORD`, must match the server's `OPENCODE_SERVER_*`) + the documented `manager:` registry-section shape. |

Isolation is by construction: the manager never shares a process, session,
config, credential, or port with the primary session (4097), worker A (4098),
worker B (4099), or the runtime daemon (4310). Deploying it is a separate
operator step requiring approval (Phase 4A Q4). **No unit is installed, no
service is started, no port is opened in production, and no MCP client
configuration is changed.** Rollback is trivial: remove the `manager:` section
(or keep projects out of `hierarchical` mode); schema v2 is additive, so the
runtime reads the same store with or without the manager.

---

## 6. What this phase deliberately did NOT do

- **No deployment.** The manager server unit/env are templates only (§5); the
  manager OpenCode server was not created, started, or health-checked.
- **No live manager invocation.** `OpenCodeManagerAdapter` is tested against the
  hermetic fake OpenCode server only; no real manager server or live inference
  was exercised.
- **No Phase 4E functionality.** Principal-packet rendering, the `principal_packets`
  table, the resolve CLI, escalation routing/resolution, and graph-autonomous
  DAG execution are out of scope. 4D only *prepares* escalations.
- **No model routing, budget control, or spending limits** (principles 11, 13
  budget, 14 deferred).
- **No production database migration, no worker/inference/credential change, no
  service restart, no commit, no push.** The production `config/workers.yaml`
  and `data/agent_bridge.db` are untouched.

---

## 7. Verification commands

```bash
# Full hermetic suite (no real servers, no production resources)
.venv/bin/pytest -k "not e2e"                       # 427 passed

# Phase 4D manager tests only
.venv/bin/pytest tests/test_manager_dispatcher.py \
               tests/test_manager_components.py \
               tests/test_manager_simulation.py \
               tests/test_manager_adapter_contract.py   # 50 passed

# Schema v2 migration
.venv/bin/pytest tests/test_migration.py            # 8 passed

# Config (manager section)
.venv/bin/pytest tests/test_config.py               # 16 passed

# Runtime registry parity + the new tools over both modes
.venv/bin/pytest tests/test_runtime_protocol.py \
               tests/test_mcp_daemon_mode.py \
               tests/test_server.py                     # all green
```

---

## 8. Known limitations

- **No independent manager lease.** The dispatcher relies on the runtime's
  exclusive ownership (Phase 4C lease) to run a single logical manager per
  database. The deterministic `batch_id` + `UNIQUE` decision row prevent
  duplicate *application* even under concurrent delivery, but duplicate
  *invocation* would require two dispatchers against one database — prevented by
  the runtime's single-owner model, not by a manager-specific lease.
- **Single manager per database.** There is one manager consumer prefix
  (`manager:<project_id>`); there is no multi-manager sharding or per-project
  manager specialization.
- **Dependent-task dispatch is a runtime responsibility.** A manager decision
  can create and submit a task DAG, but a task that becomes READY later (a
  dependency completing) is dispatched by the runtime, not re-submitted by a
  later decision (`ManagerDecision` has no "submit existing task" element). The
  simulation dispatches it explicitly; a future phase may add a ready-task sweep
  or a submit-existing element.
- **Escalation is prepare-only.** 4D computes fingerprint/severity/dedupe and
  persists an `open` record; principal-packet rendering, routing, and resolution
  are Phase 4E.
- **Metrics omit cost/quota/rework/verified-output.** Consistent with the
  honesty policy, these are not estimated; only deterministically derivable
  counters are reported (principle 12 partial).
- **Manager model quality is unverified.** The manager's decision quality
  depends on its configured model; 4D verifies the *protocol* (bounded packets,
  validated decisions, deterministic application), not the model's judgment.

---

## 9. Recommended next steps

1. **Phase 4E — principal engineer interface:** packet rendering +
   `principal_packets` table + resolve CLI; escalation routing/resolution on top
   of 4D's prepared escalations; graph-autonomous DAG execution with review
   gates; the remaining metrics (cost/quota/rework/verified output).
2. **Deploy the manager (with approval):** install `manager-serve.env`, the
   `agent-bridge-manager` unit, and a `manager:` registry section; then run a
   live hierarchical trial in a disposable repo and verify acceptance criterion
   3 (no lingering session) against the real manager server's session list.
3. **Reconcile principle 2/11:** decide the manager's model-routing policy
   (local-first, lowest-cost capable) when 4E introduces routing.
4. **Consult `docs/cost-first-orchestration.md` in every phase** and report
   per-principle compliance with evidence, as required by §4 of that document.