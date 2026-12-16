# V2 Assignment R2 — OpenCode execution adapter

Status: implemented on `feature/v2-r2-opencode-adapter`. This adapter is a
transport contract for R3. It is not a scheduler, lifecycle manager, retry
policy, or activation-eligibility decision-maker.

## Interface

Implementation: `src/agent_bridge/adapters/v2_opencode.py`.

`EndpointConfig` is server-owned configuration. Its URL, pinned model,
credential environment variable names, and optional OpenCode agent are loaded
by the runtime; they are not accepted from model output. `ExecutionBinding` is
immutable and contains:

- `principal_id` and `role`
- authorized `endpoint_key` and pinned `model`
- authorized `working_directory`
- role capabilities and bounded `context_budget`
- authorized role agent

`V2OpenCodeAdapter.bind()` rejects unknown endpoint keys, model changes, and
missing role capabilities. Credentials are read only at request time from the
configured environment variables. They are never included in bindings,
metadata, results, or diagnostics.

The operations are:

| Operation | Behavior |
|---|---|
| `bind(...)` | Build a server-authorized binding; deterministic, no HTTP. |
| `create_session(binding)` | `POST /session?directory=...`; returns the exact session ID. Does not prompt. |
| `deliver(handle, instruction)` | One and only one `prompt_async` request for that session. A timeout/rejection is ambiguous and is never retried. |
| `observe(handle)` | One bounded `GET /session/{id}/message`; no inference. |
| `observe_until_terminal(handle)` | Message-log polling with bounded overall time and capped backoff. |
| `retrieve_result(handle)` | Alias for one authoritative observation; no inference. |
| `cancel(handle)` | Sends one abort request, then observes the same session for confirmation. |
| `observe_existing(binding, session_id)` | Reattaches a persisted session after restart without sending a prompt. |

## Evidence and states

Completion is derived from message records, not `/session/status`, HTTP 204,
session creation, empty assistant placeholders, reasoning-only parts, quiet
periods, or model assertions. A successful terminal result requires a
completed assistant message with text. A completed assistant error is a
terminal failure; `MessageAbortedError` is confirmed cancellation. Missing or
temporarily unavailable messages produce `observation_unavailable`, not a
confirmed inference failure.

The adapter exposes these states: `session_created`,
`instruction_accepted`, `execution_pending`, `execution_in_progress`,
`succeeded`, `failed`, `cancellation_requested`, `cancelled`,
`delivery_ambiguous`, `observation_unavailable`, `observation_timeout`, and
`cancellation_uncertain`. Results are bounded to 6000 characters and
diagnostics to 1200 characters. Upstream error names/messages are preserved
within that limit.

Usage includes configured model, observed provider/model when present, and
input/output/reasoning tokens when OpenCode supplies them. Missing usage stays
`None`; the adapter never invents tokens or cost.

## R3 ordering and restart obligations

For each activation R3 must:

1. Construct the exact bounded instruction and digest it.
2. Claim the R1 activation slot.
3. Call `create_session`; persist the exact returned session ID.
4. Call R1 `mark_sending(activation_id, session_id=...)` and commit that send intention.
5. Call `deliver()` exactly once.
6. Reconcile from `observe()`/`observe_until_terminal()` and apply only the matching R1 outcome after its ownership, revision, suspension, and lease rechecks.

If control is lost before a delivery response, leave the activation
`sending` or mark it `ambiguous`. Do not call `deliver()` again. After a
restart, call `observe_existing()` for each persisted session and inspect its
message log; a stale or ambiguous activation requires explicit observation or
authorized retirement. Never create a replacement session automatically and
never revive `superseded` slots. A timeout is not a failed inference.

Cancellation acknowledgement is not proof that execution stopped. Only the
same session's completed `MessageAbortedError` confirms cancellation;
otherwise R3 receives `cancellation_uncertain` and retains the unresolved
activation for reconciliation.

