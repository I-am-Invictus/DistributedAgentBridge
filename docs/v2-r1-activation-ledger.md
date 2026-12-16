# V2 Assignment R1 — durable activation ledger: interface and invariants

Assignment R1 from `docs/v2-local-continuation.md`. This document is the
binding contract for the layers that consume the ledger — **R2** (the
OpenCode adapter) and **R3** (live dispatch, protocol, daemon) — and records
the R0 cold-load finding that R2/R3 must preserve. Implementation:
`src/agent_bridge/organization_activation.py`, schema 14 in
`src/agent_bridge/storage.py`, tests in `tests/test_v2_activation.py` and
`tests/test_migration.py`.

## 1. What the ledger is (and is not)

An **activation** is one recorded *execution slot*: a bounded attempt to run
one engineering role against one configured local endpoint on behalf of one
durable engineering origin. The ledger is the durable record and the atomic
claim gate for those slots.

It is deliberately **not**:

- **not an ownership authority.** Durable `engineering_responsibilities`
  rows remain the sole authority for ownership. The ledger never reassigns
  work, completes or cancels responsibilities, or advances task state. A
  claim leaves the responsibility row byte-identical
  (`test_claim_does_not_mutate_responsibility_or_create_lifecycle`).
- **not a second engineering lifecycle.** Activation status is execution
  state, orthogonal to the milestone/responsibility lifecycle.
- **not a scheduler, dispatcher, or adapter.** Every ledger operation is a
  deterministic SQLite transaction. It performs **no Git, no network, and no
  model I/O**. Issuing prompts, observing sessions, and reconciling outcomes
  belong to R2/R3.

## 2. Schema 14 — `v2_activations`

Additive forward-only migration (`_V14_DDL`, `SCHEMA_VERSION = 14`). Columns:

| Column | Meaning |
|---|---|
| `activation_id` | Primary key (`act-<uuid4hex>`), server-generated. |
| `project_id` | Owning project. |
| `slot_kind` | Execution slot category (see §3). |
| `origin_id`, `origin_revision` | Immutable origin of the activation (see §4). |
| `principal_id`, `role` | Server-bound principal and engineering role. |
| `context_digest` | Canonical SHA-256 of the exact context to be sent. |
| `lease_generation` | Runtime-lease epoch recorded at claim time. |
| `endpoint_key`, `model` | Configured local endpoint key and pinned model. |
| `session_id` | Upstream session id, persisted before the prompt is issued. |
| `status` | Execution state (see §5). |
| `outcome` | Bounded outcome text recorded on terminal/ambiguous transitions. |
| `responsibility_id`, `expected_responsibility_revision` | Optional responsibility binding re-checked on claim and on result application. |
| `created_at`, `updated_at`, `sent_at`, `completed_at` | Timestamps. |

The atomic duplicate-claim guard is the **unique index**
`v2_activation_origin` on `(project_id, slot_kind, origin_id, origin_revision)`.
The responsibility-slot guard is the **partial unique index**
`v2_activation_active_responsibility` on `(project_id, responsibility_id,
expected_responsibility_revision)` restricted to `responsibility_id IS NOT NULL`
and active statuses (`claimed`/`sending`/`ambiguous`): at most one *active*
activation may exist per responsibility revision, so a responsibility revision
can never fan out into parallel inferences. Terminal statuses release the slot;
`ambiguous` keeps it occupied until explicitly observed or retired. Supporting
indexes cover per-project/per-principal/per-lease/responsibility lookups. The
migration is replay-safe and concurrent-migration safe
(`tests/test_migration.py`).

## 3. Slot kinds

`slot_kind` is a bounded non-empty identifier. The canonical kinds are
`chief_turn`, `manager_turn`, `worker_turn` (constants
`SLOT_KIND_CHIEF_TURN`, `SLOT_KIND_MANAGER_TURN`, `SLOT_KIND_WORKER_TURN`).
The concrete action (planning vs. review vs. consolidation, work vs.
correction) is carried by the origin and context, not by a new slot kind, so
R4/R5 do not require a schema change.

