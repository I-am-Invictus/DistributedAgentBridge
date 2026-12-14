# Phase 4C Results — Persistent Runtime Daemon and Thin MCP Clients

**Date:** 2026-12-13.
**Scope:** Phase 4C of `docs/phase-4a-hierarchical-orchestration.md` (§12
roadmap item 4C): a persistent orchestration runtime daemon that owns
scheduling, worker monitoring, recovery, and durable state independently of
any OpenCode/MCP session lifetime, plus a thin MCP client transport so MCP
servers can run against the daemon without owning any orchestration.
**Status:** implemented; full suite green (**359 tests**: 252 baseline +
96 new hermetic + 11 new process-level integration). Live E2E
(`scripts/e2e_daemon_real.py`) is **prepared but not executed** (it requires
the dedicated worker server and live inference — see §7). No commits, no
pushes, no service restarts, no production MCP configuration change, no
production database migration, no deployment installed.

Every claim below traces to source, a test, or a command output captured in
this repository. Nothing is estimated.

---

## 1. Executive summary

- **Orchestration now outlives MCP sessions.** A new `RuntimeDaemon`
  (`src/agent_bridge/runtime/`) is a long-lived process that wraps the
  existing `BridgeService` — there is **no second implementation** of the job
  or task lifecycle. It owns the SQLite store, scheduler, worker watchers,
  and startup recovery, and serves them over a loopback HTTP control API.
- **MCP servers become thin clients.** `create_server()` now accepts either
  the in-process `BridgeService` (legacy mode) or a `DaemonClient` (daemon
  mode). Tool names, input schemas, output contracts, and error behavior are
  **byte-identical** in both modes
  (`tests/test_mcp_daemon_mode.py::test_tool_surface_identical_to_legacy`).
  In daemon mode the MCP process owns no scheduler, no watchers, and no
  recovery.
- **Client termination never cancels jobs.** The core Phase 4C guarantee,
  verified at process level: a job started through a daemon-mode MCP server
  keeps running — and completes — after the MCP server process is gone
  (`tests/integration/test_mcp_stdio_daemon.py::test_mcp_client_exit_does_not_cancel_jobs`).
- **Exclusive, fail-closed ownership.** The lease gains an explicit `role`
  (`bridge` | `daemon`) and is claimed under a cross-process `flock`. A
  second daemon refuses to start against a live owner; a legacy in-process
  service that finds a live daemon lease becomes a read-only peer that
  refuses every dispatching operation; ownership loss fences the loser.
  There is **no automatic mode detection and no silent fallback** — a
  fallback could create a competing scheduler.
- **Non-destructive restart preserved.** Daemon crash + restart reattaches to
  surviving OpenCode sessions and collects their results; nothing is aborted
  merely because the runtime restarted
  (`tests/integration/test_restart_recovery_process.py`).
- **No new dependencies.** The HTTP transport is a hand-rolled asyncio
  server (the project has no FastAPI/Starlette dependency); the client uses
  the already-present `httpx2`.

---

## 2. What was built

### 2.1 Runtime package (`src/agent_bridge/runtime/`)

| Module | Responsibility |
| --- | --- |
| `protocol.py` | Versioned JSON wire contract: `PROTOCOL_VERSION = 1`, per-operation pydantic params models (`extra="forbid"`), a closed error taxonomy with a stable HTTP status map (`HTTP_STATUS_BY_ERROR_CODE`), the 14-operation registry mirroring the MCP tool surface 1:1, and domain-exception → error-code mapping (`map_operation_exception`). |
| `transport.py` | `RuntimeHttpServer`: a hand-rolled asyncio HTTP/1.1 server (keep-alive, `Content-Length` only, chunked rejected), bearer-token auth on **every** endpoint including `/health`, request-size and per-request timeouts, readiness gating, and server-side error mapping that never leaks stack traces. |
| `daemon.py` | `RuntimeDaemon`: the eight-step startup sequence (config → migration → **ownership claim** → adapters → recovery → task repair → dispatch → readiness), graceful shutdown, and an ownership-loss fence that stops serving and signals exit. |
| `client.py` | `DaemonClient`: a `BridgeService`-shaped HTTP client. Translates runtime error codes back into the domain exceptions the MCP handlers already understand (`not_found` → `JobNotFoundError`/`KeyError`, `ownership_lost` → `OwnershipLostError`, transport failures → `RuntimeUnavailableError`). |
| `__main__.py` | `agent-bridge-runtime` CLI: fail-closed token requirement, signal handling (SIGTERM/SIGINT → graceful shutdown, exit 0; startup failure or fenced ownership → exit 1). |