Timeouts are independent: HTTP request timeout (`timeout`, default 30s),
bounded observation budget (`observation_timeout`, default 900s), capped poll
backoff, and cancellation confirmation budget (`cancellation_timeout`, default
30s). The observation budget exceeds R0's measured 41.41-second cold model
load. No timeout path retries inference.

## Verification

Hermetic tests use deterministic fake OpenCode HTTP responses and cover:

- exact session identity before delivery, directory/model/agent binding, and Basic authentication
- 204 acknowledgement, placeholder/reasoning handling, terminal text and upstream errors
- unavailable observation, bounded timeout, cold-start-compatible waits, and no prompt replay
- cancellation acknowledgement versus confirmed cancellation
- restart observation by persisted session ID and bounded result/diagnostic output

Command and result:

```text
PYTHONPATH=src /home/nmc220/code/DistributedAgentBridge/.venv/bin/python -m pytest -o addopts='' -q tests/test_v2_opencode_adapter.py
10 passed
```

The fresh bounded R2 live probes used disposable `/tmp/opencode/r2-probe-chief`
working directories and no-tool prompts. They used credentials loaded from the
operator-owned serve environment files; no credential value was printed.

| Endpoint | Session | Delivery | Terminal state | Elapsed | Configured / observed model | Marker |
|---|---|---|---|---:|---|---|
| Chief `127.0.0.1:4100` | `ses_d7f893049ffeTWAx4ukhZEeH3r` | `instruction_accepted` | `succeeded` | 57.4s | `thor2/qwen4-35b-a3b` / `thor2/qwen4-35b-a3b` | `R2_CONNECTED_CHIEF` |
| Worker A `127.0.0.1:4098` | `ses_d7f88216cffepjEiZ4XbfBffj2` | `instruction_accepted` | `succeeded` | 17.2s | `thor2/qwen4-35b-a3b` / `thor2/qwen4-35b-a3b` | `R2_CONNECTED_WORKER_A` |

No repository was accessed by the prompts, and no shared service, model, or
configuration was changed. Worker B was not probed because its configured
service was inactive during verification.

## Cost-first compliance

| Principle | R2 status and evidence |
|---|---|
| 1 | Implemented and verified: binding, session creation, observation, and cancellation are deterministic transport operations; observation never invokes inference. |
| 2 | Implemented and verified: endpoint/model are configured local bindings; R0 evidence records local Qwen4 probes. |
| 3 | Architecturally supported but not implemented: no external endpoint is accepted by this adapter. |
| 4 | Implemented and verified: no external credentials or paid service is required by hermetic operation. |
| 5 | Implemented and verified: no paid fallback exists. |
| 6 | Deferred to R3: this adapter does not schedule or trigger activations. |
| 7 | Deferred to R3: batching is outside transport scope. |
| 8 | Implemented and verified: context budget and bounded result/message retrieval are enforced and tested. |
| 9 | Implemented and verified: one delivery per session, no automatic resend, exact-session restart observation, and tests for duplicate prevention. |
| 10 | Implemented and verified: endpoint/model are opaque configuration bindings; transport has no provider-specific inference client. |
| 11 | Deferred to future routing: the adapter does not select a cheaper or more expensive model. |
| 12 | Partially implemented: configured/observed model and supplied token usage are captured; cost and verified-output linkage remain later runtime work. |
| 13 | Partially implemented: finite observation/context bounds exist; activation and spending budgets belong to R1/R3/R4. |
| 14 | Implemented and verified: no timeout-based escalation or model fallback exists. |
| 15 | Implemented and verified: deterministic fake-server regression coverage and bounded evidence classification are included. |

Role isolation remains a deployment prerequisite. The adapter sends only the
role agent and capabilities authorized by runtime configuration; shared
OpenCode endpoints cannot by themselves prove OS-level isolation. No
production credentials, shared configuration, or inference service was
modified by R2.
