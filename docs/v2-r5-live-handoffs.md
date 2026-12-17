# V2 R5 Live Handoffs

## Status

R5 adds `EngineeringHandoffCoordinator` in
`src/agent_bridge/organization_live_handoff.py`. It is a deterministic
consumer of the existing V2 event log. It does not create a lifecycle, call a
model, or replace `ActivationCoordinator`.

The integrated starting revision for this branch is `abf8ab1`. The repository
does not contain the assignment-listed `v2-local-continuation.md`,
`milestone-v2-implementation-handoff.md`, or R1-R3 result documents; the
integrated source and tests are therefore the authoritative baseline for this
branch.

## Handoff Processing

Lifecycle mutations remain authoritative in `organization.py`. They commit
responsibilities, submissions, reviews, packages, integration intents, and
verification evidence in the same transaction as their `v2.*` events.

The handoff coordinator reads events after the durable cursor
`v2.engineering_handoffs`. For `v2.responsibility.assigned`, it resolves the
authenticated sender and configured receiving principal, then calls the
existing `send_communication` mutation. The communication key is
`v2.engineering_handoffs:<event id>` and its request id is `handoff:<event id>`.
Both are stable across restart. A failure before cursor acknowledgement is
safe to replay because the existing communication uniqueness constraint
returns the original record.

Automatic processing is:

1. A committed responsibility assignment is observed.
2. A bounded event-derived communication is created when the recipient has a
   configured live binding.
3. The existing `ActivationCoordinator` is woken after commit.
4. Its normal responsibility scan creates the activation using the exact
   responsibility revision.

Unconfigured principals remain assigned and visible; no undeliverable
communication is fabricated for them.

## Sequential Chief Actions

The R4 one-action receipt remains immutable and is still identified as
`<activation_id>:0`. After an applied Chief `create_milestone` action, the
coordinator can schedule one deterministic continuation for the explicit
`planned -> ready` decision. After `ready`, it can schedule the explicit
`ready -> planning` decision. Each continuation has an origin derived from
the source action (`<action id>:ready` or `<action id>:planning`) and is
claimed by the existing activation ledger. Invalid output is recorded by R4;
it is not retried or repaired. Initiation still requires the Chief action and
the existing lifecycle guards, including dependency and single-active-
milestone checks.

Manager planning, Worker assignment, Worker submission, Manager review and
correction, consolidation, Chief package review and correction, integration,
runtime verification, and Product Owner acceptance remain the existing
authorized operations. R5 does not weaken those guards or treat an activation
completion as accepted engineering work.

## Communications

Messages are created only from committed events and contain bounded JSON
renderings of actual event identity, responsibility, milestone, task, and
revision fields. Delivery remains `pending`, `delivered`, `unknown`, or
`failed` in the existing outbox tables. The runtime never marks delivery or
recipient acknowledgement merely because an activation exists.

## Integration And Verification

R5 uses the existing package-bound `request_integration`, `VerifiedGit`,
durable integration intent, marker, lease, CAS target update, isolated staged
verification, and `verify_milestone` paths. It does not select Git targets or
commands from model output and does not force-push. Runtime verification and
Product Owner acceptance remain separate evidence-bearing gates.

## Recovery And Suspension

On startup, the existing live coordinator observes persisted sessions without
resending ambiguous prompts, then replays the handoff event cursor. Replaying a
committed assignment event is deterministic and idempotent. Cursor advancement
occurs only after the event effect has completed. Suspension continues to fence
new lifecycle mutations, activations, integration, and verification through
the existing organization and integration guards. Read-only projection and
event observation remain permissible.

The external side-effect boundary is communication delivery: creation is
durable, while delivery is explicitly reconciled and may remain unknown. Git
integration retains its existing intent/marker recovery boundary.

## Projection And D2 Contract

`project_projection` remains read-only and bounded. D2 can use the existing
authenticated runtime operations for chief turn initiation and activation
enablement, suspension/resume, stop/cancellation, role context and status,
responsibility/task queues, communication history, package/evidence history,
integration status, verification evidence, and Product Owner acceptance or
correction. Polling these projection operations does not invoke inference.

Credentials and endpoint/model bindings stay server-side. The projection
distinguishes assigned responsibilities, activation state, observed session,
accepted deliverables, integration, verification, and acceptance.

## Cost-First Compliance

1. Deterministic handoff, communication creation, cursor recovery, scheduling
   wakeup, Git integration, and projection reads are inference-free and
   verified by source and `tests/test_v2_live_handoffs.py`.
2. Local-only operation, optional external inference, bounded context, and
   no automatic paid fallback remain supplied by R1-R4 configuration and
   activation policy; R5 does not change them.
3. Duplicate handoffs are prevented by the event cursor plus communication
   idempotency key; duplicate inference remains prevented by the activation
   ledger.
4. Usage metadata remains attached to activations by R3 observations. R5 does
   not invent token or financial values when unavailable.
5. Correction loops, retries, and escalation remain bounded by the existing
   lifecycle and action semantics. Ambiguous inference is never resent.

The complete integrated end-to-end autonomous two-worker fixture and live
Worker B validation are not claimed by this branch. They require configured
role bindings and a fake adapter that produces the full action sequence; the
existing organization workflow tests still exercise the authorized lifecycle
and verified Git path with explicit intermediate RPC calls.

## Evidence

The isolated prerequisite environment uses `.venv/bin/python` and imports
`agent_bridge` from the R5 worktree's `src/agent_bridge/__init__.py`. The
focused baseline after the coordinator change is 31 passed tests across the
R4 actions, live dispatch, and organization workflow suites. The new R5
replay test verifies one communication, stable cursor advancement, and no
duplicate after cursor rewind.

Known limitation: this branch does not claim the requested full automatic
fixture, runtime-owned command execution orchestration after package approval,
or production deployment. Those remain deployment/integration work requiring
explicit operator authorization.