### 2.2 Ownership model (`src/agent_bridge/service.py`)

The existing lease machinery was extended, not replaced:

- **Lease role.** `_write_lease` records `"role": "daemon" | "bridge"`.
- **Split startup.** `startup()` (unchanged external behavior) is decomposed
  into `claim_ownership()` (step 3, starts the heartbeat task) and
  `run_startup_recovery()` (steps 5–7), so the daemon can publish its health
  endpoint between ownership and recovery.
- **Exclusive daemon claim.** A `daemon`-role service treats **any** live,
  non-stale lease — any role, any pid, even one written by the same process —
  as a startup conflict (`OwnershipConflictError`). The same-process lease
  sharing rule (decision D3) is preserved **only** between equal-role
  in-process bridge services.
- **Read-only peers.** An in-process `bridge` service that finds a live
  `daemon` lease sets `daemon_owned` and `_read_only_peer`: `start_job` and
  `submit_task` raise `OwnershipLostError`, and `_sweep` never dispatches.
- **Fencing.** `_mark_ownership_lost` invokes an `on_ownership_lost`
  callback (the daemon uses it to stop serving and exit non-zero); every
  dispatch point re-checks the lease, so a taken-over owner stops immediately.
- **`OwnershipLostError`** is a distinct `ValueError` subclass so it maps to
  `503 ownership_lost` (not `400 invalid_request`) on the wire.

### 2.3 MCP server and entry point

- `server.py`: handlers normalize sync (service) and async (client)
  operations via `_resolve`; every handler that previously caught only a
  domain error now also catches `RuntimeUnavailableError` so runtime
  unavailability surfaces as a clean `ToolError`. **Tool names, schemas, and
  descriptions are unchanged.**
- `__main__.py`: explicit `--mode legacy|daemon` (env
  `AGENT_BRIDGE_RUNTIME_MODE`), `--runtime-url` (env
  `AGENT_BRIDGE_RUNTIME_URL`), token from `AGENT_BRIDGE_RUNTIME_TOKEN`.
  Daemon mode **fails closed** at startup if the URL or token is missing —
  there is no silent in-process fallback.
- `pyproject.toml`: new console script `agent-bridge-runtime`.

---

## 3. Cost-first orchestration — compliance mapping

The canonical **15 cost-first orchestration principles** are authoritative and
preserved in `docs/cost-first-orchestration.md`. Each principle is mapped
below to one of the five status categories defined there, with supporting
references. **No compliance is claimed without evidence.** Phase 4C's scope is
the deterministic runtime and its thin clients; manager/principal-layer
functionality (Phase 4D/4E) is explicitly out of scope and is recorded as
supported-but-not-implemented or deferred where applicable.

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
| 6 | Manager invocations event-triggered, not polled | Architecturally supported but not implemented |
| 7 | Batch decisions/completion events | Partially implemented |
| 8 | Compact task-specific context, not full histories/transcripts | Implemented and verified |
| 9 | Prevent duplicate execution/retries/escalation | Partially implemented |
| 10 | Interchangeable providers, configurable selection | Implemented and verified |
| 11 | Route to lowest-cost capable model | Deferred to a specific future phase |
| 12 | Track invocations, tokens, cost, quota, duration, rework, output | Partially implemented |
| 13 | Configurable spending limits / inference disablement | Deferred to a specific future phase |
| 14 | Never escalate to pricier model just because cheaper is slower | Deferred to a specific future phase |
| 15 | Preserve quality/correctness/regression verification | Implemented and verified |

### 3.1 Evidence per principle

