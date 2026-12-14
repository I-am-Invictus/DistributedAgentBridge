# Phase 4E Results — Principal Engineer Interface, Cost Controls, Escalation Completion

**Date:** 2026-12-13
**Status:** Complete. **562 tests passed** (427-test baseline preserved + 135 new).
Production environment untouched: no commits, no pushes, no systemd installs, no
production database migration, no changes to worker servers, inference servers,
llama-swap, SSH tunnels, or port 5807. No paid external API was invoked at any
point (the full E2E simulation is hermetic).

Phase 4E delivers the **principal engineer interface**: a manual,
provider-agnostic packet/response exchange through which a human principal
engineer makes high-value engineering decisions (project init, milestone plans,
architecture decisions, escalation resolutions, critical reviews, milestone
acceptance). It completes the escalation workflow started in Phase 4D, adds
**cost-first operating controls** (profiles, budgets, usage tracking, overrides),
**model-selection routing**, and **integration authorization**, and exposes
everything through MCP tools, runtime operations, and a dedicated CLI.

---

## 1. Executive summary

| Deliverable | Result |
| --- | --- |
| Principal packet/response layer (models, rendering, store, workflow) | Built; schema v3; one-response-per-packet semantics |
| Escalation workflow completion (resolve, redirect, cancel, budget hooks) | Built on top of 4D's prepare-only escalations |
| Cost-first controls (profiles, budgets, usage, overrides) | Built; `authorize_external` is the single enforcement gate |
| Model-selection routing (lowest-capable-tier, fail-closed) | Built; no latency input exists (principle 14) |
| Integration authorization (risk model, reviewer policy) | Built; workers never self-approve |
| Surfaces: 6 MCP tools, 6 runtime operations (16 → 22), `scripts/principal_cli.py` | Built; CLI verified in both daemon and direct modes |
| Hermetic cost-first E2E simulation | Built; full principal loop, zero credentials, zero external usage |
| Compliance mapping against the 15 canonical principles | This document §3, with per-principle evidence |
| Phase 4F deployment plan with manual operator checkpoints | This document §9 |

---

## 2. What was built

### 2.1 Principal engineer interface (`src/agent_bridge/manager/principal_*.py`)

Four new modules implement the interface:

- **`principal_models.py`** — the contracts. A closed set of **6 packet kinds**
  (`project_init`, `milestone_plan`, `architecture_decision`,
  `escalation_resolution`, `critical_review`, `milestone_acceptance`) and a
  closed **8-action vocabulary** a response may contain (`milestone_plan`,
  `architecture_decision`, `escalation_resolution`, `review_verdict`,
  `integration_directive`, `corrective_action`, `verification_requirement`,
  `milestone_acceptance`). Each action maps onto a deterministic task-layer or
  escalation-layer operation — there is **no free-form execution element** (no
  shell, no raw database writes). Per-kind default permitted actions are defined
  in `KIND_DEFAULT_ACTIONS`; a packet may narrow the set, never widen it. All
  text fields are bounded (objective/decision-request/rationale ≤ 1000 chars,
  note items ≤ 400, note lists ≤ 20).
- **`principal_packet.py`** — deterministic packet rendering. Context is
  bounded by `cost.max_context_bytes`; when context is truncated the rendering
  **reports the omissions** (the principal is never silently given an
  incomplete picture). Each packet carries a **fingerprint**: SHA-1 of the
  canonical JSON of its content *excluding* identity fields and timestamps, so
  two packets describing the same decision are dedup-able.
- **`principal_store.py`** — persistence for `principal_packets` and
  `principal_responses` (schema v3). `principal_responses.packet_id` is
  **UNIQUE**: exactly one response per packet.
- **`principal_service.py`** — the workflow. `export_packet(...)` renders and
  persists a packet; `submit_response(...)` validates the response against the
  packet's permitted actions, applies each action deterministically through the
  task/escalation layers, and records the response. Duplicate/stale/unknown
  submissions are rejected with distinct reasons; a rejected response **consumes
  the packet's response slot** (a corrected decision requires exporting a fresh
  packet), except unknown-packet rejections, which persist no response row.
  Duplicate rejections report the *existing* `response_id` so callers can
  correlate.