## 4. Origin and idempotency

`origin_id`/`origin_revision` are the immutable idempotency origin:

- **Chief prompt:** `origin_id` is the **request key** (`request_id`), per the
  R1 brief. Two distinct request keys are two activations; the same request
  key is one.
- **Responsibility-driven activation:** `origin_id` is the
  `responsibility_id` and `origin_revision` is the responsibility revision at
  claim time, so one responsibility revision yields at most one activation.

Re-claiming an existing origin:

- with the **same** `context_digest` *and* every other immutable binding
  (`principal_id`, `role`, `endpoint_key`, `model`, `responsibility_id`,
  `expected_responsibility_revision`) returns the existing record (idempotent
  replay; no second inference);
- with a **changed** `context_digest` raises `ActivationConflict` and never
  creates a second activation or resends;
- with a changed **immutable binding** (even when the digest matches) raises
  `ActivationConflict` naming the changed field(s) — a replay is the *same*
  activation only when all bindings match.

Use `canonical_digest(parts)` to derive the digest deterministically from the
exact context that will be sent.

## 5. Status lifecycle

```
claimed ──mark_sending──▶ sending ──▶ completed | failed | stopped | superseded
   │                        │
   └──────────┬─────────────┘
              ▼
          ambiguous ──(explicit observation/retirement)──▶ completed | failed | stopped
```

- `claimed` — slot reserved; send intention persisted; prompt not issued.
- `sending` — `session_id` persisted and the prompt dispatched; awaiting an
  observed outcome.
- `ambiguous` — delivery interrupted or unconfirmed. **Automatic retry is
  blocked.** Keeps consuming capacity until explicitly observed or retired.
- `completed` / `failed` / `stopped` / `superseded` — terminal. They release
  capacity. A `superseded` slot can never be revived or resumed.

`ACTIVE_STATUSES = {claimed, sending, ambiguous}` consume the finite
per-project and per-principal capacity; `TERMINAL_STATUSES` release it.

## 6. The claim contract (`ActivationLedger.claim`)

A claim runs in one `BEGIN IMMEDIATE` transaction and re-checks, in order:

1. **Runtime lease** — `lease.owns()` must be true; a fenced/stale process is
   refused (`ActivationConflict`).
2. **Project opt-in** — `projects.metadata[ACTIVATION_OPT_IN_KEY]`
   (`"activation_enabled"`) must be explicitly `true`. **Fails closed** for
   every other project. *R3 must wire the operator-facing setter for this
   gate; until then no project can activate.*
3. **Suspension** — `projects.metadata["execution_suspended"]` blocks a new
   claim.
4. **Responsibility ownership/revision** — when `responsibility_id` is bound,
   the responsibility must still be `assigned`/`acknowledged`, owned by the
   bound principal, matching the bound role, and at
   `expected_responsibility_revision`. Only an eligible assigned/acknowledged
   responsibility may be claimed. A bound claim **must** carry
   `expected_responsibility_revision` (a `ValueError` otherwise): an unbound
   revision cannot be fenced against revision changes.
5. **Finite capacity** — active activations stay strictly below
   `max_active_per_project` and `max_active_per_principal` (defaults 4 and 2;
   always finite).
6. **Atomic duplicate prevention** — the unique origin index admits one
   activation per origin (see §4).
7. **Responsibility-slot uniqueness** — at most one *active* activation per
   `(project_id, responsibility_id, expected_responsibility_revision)`. The
   partial unique index (see §2) is the database-level guard; the claim
   transaction pre-checks it and raises a clear `ActivationConflict`. Two
   concurrent claims bound to the same revision — even under distinct origin
   ids — cannot both succeed.

All lease checks run **inside** the `BEGIN IMMEDIATE` transaction (as late as
possible before the write).