**1. Deterministic operations run without LLM inference — Implemented and
verified.** The runtime registry contains exactly 14 orchestration operations
(`src/agent_bridge/runtime/protocol.py`, `OPERATIONS`); none proxies inference
or executes a shell. The daemon performs scheduling, state transitions, event
reads, and recovery deterministically. Evidence: the full hermetic suite
(359 tests) runs with **no model credentials of any kind**
(`.venv/bin/pytest`), and `tests/test_runtime_protocol.py::test_registry_mirrors_mcp_tool_surface`
pins the operation surface.

**2. Prefer local inference — Architecturally supported but not implemented.**
The worker registry already carries per-worker `model` and `inference_group`
(`config/workers.yaml`) and the core is model-agnostic, so a local-first
preference is expressible without architectural change. No routing/preference
*behavior* exists yet; it belongs to the Phase 4D/4E manager. Evidence:
`config/workers.yaml` (model fields), `docs/architecture.md` §1.

**3. External invocation optional, authorized, budget-controlled — Partially
implemented.** Optional + authorized: the runtime adds **zero** model
invocations, and worker backends require explicitly configured credentials
(`config/workers.yaml` `*_env` references; `scripts/run-bridge.sh` sources a
private env file). Budget-controlled: **no budget mechanism exists** (Phase
4D/4E). Evidence: `src/agent_bridge/runtime/protocol.py` (no inference
endpoint), `scripts/run-bridge.sh`.

**4. Fully operational without external model credentials/quotas —
Implemented and verified (orchestration layer).** The runtime daemon and MCP
servers operate with no model credentials, subscriptions, quotas, or API
access. Evidence: all 359 hermetic + integration tests pass without any
inference endpoint (mock adapter and `tests/fake_opencode.py`); the daemon's
`/health` and every RPC succeed credential-free
(`tests/integration/test_daemon_process.py`). *Scope note:* worker **execution**
still requires its configured backend; the principle is satisfied for the
orchestration runtime built in this phase.

**5. No automatic paid API consumption by default — Implemented and verified
(orchestration layer).** The runtime has no code path that invokes a paid API;
there is nothing to disable. Evidence: `src/agent_bridge/runtime/` contains no
inference, HTTP-to-model, or shell endpoint (registry in `protocol.py`);
`tests/test_runtime_protocol.py` asserts the closed operation surface.

**6. Manager invocations event-triggered, not polled — Architecturally
supported but not implemented.** The infrastructure a manager needs exists: an
append-only event log with cursor deltas (`worker_events`) and event-driven
dispatch (`_trigger_sweep` on worker availability, decision D4,
`src/agent_bridge/service.py`). No manager/principal component exists yet
(Phase 4D/4E). Evidence: `worker_events` in `protocol.py`/`server.py`,
`_trigger_sweep` in `service.py`.

**7. Batch decisions/completion events — Partially implemented.** Data-level
batching exists and is verified: `worker_status_many` (one call replaces N
polls) and `worker_events` (cursor-based deltas). Manager-level *decision*
batching is Phase 4D/4E. Evidence: `tests/test_runtime_client.py::test_operations_round_trip`,
`tests/test_mcp_daemon_mode.py::test_worker_tools_over_stdio`.