### 2.2 Schema v3 migration (`src/agent_bridge/storage.py`)

`SCHEMA_VERSION = 3`. The `if version < 3:` block adds four tables with
indexes: `principal_packets`, `principal_responses`, `cost_policy` (overrides),
`cost_usage` (period-keyed usage records). Fresh databases get all v3 tables;
v2 databases migrate in place with live rows preserved (both directions covered
by `tests/test_migration.py`).

### 2.3 Cost-first controls (`src/agent_bridge/manager/cost.py`)

- **Operating profiles** (`OPERATING_PROFILES`, default `economy_hybrid`):
  a deterministic runtime for monitoring/scheduling, local models for routine
  management/implementation, external frontier models only for high-value
  decisions, **automatic paid API invocation disabled by default**, and
  local-only operation fully supported.
- **`BudgetStore`** — persists policy overrides (a **closed key set**,
  `OVERRIDE_KEYS`) and usage records (`add_usage`/`usage`/`total`, keyed by
  period `day`/`week`/`month` and source).
- **`BudgetTracker`** — owns a `copy.deepcopy` of the registry cost policy (the
  registry object is never mutated), keeps a base snapshot, and applies
  overrides **all-or-nothing**: parse every override → validate the merged
  candidate (including the `local_only` contradiction check) → reset to base →
  commit. A failed override leaves the previous policy intact.
- **`authorize_external(...)` is the single enforcement gate** for any external
  inference. It checks: profile authorization (default profile disables
  external inference), per-period budget limits (invocations, tokens, cost),
  and the escalation budget. Failures raise `ExternalInferenceDisabledError` /
  `BudgetExceededError` (both `ValueError` subclasses → `ERROR_INVALID_REQUEST`
  on the wire). **Unknown token usage under an active token budget is treated
  conservatively as a rejection** (no silent over-spend).