**Dispatch gate (`mark_sending`).** Re-checks, inside the write transaction:
status is `claimed`; the runtime owns the lease; the activation's
`lease_generation` equals the *current* lease generation; the project is still
opted in and not suspended; and — when bound — the responsibility is still
owned by the bound principal, matches the bound role, is in an activatable
state, and is at the bound revision. A replacement runtime can therefore never
dispatch an activation claimed under a prior generation.

**Result gate (`mark_completed`/`mark_failed`).** Re-checks owner,
responsibility revision, suspension, activation state, the service lease, **and
lease-generation equality** before applying any result; a stale-generation,
stale-revision, transferred-ownership, or suspended context refuses the
application and leaves the activation in place for manual reconciliation.

**Retirement/observation gate (`stop`/`supersede`/`mark_ambiguous`).** Requires
lease ownership but **not** generation equality, so the current owner can
always observe and retire a stale activation — never resend it.

## 7. Delivery and restart contract (R2/R3 must preserve)

- Persist the `session_id` and the intention to send (`mark_sending`)
  **before** issuing the prompt.
- If control is lost between that write and a confirmed upstream response,
  move the activation to `ambiguous` (or leave it `sending`). **Never
  auto-retry.** After a restart or lease takeover the prior owner's
  non-terminal activations are fenced by `lease_generation`; surface them with
  `list_stale_lease()` / `list_unresolved()` for **explicit observation or
  manual retirement — never resend**.
- On restart, replay deterministic effects by exact keys only; never resend an
  inference prompt to recover a database response. A retry or resume is an
  explicit authorized action that cannot revive a `superseded` slot.
- Session identity and execution outcomes survive restart because they are
  durable rows (`test_session_identity_and_outcome_survive_restart`).

### Runtime lease adapter requirements (R3)

The ledger fences at **claim/dispatch-record time**; a file-based lease and a
SQLite transaction cannot be atomic, so R3's `RuntimeLeaseGuard` adapter must:

- implement `owns()` as an **uncached** re-read of the lease file (fail closed
  on any error — a fenced process must never pass a stale cached `True`);
- expose `generation` as a **stable epoch identifier** (e.g. the lease id) that
  changes on every takeover or restart; the ledger records it at claim time and
  fences dispatch/results against it;
- re-check lease ownership again **at the actual dispatch point** (after
  `mark_sending` commits, before the prompt is issued), because the lease can
  lapse between the transaction commit and the network call. The ledger's
  generation fence covers the recorded state; the runtime must cover the
  physical send.

## 8. Cold-load contract — the R0 finding (preserve for R2/R3)

R0 (`docs/v2-r0-connectivity-results.md`) measured a **41.41 s cold model
load** through llama-swap on the Chief endpoint; the session was aborted by a
test's fixed 45 s wait before first token, with **zero inference error** — the
only error object was the test's own abort. A long `sending` duration is
therefore **not** evidence of failed inference.

The ledger preserves this as a first-class contract:

- `COLD_MODEL_LOAD_OBSERVED_SECONDS = 41.41` is the latency floor.
- The ledger has **no time-based failure**: only an observed upstream error may
  move an activation to `failed` (`mark_failed`). There is no `expire`/`timeout`
  path (`test_r0_cold_load_finding_preserved_in_contract`).
- **R2/R3 must size every activation wait to exceed the observed cold-load
  latency** and must never classify a slow cold load as a failed inference. A
  wait shorter than ~41.4 s will misclassify a cold-starting model as a
  failure, reproducing the R0 defect.

## 9. Interface summary (`ActivationLedger`)

Construction: `ActivationLedger(store, *, lease, max_active_per_project=4,
max_active_per_principal=2)` where `lease` implements the `RuntimeLeaseGuard`
protocol (`generation: str`, `owns() -> bool`). R3 adapts the existing
`BridgeService` lease to this shape and passes the same lease/epoch as the
service.