**8. Compact task-specific context — Implemented and verified.** The wire
protocol moves compact pydantic result models only; raw logs, transcripts, and
full histories are never inlined into status/RPC responses (convention from
Phases 1–4B, preserved). Evidence: `src/agent_bridge/runtime/protocol.py`
(result models), `AGENTS.md` ("Keep MCP responses compact; raw logs stay in
the store").

**9. Prevent duplicate execution/retries/escalation — Partially implemented.**
Duplicate *dispatch* is prevented by exclusive ownership: a read-only peer
never sweeps (`_sweep` early-return on `_read_only_peer`), a second daemon
refuses to start, task claims are atomic (optimistic-concurrency
`TaskConflictError`), and recovery retries are bounded
(`recovery_max_attempts`, default 3). Redundant *investigations* and *repeated
escalation* are manager concerns (Phase 4D/4E). Evidence:
`tests/test_ownership_runtime.py`, `src/agent_bridge/taskstore.py` (atomic
claim), `src/agent_bridge/service.py` (`_sweep`, recovery budget).

**10. Interchangeable providers, configurable selection — Implemented and
verified.** Pre-existing and preserved by Phase 4C: `config/workers.yaml` is
the single place model/endpoint metadata enters; core modules are
model-agnostic; adapters are pluggable. The daemon/client surface does not
hardcode any provider. Evidence: `AGENTS.md` §Conventions,
`docs/architecture.md` §1, `tests/test_config.py`,
`tests/test_verify_config.py`.

**11. Lowest-cost capable model routing — Deferred to a specific future
phase.** Routing policy is Phase 4D/4E manager functionality; not built in
4C. (The registry's `model`/`inference_group` fields are the hook it will use.)

**12. Track invocations/tokens/cost/quota/duration/rework/output — Partially
implemented.** Token telemetry and local duration exist: worker-side token
counters (input/output/reasoning/cache) and `duration_seconds` in job results.
Estimated cost, quota consumption, rework, and verified-output metrics do
**not** exist (Phase 4D/4E `bridge_metrics`). Evidence:
`src/agent_bridge/models.py` (telemetry fields),
`tests/test_result_telemetry.py`.

**13. Configurable spending limits / inference disablement — Deferred to a
specific future phase.** No spending/escalation budget or inference-disable
switch exists. (The runtime being inference-free already satisfies the
strongest form of "external inference disablement" at the orchestration
layer, but a configurable control surface is future work.)

**14. Never escalate to a pricier model because a cheaper one is slower —
Deferred to a specific future phase.** Escalation policy is Phase 4D/4E; not
built in 4C. Phase 4C introduces no escalation behavior at all.

**15. Preserve quality/correctness/regression verification — Implemented and
verified.** Phase 4C introduces no cost-saving measure that trades away
correctness: the full regression suite is preserved and expanded (252 → 359
tests, all green); recovery is non-destructive (work is reattached/collected,
never aborted on restart); ownership prevents duplicate dispatch. Evidence:
`.venv/bin/pytest` (359 passed),
`tests/integration/test_restart_recovery_process.py`,
`tests/integration/test_mcp_stdio_daemon.py::test_mcp_client_exit_does_not_cancel_jobs`.

### 3.2 Summary and deferrals

- **Implemented and verified (6):** principles 1, 4, 5, 8, 10, 15.
- **Partially implemented (4):** principles 3, 7, 9, 12 — the implemented
  portions are the inference-free runtime, data-level batching, ownership-based
  duplicate-dispatch prevention, and token/duration telemetry.
- **Architecturally supported but not implemented (2):** principles 2, 6 —
  expressible via the worker registry and event log; behavior is Phase 4D/4E.
- **Deferred to a specific future phase (3):** principles 11, 13, 14 — model
  routing, spending limits, and escalation policy are Phase 4D/4E manager
  functionality, explicitly out of Phase 4C scope.
- **Unsupported or requiring an architectural change (0):** none.

Also deferred (not principle mappings, but Phase 4A 4C roadmap items outside
this brief): `worker_events` cursor/ack **endpoints** (the store supports
monotonic consumer acknowledgements; the ack RPC surface is Phase 4D), and
deadlines / idle detection / `bridge_metrics`.

---

## 4. Reconciliation with Phase 4B

Phase 4B documented five deviations from the original plan; Phase 4C preserves
all of them and reconciles the roadmap:

| Phase 4B deviation | Phase 4C treatment |
| --- | --- |
| Task/project MCP tools beyond the original 5 | Preserved; mirrored 1:1 in the runtime registry (`project_create`, `task_create`, `task_list`, `task_get`, `task_submit`, `task_cancel`). |
| Extended event kinds | Preserved; the event log is unchanged and served via `worker_events`. |
| `worker_await` 25 s server-side cap | Preserved; the daemon enforces it, and the client timeout budget (28 s) is derived from it. |
| Recovery defaults (3 attempts / 60 s) | Preserved; exposed as daemon CLI options (`--recovery-max-attempts`, `--recovery-retry-interval-seconds`). |
| `_on_finish` repair | Preserved; task repair runs inside `run_startup_recovery`. |

The Phase 4A §16.2 "auto-detect runtime mode" idea was **deliberately
deviated from**: Phase 4C uses explicit, fail-closed mode selection instead
(§2.3), because auto-detection could create a competing scheduler.

---

## 5. Test evidence

Full suite: **359 passed** (`.venv/bin/pytest`, ~65 s).

### 5.1 New hermetic tests (96)

| File | Tests | Covers |
| --- | --- | --- |
| `tests/test_runtime_protocol.py` | 40 | Registry mirrors the 14 MCP tools; strict params validation; closed error taxonomy + HTTP status map; exception → code mapping (incl. `OwnershipLostError` before `ValueError`, safe generic internal error). |
| `tests/test_runtime_transport.py` | 25 | Auth on every endpoint; health/ready; RPC envelope; unknown op/version/params; malformed/empty/oversized body; chunked rejected; method not allowed; keep-alive; 504 timeout; 503 ownership-lost; 500 never leaks details. |
| `tests/test_runtime_daemon.py` | 6 | Lifecycle + job over transport; lease records `daemon` role; second daemon fails closed; ownership-lost fences and stops serving; idempotent stop; unauthenticated refusal. |
| `tests/test_runtime_client.py` | 10 | Constructor validation; health probe never raises; full operation round-trip; task lifecycle; `not_found` → `JobNotFoundError`/`KeyError`; unreachable daemon → `RuntimeUnavailableError`; protocol mismatch; client shutdown does not cancel jobs. |
| `tests/test_mcp_daemon_mode.py` | 12 | Tool surface identical to legacy; worker/task tools over the daemon; unknown job/task → `ToolError`; runtime unavailability explicit (not fabricated); no in-process fallback; CLI mode resolution + fail-closed validation. |
| `tests/test_ownership_runtime.py` | 3 | Legacy service becomes a read-only peer (refuses dispatch, never sweeps); peer shutdown preserves the daemon lease; fenced owner stops dispatching. |

### 5.2 New process-level integration tests (11)

Isolated: disposable DB, worker config, and loopback port per test under
`tmp_path`; no production resource touched.

| File | Tests | Covers |
| --- | --- | --- |
| `tests/integration/test_daemon_process.py` | 6 | Daemon subprocess starts ready and serves RPC; runs a full job; SIGTERM exits 0 and releases the lease; second daemon refuses to start (exit ≠ 0, conflict logged); daemon without a token fails closed; lease records the daemon role + pid. |
| `tests/integration/test_mcp_stdio_daemon.py` | 4 | Tools work end-to-end over real MCP stdio; runtime unavailability is explicit over stdio; **MCP client exit does not cancel jobs**; daemon crash + restart restores tools. |
| `tests/integration/test_restart_recovery_process.py` | 1 | Daemon SIGKILLed mid-job against a fake OpenCode server; restart reattaches to the surviving session and the job reaches COMPLETED — never aborted, session never aborted. |

### 5.3 Baseline preserved

All 252 pre-existing tests still pass, including the lease, pool, recovery,
and MCP server suites. The production database (`data/agent_bridge.db`) was
not written by any test or script (its mtime predates this session; the
`.lease` file is refreshed only by the pre-existing live bridge process
pid 33535, which started before this work).

---

## 6. Deployment artifacts (templates — nothing installed)

| Artifact | Purpose |
| --- | --- |
| `config/runtime.example.env` | Env template: `AGENT_BRIDGE_RUNTIME_TOKEN` (required), host, port. |
| `scripts/run-runtime.sh` | Launch the daemon (sources a private env file, like `run-bridge.sh`). |
| `scripts/run-bridge-daemon-mode.sh` | Launch the MCP server in daemon-backed mode. |
| `scripts/runtime-health.sh` | Health + readiness check against the running daemon. |
| `deploy/agent-bridge-runtime.service` | systemd **user** unit template (Restart=on-failure, SIGTERM graceful, loopback hardening). |
| `docs/runtime-daemon.md` | Deployment, ownership, lifecycle, rollback, and control-API documentation. |

No systemd unit is installed, no service is started, no port is opened in
production, and no MCP client configuration is changed. Rollback is a
configuration change (point clients at `scripts/run-bridge.sh`, stop the
daemon); the schema is unchanged by Phase 4C, so either mode reads the same
store.

---

## 7. What this phase deliberately did NOT do

- **No live E2E executed.** `scripts/e2e_daemon_real.py` is prepared
  (success / client-detach / crash-recovery scenarios against the dedicated
  worker server and Qwen4 inference, all in disposable `/tmp` resources) but
  was **not run** — it requires the dedicated worker server
  (`agent-bridge-opencode-worker`) and credentials at
  `~/.config/agent-bridge/bridge.env`, per the same preconditions as
  `scripts/e2e_opencode_real.py`.
- **No deployment.** See §6.
- **No Phase 4D/4E functionality.** The manager/orchestration layer above the
  runtime is out of scope.
- **No production database migration.** Phase 4C is additive code; the schema
  and data are untouched.
- **No commits, no pushes, no service restarts.**

---

## 8. Verification commands

```bash
# Full hermetic + integration suite (no real servers, no production resources)
.venv/bin/pytest                                        # 359 passed

# New runtime tests only
.venv/bin/pytest tests/test_runtime_protocol.py \
               tests/test_runtime_transport.py \
               tests/test_runtime_daemon.py \
               tests/test_runtime_client.py \
               tests/test_mcp_daemon_mode.py \
               tests/test_ownership_runtime.py         # 96 passed

# Process-level integration only
.venv/bin/pytest tests/integration                     # 11 passed

# Fail-closed CLI checks (exit 1)
AGENT_BRIDGE_RUNTIME_TOKEN= .venv/bin/agent-bridge-runtime --db /tmp/x.db --config /tmp/nope.yaml
.venv/bin/agent-bridge --mode daemon

# Live daemon E2E — PREPARED, NOT RUN (requires worker server + credentials)
.venv/bin/python scripts/e2e_daemon_real.py --help
```

---

## 9. Known limitations

- **Loopback trust model.** The control API authenticates with a single
  bearer token on loopback and assumes a local-only deployment. Non-loopback
  binding is possible but warned; there is no per-client identity, mTLS, or
  fine-grained authorization. A leaked token grants full orchestration
  control on that host.
- **Single-owner, single-host runtime.** Ownership is one daemon per database
  on one host (lease + `flock`). There is no distributed/HA runtime, no
  leader election across machines, and no read-replica serving path.
- **No automatic mode detection or fallback (by design).** If the daemon is
  down, daemon-mode MCP tools fail closed with an explicit error; they do not
  silently run in-process. This is intentional (a fallback could create a
  competing scheduler) but means the daemon is a hard dependency in daemon
  mode.
- **Live inference path unverified in this phase.** The daemon-backed
  execution path against the real OpenCode worker server and Qwen4 inference
  has **not** been exercised end-to-end (§7); only the fake-server and mock
  paths are tested here.
- **No spending/budget control surface.** Consistent with principle 13 being
  deferred, there is no hard spending limit, escalation budget, or inference
  disable switch yet; cost control currently relies on the runtime being
  inference-free and on worker-registry configuration.
- **Process-level tests are timing-based.** The integration tests use bounded
  polls and generous timeouts; under extreme machine load they could be
  flaky, though they are isolated and fast (~24 s for all 11).

## 10. Recommended next steps

1. **Run the live daemon E2E** (`scripts/e2e_daemon_real.py`) in a maintenance
   window against the dedicated worker server, to verify the success,
   client-detach, and crash-recovery scenarios with real inference. This is
   the main outstanding validation for Phase 4C.
2. **Review and (optionally) deploy** the runtime daemon using the templates
   in §6 — install the env file, the systemd user unit, and point an MCP
   client at `scripts/run-bridge-daemon-mode.sh`. Deployment is deliberately
   left to the operator.
3. **Phase 4D/4E:** build the manager/principal layer on top of the runtime,
   consuming the event log (with the deferred ack endpoints), and implement
   the cost-first principles that are currently supported-but-not-implemented
   or deferred (2, 3 budget control, 6, 7 decision batching, 9 investigation
   dedup, 11 routing, 12 metrics, 13 limits, 14 escalation policy).
4. **Consult `docs/cost-first-orchestration.md` in every phase** and report
   per-principle compliance with evidence, as required by §4 of that document.