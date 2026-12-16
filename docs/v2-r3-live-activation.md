# V2 Assignment R3: live activation and scheduling

## Architecture

`ActivationCoordinator` is the runtime-owned boundary between durable V2
responsibilities, the R1 `ActivationLedger`, and the R2
`V2OpenCodeAdapter`. Responsibilities remain the ownership and lifecycle
authority. The ledger records execution attempts only. A configured
`LiveRoleBinding` supplies the server-owned principal, role, endpoint key,
working directory, capability set, and context budget; requests cannot select
any of these values.

Chief turns use `request_id` as the origin. Responsibility scheduling uses the
responsibility ID and revision as the origin. The exact bounded instruction is
hashed before the ledger claim. Replays with the same immutable binding return
the existing activation; changed context or bindings conflict.

## Dispatch and recovery

The ordering is: build bounded instruction, claim, create the exact session,
persist `mark_sending`, re-read the runtime lease, deliver once, observe the
same session, and apply only a matching terminal result. The SQLite transaction
and external HTTP request are not atomic. If the lease or delivery becomes
uncertain, the activation is marked ambiguous and is never resent. Startup
observes persisted session IDs when a binding is available; it does not create
replacement sessions. Observation timeout and unavailable observation retain
the unresolved activation.

Post-commit organization mutations coalesce a scheduler wakeup. Startup also
performs a bounded responsibility scan. Eligibility is limited to assigned or
acknowledged responsibilities with an exact configured owner binding, enabled
project opt-in, and available finite ledger capacity. Read/status operations do
not wake or invoke inference.

## Runtime controls

The authenticated protocol operations are:

- `v2_start_chief_turn`: Chief Engineer only; explicit project, stable request
  ID, and bounded instruction.
- `v2_activation_status` and `v2_activation_list`: bounded authenticated
  reads of activation identity, binding, session, status, outcome, and lease
  generation.
- `v2_set_activation_enabled`: Product Owner or runtime service operator;
  disabled is the default and is distinct from suspension.
- `v2_stop_activation`: Product Owner or runtime service operator. Cancellation
  acknowledgement is not confirmation; uncertain cancellation remains active.

The future dashboard must call these operations through a server-side
authenticated runtime proxy. Privileged runtime/principal credentials must
remain server-side and never enter browser state or model context.

## Suspension, stale generations, and results

R1 claim, dispatch, and result gates re-check opt-in, suspension, ownership,
revision, lease ownership, and lease generation. Suspension blocks new claims
and result application but does not prove a remote inference stopped. The
current runtime may observe or explicitly retire stale-generation activations,
but cannot apply their engineering results. Terminal activation capacity is
released only through the ledger's authorized terminal transitions.

Execution outcomes are stored as bounded JSON containing adapter state,
bounded result/diagnostic text, evidence, and supplied usage metadata. R4 may
process this record by exact activation ID and durable checkpoints. R3 does not
interpret model text as an engineering action, mutate responsibility lifecycle,
or create a second state machine.

## R4/R5 interface

R4 consumes exact activation-bound outcomes and must validate typed actions
against the persisted project, responsibility, revision, and activation ID.
It owns worktree provisioning, action receipts, and verified Git execution.
R5 consumes committed action receipts and responsibility events to create
durable handoffs and communications. Neither phase should resend an inference
prompt to recover a lost deterministic effect; replay uses the exact durable
activation and receipt keys.

## Isolation and cost-first status

Endpoint URLs, models, role capabilities, and execution directories are
server-controlled. Shared OpenCode endpoints do not prove OS-level role
isolation; dedicated agents, credentials, sandboxing, and repository access
controls remain deployment prerequisites for R4/R5/T2. No paid fallback,
automatic escalation, model switching, transcript forwarding, or inference
polling is implemented.

Implemented and verified in R3: deterministic claim/dispatch ordering,
canonical origins, finite capacity, coalesced post-commit wakeups, startup
observation without resend, authenticated Chief/stop/control boundaries,
bounded result storage, and R1/R2 regression compatibility. Deferred: typed
model action processing (R4), automatic handoffs and communications (R5),
dashboard changes (D2), and live Worker B validation (T2 unless safely
performed independently).

The 15 canonical cost-first principles are tracked explicitly:

| Principle | R3 evidence/status |
|---|---|
| 1 | Implemented: scheduling, lease checks, persistence, and observation are deterministic. |
| 2 | Implemented by contract: role bindings select configured local endpoints; no external route is added. |
| 3 | Preserved: no external inference path is accepted by the coordinator. |
| 4 | Implemented: runtime reads and recovery require no model credentials. |
| 5 | Implemented: no paid fallback or automatic escalation. |
| 6 | Implemented: post-commit wakeups and startup discovery require durable origins. |
| 7 | Partially implemented: finite activation capacity is enforced; batching remains outside R3. |
| 8 | Implemented: role context, instruction, and stored outcomes are bounded. |
| 9 | Implemented: canonical origins, ledger uniqueness, single delivery, and no resend. |
| 10 | Implemented: endpoint/model bindings are server-controlled and separate from workflow state. |
| 11 | Deferred: no model routing or fallback is performed. |
| 12 | Partially implemented: adapter usage is preserved in bounded outcomes; verified-output accounting is R5. |
| 13 | Implemented: project and principal capacity are finite and durable. |
| 14 | Implemented: no timeout-based escalation, retry, or model switching. |
| 15 | Verified: focused R3/R1/R2 suites and 728 non-process runtime regressions pass. |