| Method | Purpose |
|---|---|
| `claim(...)` | Atomically reserve a slot after all §6 gates. |
| `mark_sending(id, *, session_id)` | Persist session id + send intent (claimed→sending). |
| `mark_ambiguous(id, *, outcome=None)` | Record interrupted/unconfirmed delivery; block auto-retry. |
| `mark_completed(id, *, outcome=None)` | Apply a confirmed success after re-checks. |
| `mark_failed(id, *, outcome=None)` | Apply an **observed** failure after re-checks (never a timer). |
| `stop(id, *, outcome=None)` | Explicit authorized stop. |
| `supersede(id, *, outcome=None)` | Retire in favour of a newer slot; terminal, non-revivable. |
| `get_activation(id)` / `find_by_origin(...)` | Reads. |
| `list_activations(...)`, `active_counts(...)`, `list_unresolved(...)`, `list_stale_lease(...)` | Bounded reads / reconciliation sets. |

Errors: `ActivationConflict` for durable-state conflicts (duplicate digest,
changed immutable binding, occupied responsibility slot, stale revision,
suspension, opt-in absence, capacity, invalid transition, lease not held,
lease-generation mismatch on dispatch/result); `KeyError` for absent
project/responsibility/activation; `ValueError` for malformed input (including
a bound claim without `expected_responsibility_revision`).

## 10. Scope boundary and limitations

- R1 implements the ledger, the schema-14 migration, and focused/migration
  tests only. **No OpenCode adapter and no live dispatch** are in this
  assignment; R2 owns `adapters/v2_opencode.py`, R3 owns
  `organization_live.py`/`runtime/protocol.py`/`service.py`/`runtime/daemon.py`.
- The project opt-in gate (`activation_enabled`) is read by the ledger but has
  no operator setter yet; R3 must provision it (and keep it out of model
  context). Until then activation fails closed for every project.
- The ledger now enforces that a responsibility has at most one *active*
  activation per revision across distinct origins (partial unique index +
  in-transaction pre-check, §2/§6). R3/R4 must still retire or complete an
  incumbent before claiming a successor at the same revision; the ledger
  refuses the parallel claim rather than silently fanning out.
- Capacity bounds are finite defaults; R3 may tighten them per deployment but
  must keep them finite.
- No automatic external escalation, no model/API configuration change, and no
  production migration or deployment is implied by this implementation.

## 11. Verification

```bash
PYTHONPATH=src .venv/bin/python -m pytest -o addopts='' -q \
  tests/test_v2_activation.py tests/test_migration.py
PYTHONPATH=src .venv/bin/python -m pytest -o addopts='' -q
```

Focused activation + migration + milestone/workflow/protocol command and the
full hermetic runtime suite were run on this branch; results are recorded in
the R1 completion report.

## 12. Cost-first evidence for R1

| Principle | Status | Evidence |
|---|---|---|
| 1 (deterministic, no inference) | Implemented and verified | The ledger is deterministic SQLite only; no model call in any method; tests run with no adapter. |
| 2 (local models) | Architecturally supported | `endpoint_key`/`model` name configured local endpoints; no external route exists. |
| 5 / 14 (no paid path, no escalation) | Implemented and verified | No external invocation or escalation path is present in the ledger. |
| 6 (event-triggered, not polling) | Partially implemented | The ledger is claim/event-driven; the wakeup wiring is R3. |
| 8 (compact context) | Architecturally supported | `context_digest` binds a bounded canonical context; no histories are stored. |
| 9 (no duplicate execution) | Implemented and verified | Unique origin index, full immutable-binding replay comparison, responsibility-slot partial unique index (one active activation per revision), changed-digest/binding conflicts, and two-connection race tests (same-origin and same-responsibility) prevent duplicate claims/inference. |
| 12 (usage linkage) | Partially implemented | Activation duration and outcome are durable; token/cost linkage remains R5. |
| 13 (capacity/budget) | Implemented and verified | Finite per-project and per-principal activation capacity is enforced at claim. |
| 15 (quality/regression) | Implemented and verified | Focused activation/migration tests plus the full hermetic suite pass; cold-load misclassification is explicitly prevented. |