- **Usage recording** — `record_operator_usage` (external invocations, tokens
  where reported, cost where reported) and `record_unknown_usage` (usage that
  could not be measured is recorded as `usage_unknown`, never estimated —
  principle 12's honesty policy).

### 2.4 Model-selection routing (`src/agent_bridge/manager/routing.py`)

`ModelSelectionPolicy.select(RoutingRequest) -> TierSelection` is deterministic
and **fail-closed** (unknown work kinds or risk levels raise `ValueError`;
routing is never defaulted to a more expensive tier).

- **5 execution tiers**, ordered by cost: `deterministic` < `local_worker` <
  `local_manager` < `external_authorized` < `principal`.
- **7 work kinds**: `monitoring`, `implementation`, `management`,
  `architecture`, `critical_review`, `milestone_acceptance`, `escalation`.
- **3 risk levels**: `routine`, `elevated` (reserved for future deterministic
  signals), `high`.
- Selection rules: `monitoring` → `deterministic` (principle 1); principal work
  kinds (`architecture`, `critical_review`, `milestone_acceptance`,
  `escalation`), high risk, or ≥ 3 failed attempts → `principal` (a **manual
  packet decision**, never an automatic call); otherwise the lowest capable
  local tier (`local_worker` for implementation, else `local_manager`). If the
  capable tier exceeds the configured `max_automatic_tier` (default
  `local_manager`), the work is routed to the principal's manual packet queue —
  **never silently to a paid external model**.
- `RoutingRequest` has **no latency/timing field at all** — slowness can never
  influence a routing decision (principle 14). Quality signals (repeated
  failures, missing verification) may raise a tier, but only toward `principal`
  (manual review), never toward paid external inference.

### 2.5 Integration authorization (`src/agent_bridge/manager/integration_auth.py`)

`IntegrationAuthPolicy` implements a deterministic risk model and reviewer
policy, enforced by `DecisionApplier` for every integration directive:

- **Modes**: `manual`, `manager_routine` (default), `locked_down`.
- **Risk classification**: `high` when a task is flagged `high_risk` in its
  metadata or carries an open *critical* escalation; otherwise `routine`.
- **Rules**: a worker may **never approve its own implementation** solely on
  the basis of successful execution; `manual`/`locked_down` modes and high-risk
  integrations require an `operator` or `principal` reviewer; a `merged`
  directive requires an existing **approving review** (verification evidence)
  before it is applied.

### 2.6 Escalation workflow completion (`src/agent_bridge/manager/escalation.py`, `tasks.py`)

Phase 4D's prepare-only escalations are now resolvable end-to-end:

- `EscalationRequest` carries a `reason_class`; `EscalationTracker` computes
  fingerprint/severity/dedupe, exposes eligibility, and hooks into the budget
  (`check_escalation_budget`, `record_escalation_opened`).
- `TaskManager.escalate_task` / `resume_task` and
  `TaskStore.update_milestone_status` / `list_milestones` provide the task-layer
  operations the principal's `escalation_resolution` and
  `milestone_acceptance` actions map onto (resolution values: `proceed`,
  `redirect`, `cancel`; acceptance values: `accept`, `reject`).
- `DecisionApplier._apply_task_resolution` moves tasks between states
  deterministically (e.g. `ESCALATED → READY` on `redirect`).
- **No automatic task escalation** occurs inside decision application —
  escalation is always an explicit, reasoned action (principle 9).

### 2.7 Surfaces

- **MCP tools** (`server.py`, 6 new): `principal_pending`, `principal_export`,
  `principal_submit`, `principal_status`, `cost_status`, `cost_policy_set`.
- **Runtime operations** (`runtime/protocol.py`, 16 → 22): matching
  `OperationSpec`s with params/result models; handlers `model_validate` the
  service results (result models are contracts). `PROTOCOL_VERSION` stays 1; no
  new error codes were added — policy denials map to `ERROR_INVALID_REQUEST`.
- **Client** (`runtime/client.py`): 6 mirror methods. `principal_status`
  validates against its model but returns the raw payload (two shapes); other
  new methods return `model_dump(mode="json")`. `_KEYERROR_OPERATIONS` extended
  so `not_found` yields a plain `KeyError` instead of a mislabeled
  `JobNotFoundError`.
- **CLI** (`scripts/principal_cli.py`, new): subcommands `pending`, `export`,
  `submit`, `status`, `cost-status`, `cost-set`, `cost-clear`. Two backends —
  `--runtime-url`/`--token` (daemon) and `--db`/`--config` (direct) — with **no
  silent fallback**; direct mode prints a lease warning. Exit codes: `0`
  accepted, `1` error, `3` boundary rejection. Verified end-to-end in **both**
  modes against a live `RuntimeDaemon`.

### 2.8 Configuration (`src/agent_bridge/config.py`)

New `cost:` section (`CostBudgetConfig`, `CostPolicyConfig`) and
`integration_auth:` section on `BridgeConfig` (`BridgeConfig.cost`,
`.integration_auth_mode`), parsed with the existing fail-closed validators.
Example values live in `config/workers.yaml.example`.

### 2.9 Metrics (`src/agent_bridge/manager/metrics.py`)

New maintained counters: `principal.packets_generated`,
`principal.packets_exported`, `principal.responses_submitted`,
`principal.responses_accepted`, `principal.responses_rejected` (boundary
violations are included here),
`escalations.deduplicated`, `escalations.resolved`, `tasks.integrated`,
`milestones.accepted`. Derived counters read `integrations WHERE
status='merged'` and `milestones WHERE status='done'`. Per the established 4D
contract, `metrics.all()` reports only counters that were incremented or
derived — an absent counter means "never happened", not "untracked".

---

## 3. Cost-first orchestration — compliance mapping

The canonical **15 cost-first orchestration principles** are authoritative and
preserved in `docs/cost-first-orchestration.md`. Each principle is mapped below
to one of the five status categories defined there (§5), with supporting
references. **No compliance is claimed without evidence.**

Status vocabulary: **Implemented and verified** · **Partially implemented** ·
**Architecturally supported but not implemented** · **Deferred to a specific
future phase** · **Unsupported or requiring an architectural change**.

| # | Principle (abbreviated) | 4D status | 4E status |
| --- | --- | --- | --- |
| 1 | Deterministic ops run without LLM inference | Implemented and verified | Implemented and verified |
| 2 | Prefer local inference for reliable engineering work | Arch. supported, not implemented | **Implemented and verified** |
| 3 | External invocation optional, authorized, budget-controlled | Partially implemented | **Implemented and verified** |
| 4 | Fully operational without external model credentials/quotas | Implemented and verified | Implemented and verified |
| 5 | No automatic paid API consumption by default | Implemented and verified | Implemented and verified |
| 6 | Manager/principal invocations event-triggered, not polled | Implemented and verified | Implemented and verified |
| 7 | Batch decisions/completion events | Implemented and verified | Implemented and verified |
| 8 | Compact task-specific context, not full histories/transcripts | Implemented and verified | Implemented and verified |
| 9 | Prevent duplicate execution/retries/escalation | Implemented and verified | Implemented and verified |
| 10 | Interchangeable providers, configurable selection | Implemented and verified | Implemented and verified |
| 11 | Route to lowest-cost capable model | Deferred to future phase | **Implemented and verified** |
| 12 | Track invocations, tokens, cost, quota, duration, rework, output | Partially implemented | **Partially implemented** (see evidence) |
| 13 | Configurable spending limits / inference disablement | Partially implemented | **Implemented and verified** |
| 14 | Never escalate to a pricier model just because cheaper is slower | Deferred to future phase | **Implemented and verified** |
| 15 | Preserve quality/correctness/regression verification | Implemented and verified | Implemented and verified |

### 3.1 Evidence per principle

**1. Deterministic operations run without LLM inference — Implemented and
verified.** Principal packet rendering, fingerprinting, routing, risk
classification, budget enforcement, and escalation dedupe are all deterministic
Python. The hermetic simulation runs the entire principal loop (project init →
milestone plan → task execution → review → integration → escalation →
resolution → acceptance) with the stub adapter and **no model credentials of
any kind**. Evidence: `src/agent_bridge/manager/principal_packet.py`,
`routing.py`, `integration_auth.py`, `cost.py`;
`tests/test_phase4e_simulation.py` (2), `tests/test_principal_packet.py` (15).

**2. Prefer local inference — Implemented and verified** (upgraded from 4D's
"architecturally supported but not implemented"). `ModelSelectionPolicy.select`
maps every work kind to the **lowest capable local tier**; `external_authorized`
is never selected automatically, and work whose capable tier exceeds the
configured `max_automatic_tier` is routed to the principal's *manual* packet
queue rather than to any paid model. Evidence:
`src/agent_bridge/manager/routing.py` (`select`, `explain`);
`tests/test_model_routing.py` (29).

**3. External invocation optional, explicitly authorized, budget-controlled —
Implemented and verified** (upgraded from "partially implemented").
`BudgetTracker.authorize_external` is the **single gate** for any external
inference: it enforces profile authorization (the default `economy_hybrid`
profile disables external inference), per-period budget limits (invocations,
tokens, cost), and the escalation budget. Unknown token usage under an active
token budget is a conservative rejection. No automatic external caller exists
anywhere in the codebase. Evidence: `src/agent_bridge/manager/cost.py`
(`authorize_external`, `check_escalation_budget`);
`tests/test_cost_policy.py` (25).

**4. Fully operational without external model credentials/quotas — Implemented
and verified.** The entire 4E loop runs local-only; the simulation proves the
system completes a full project lifecycle with zero external usage recorded.
When external inference is disabled, `authorize_external` raises but every
local path is unaffected. Local-only operation is a first-class, fully
supported mode. Evidence: `tests/test_phase4e_simulation.py`
(`cost["usage"]` contains no `external.*` keys after the full loop);
`tests/test_cost_policy.py` (disablement paths).

**5. No automatic paid API consumption by default — Implemented and verified.**
The default profile (`economy_hybrid`) sets `external_inference_enabled=False`;
enabling it requires an explicit configuration change, and even then every call
must pass `authorize_external`. The principal interface is manual by design —
a human submits each decision. Evidence: `src/agent_bridge/config.py`
(defaults), `src/agent_bridge/manager/cost.py`;
`tests/test_config_phase4e.py` (21), `tests/test_cost_policy.py`.

**6. Manager and principal invocations triggered by meaningful events, not
periodic polling — Implemented and verified.** The manager dispatcher remains
event-triggered (4D). The principal path has **no polling loop at all**:
packets are exported on demand by the principal engineer (`principal_export`)
and responses are submitted explicitly (`principal_submit`). Evidence:
`src/agent_bridge/manager/principal_service.py`;
`tests/test_principal_workflow.py` (23).

**7. Batch related engineering decisions and completion events — Implemented
and verified.** Manager-side batching is inherited from 4D (one batched
`ManagerAdapter.invoke` per event window). Principal-side, each packet bundles
all context needed for a single decision, and escalation fingerprint dedupe
prevents redundant re-escalation of unchanged problems. Evidence:
`src/agent_bridge/manager/dispatcher.py` (4D), `escalation.py` (dedupe);
`tests/test_manager_simulation.py` (4D), `tests/test_escalation_4e.py` (17).

**8. Compact, task-specific context instead of full histories/transcripts —
Implemented and verified.** This is the core design of the principal packet:
context is bounded by `cost.max_context_bytes`; rendering **reports omissions**
when truncation occurs; fields are length-bounded; the fingerprint excludes
identity/timestamps so equivalent decisions dedupe. Evidence:
`src/agent_bridge/manager/principal_packet.py`, `principal_models.py` (bounds);
`tests/test_principal_packet.py`.

**9. Prevent duplicate execution, redundant investigations, unnecessary
retries, repeated escalation — Implemented and verified.** `principal_responses
.packet_id` is UNIQUE (exactly one response per packet); duplicate and stale
submissions are rejected with distinct reasons; escalation fingerprint dedupe
(`escalations.deduplicated` counter) prevents repeated escalation of unchanged
problems; resolution is idempotent; there is no automatic escalation inside
decision application. Evidence: `src/agent_bridge/storage.py` (v3),
`principal_service.py`, `escalation.py`; `tests/test_principal_workflow.py`,
`tests/test_escalation_4e.py`.

**10. Interchangeable model providers, configurable model selection without
architectural changes — Implemented and verified.** Work kinds and tiers are
closed-but-extensible tuples; `max_automatic_tier` is configuration-driven;
packets and responses carry **no vendor-specific fields** (provider-agnostic by
construction). Evidence: `src/agent_bridge/manager/routing.py`
(`WORK_KINDS`, `EXECUTION_TIERS`, `ModelSelectionPolicy`);
`tests/test_model_routing.py`.

**11. Route to the lowest-cost model capable of the task — Implemented and
verified.** `select` returns the lowest capable tier in the deterministic order
`deterministic` → `local_worker` → `local_manager`; it is fail-closed on unknown
inputs. Quality signals (≥ 3 failed attempts, missing verification) can raise a
tier, but only toward `principal` (manual review), never toward paid external
inference. *Note:* the tier ordering **is** the cost model — there is no dynamic
per-token price comparison, because no external price feed exists (and adding
one would violate the honesty policy); this is recorded as a known limitation
(§8). Evidence: `src/agent_bridge/manager/routing.py`;
`tests/test_model_routing.py`.

**12. Track invocations, tokens, cost, quota, duration, rework, verified output
— Partially implemented.** `cost_usage` records external invocations with
tokens and cost **where reported** (source-labelled); unmeasurable usage is
recorded as `usage_unknown`, never estimated. `bridge_metrics` tracks verified
engineering output: `tasks.integrated`, `milestones.accepted`,
`escalations.resolved`, plus the `principal.*` counters. **Not tracked:** local
execution duration and rework (deferred — they require worker-side instrumentation
outside this phase's scope). Evidence: `src/agent_bridge/manager/cost.py`
(`record_operator_usage`, `record_unknown_usage`), `metrics.py`;
`tests/test_cost_policy.py`.

**13. Configurable hard spending limits, escalation budgets, external
inference disablement — Implemented and verified** (upgraded from "partially
implemented"). `BudgetStore` persists per-period limits (`day`/`week`/`month`)
for invocations, tokens, and cost, plus escalation budgets; they are hard-
enforced at `authorize_external` and `check_escalation_budget`. External
inference is disableable per profile/config. Overrides use a **closed key set**
and are applied all-or-nothing against a base snapshot, so a malformed override
can never leave the tracker in a half-updated state. Evidence:
`src/agent_bridge/manager/cost.py` (`BudgetStore`, `BudgetTracker.apply_overrides`,
`OVERRIDE_KEYS`); `tests/test_cost_policy.py` (25).

**14. Never automatically escalate to a more expensive model solely because a
cheaper model is slower — Implemented and verified** (upgraded from "deferred").
`RoutingRequest` has **no latency or timing field at all** — slowness cannot
enter a routing decision, by construction. Tier escalation is driven only by
work kind, risk level, and quality signals, and the only path to paid external
inference is explicit budget authorization. Evidence:
`src/agent_bridge/manager/routing.py` (`RoutingRequest` docstring, `select`);
`tests/test_model_routing.py`.

**15. Preserve engineering quality, correctness, and regression verification —
Implemented and verified.** The 427-test baseline is preserved (existing tests
were *adapted* for schema v3 and the enlarged operation/tool surface, never
weakened). Integration requires an approving review and an authorized reviewer
— workers never self-approve. Milestone acceptance is a separate principal
decision. The simulation verifies the full loop end-to-end, including the
rejection path. Evidence: full suite (562 passed);
`src/agent_bridge/manager/integration_auth.py`;
`tests/test_phase4e_simulation.py`, `tests/test_principal_workflow.py`.

### 3.2 Summary and deferrals

13 of 15 principles are **implemented and verified** with evidence. Principle
12 remains **partially implemented** (duration/rework tracking deferred —
requires worker-side instrumentation). No principle is deferred *by* Phase 4E;
the two principles 4D deferred (2/11/14 routing-related) are now implemented.

---

## 4. Test evidence

### 4.1 New hermetic tests (135)

| File | Tests | Coverage |
| --- | --- | --- |
| `tests/test_principal_packet.py` | 15 | Packet rendering, bounds, omission reporting, fingerprinting |
| `tests/test_principal_workflow.py` | 23 | Export/submit, duplicate/stale/unknown rejections, action application, integration-auth enforcement |
| `tests/test_cost_policy.py` | 25 | Profiles, budgets, overrides (all-or-nothing), `authorize_external` gates, usage recording |
| `tests/test_model_routing.py` | 29 | Tier selection, fail-closed behaviour, no-latency guarantee, automatic ceiling |
| `tests/test_config_phase4e.py` | 21 | `cost:` and `integration_auth:` config parsing, defaults, validation |
| `tests/test_escalation_4e.py` | 17 | Reason classes, dedupe, eligibility, resolve/redirect/cancel, budget hooks |
| `tests/test_phase4e_simulation.py` | 2 | Full hermetic cost-first principal loop + rejection path |
| `tests/test_migration.py` | +2 | v3 tables on fresh DB; v2 → v3 migration with live rows (3 existing tests adapted) |
| `tests/test_mcp_daemon_mode.py` | +1 | Principal/cost tools over a live daemon (15 total) |

### 4.2 Adapted surfaces (baseline preserved)

- `tests/test_migration.py` — schema version 2 → 3 adaptations (existing tests
  adapted, not weakened).
- `tests/test_runtime_protocol.py` — `EXPECTED_OPERATIONS` extended 16 → 22
  (40 total).
- `tests/test_server.py` — Phase 4E tool-surface assertions (28 total).

### 4.3 Simulation

`tests/test_phase4e_simulation.py::test_cost_first_principal_loop` runs the
complete lifecycle against a real `BridgeService` + `ScriptedManagerAdapter`:
project-init packet → milestone plan → task creation → execution → review →
integration → critical escalation → resolution (redirect) → re-execution →
integration → milestone acceptance → cost verification. It asserts:

- every packet/response round-trips with the correct accept/reject semantics;
- the full loop completes with **zero external usage recorded** (no `external.*`
  keys in `cost_status()["usage"]`, `usage_unknown == 0`);
- the external budget was never touched (`remaining.invocations == 0` under a
  zero-invocation budget);
- telemetry counters (`principal.*`, `tasks.integrated`,
  `milestones.accepted`, `escalations.resolved`) are consistent.

The second test exercises the rejection path (a rejected milestone acceptance
leaves the milestone `active`, and the packet's response slot is consumed).

---

## 5. Contracts

### 5.1 Principal packet → response

- **Packet kinds** (closed set of 6): `project_init`, `milestone_plan`,
  `architecture_decision`, `escalation_resolution`, `critical_review`,
  `milestone_acceptance`.
- **Response actions** (closed set of 8): `milestone_plan`,
  `architecture_decision`, `escalation_resolution`, `review_verdict`,
  `integration_directive`, `corrective_action`, `verification_requirement`,
  `milestone_acceptance`.
- **Per-kind permitted actions** (`KIND_DEFAULT_ACTIONS`): a packet may narrow
  the set, never widen it. A response containing an action outside the packet's
  permitted set is rejected as a boundary violation (counted in
  `principal.responses_rejected`).
- **One response per packet** (`principal_responses.packet_id` UNIQUE). A
  rejected response consumes the packet's response slot; a corrected decision
  requires a fresh packet. Unknown-packet rejections persist no response row.
- **Fingerprint**: SHA-1 of canonical content JSON excluding identity/timestamps.

### 5.2 Runtime operations and MCP tools (16 → 22)

Six new operations, mirrored 1:1 as MCP tools and CLI subcommands:
`principal_pending`, `principal_export`, `principal_submit`, `principal_status`,
`cost_status`, `cost_policy_set`. Params are validated server-side; result
models are contracts (handlers `model_validate` service results). Policy
denials (`ExternalInferenceDisabledError`, `BudgetExceededError`,
`IntegrationAuthError`, `ValueError`) map to `ERROR_INVALID_REQUEST`;
`PROTOCOL_VERSION` stays 1 and no new error codes were added.

### 5.3 CLI (`scripts/principal_cli.py`)

Subcommands: `pending`, `export`, `submit`, `status`, `cost-status`,
`cost-set`, `cost-clear`. Backends: `--runtime-url`/`--token` (daemon) or
`--db`/`--config` (direct) — **no silent fallback**; direct mode warns about
the runtime lease. Exit codes: `0` accepted, `1` error, `3` boundary rejection.

---

## 6. What this phase deliberately did NOT do

- **No automatic external inference.** There is no code path that invokes a
  paid external model automatically; `authorize_external` is a gate, not a
  trigger.
- **No unattended git execution.** Integration directives are *recorded and
  authorized*, but no safe unattended git executor exists (see §8 blocker).
- **No production deployment.** Nothing was installed, no systemd unit was
  touched, no production database was migrated, no service was restarted.
- **No commits or pushes.** All work is uncommitted in the working tree.
- **No worker/inference/llama-swap/SSH changes.** Port 5807, orin-1/orin-2,
  ForgeCAD, and SceneForge are untouched.
- **No paid API invocation.** The simulation and all tests are hermetic.

---

## 7. Verification commands

```bash
.venv/bin/pytest                                   # 562 passed (hermetic; no real servers)
.venv/bin/pytest tests/test_phase4e_simulation.py  # cost-first principal loop
.venv/bin/pytest tests/test_principal_packet.py tests/test_principal_workflow.py
.venv/bin/pytest tests/test_cost_policy.py tests/test_model_routing.py
.venv/bin/pytest tests/test_config_phase4e.py tests/test_escalation_4e.py
```

The existing real-server E2E scripts (`scripts/e2e_opencode_real.py`,
`scripts/e2e_concurrent_real.py`) are unchanged and were not run in this phase
(they require the dedicated worker server and credentials; Phase 4E adds no
behaviour they cover).

---

## 8. Known limitations

- **No safe unattended git executor (Phase 4F blocker).** Integration
  directives are recorded, authorized, and reflected in state, but there is no
  executor that safely performs the actual git merge/unmerge unattended. Phase
  4F must either design a constrained git executor (allow-listed repos,
  review-gated, reversible) or keep integration explicitly manual. This is the
  primary deployment blocker for unattended hierarchical operation.
- **Cost model is tier ordering, not price.** There is no external price feed,
  so "lowest-cost capable" is expressed as the deterministic tier order
  (`deterministic` < `local_worker` < `local_manager` < `external_authorized` <
  `principal`). Dynamic per-token cost comparison is out of scope (honesty
  policy: no estimation without measurement).
- **Principle 12 partial.** Local execution duration and rework are not
  tracked; they require worker-side instrumentation outside this phase.
- **`elevated` risk level is reserved.** `classify_risk` currently produces
  only `routine`/`high`; `elevated` is reserved for future deterministic
  signals (e.g. scope violations from `files_changed` vs `authorized_files`).
- **Manager model quality is unverified.** As in 4D, the *protocol* is verified
  (bounded packets, validated decisions, deterministic application), not any
  model's judgment.

---

## 9. Phase 4F plan — deployment sequence and operator checkpoints

Phase 4E is complete and verified hermetically. Phase 4F is **deployment**, and
every step that touches a real server, credential, or database is a **manual
operator checkpoint** — nothing in 4F is automated.

1. **Review (no checkpoint needed).** Review the Phase 4E diff and this
   document. Confirm the production-unchanged claim (§10).
2. **Disposable rehearsal (checkpoint: operator runs).** Copy the production
   database to a disposable location, run the v3 migration there, and exercise
   `scripts/principal_cli.py` in direct mode against the copy. Verify the
   migration tests pass against the copy.
3. **Resolve the git-executor blocker (checkpoint: design decision).** Decide
   between (a) a constrained git executor (allow-listed repos, review-gated,
   reversible, dry-run by default) or (b) keeping integration explicitly manual.
   This decision gates unattended hierarchical operation.
4. **Install units (checkpoint: operator, manual).** Install the runtime and
   manager systemd units from the 4D templates (`deploy/`). **Not installed by
   4E.** Verify `systemctl --user status` for each.
5. **Configure (checkpoint: operator, manual).** Add the `cost:` and
   `integration_auth:` sections and the `manager:` registry section to
   `workers.yaml` (start from `config/workers.yaml.example`). Keep
   `external_inference_enabled=false` and the default `economy_hybrid` profile
   for the first trial.
6. **Live trial in a disposable repo (checkpoint: operator runs).** Run a full
   principal loop against the live daemon via `principal_cli.py`
   (`--runtime-url`/`--token`). Verify acceptance: packets render, responses
   apply, escalations resolve, milestones accept, and `cost_status` shows no
   unexpected external usage.
7. **External inference (checkpoint: operator + budget approval).** Only if the
   trial requires it: explicitly enable external inference in config, set a
   hard budget (`BudgetStore` overrides), and verify `authorize_external`
   enforcement before any real call. Default remains disabled.
8. **Report.** Record Phase 4F results (including any deviation from this
   plan) in `docs/phase-4f-results.md`, with the same per-principle compliance
   mapping.

---

## 10. Production-unchanged confirmation

As of this document:

- **No commits, no pushes, no merges.** All Phase 4E work is uncommitted in the
  working tree.
- **No systemd units installed or modified.** No service restarted.
- **No production database migrated.** Schema v3 exists only in test/disposable
  databases; the migration is additive and reversible-by-design.
- **No worker server, inference server, llama-swap, or SSH tunnel touched.**
  Port 5807's process is unchanged. orin-1/orin-2 untouched. ForgeCAD/SceneForge
  untouched.
- **No paid external API invoked.** All tests and the simulation are hermetic;
  `cost_status` after the simulation shows zero external usage.