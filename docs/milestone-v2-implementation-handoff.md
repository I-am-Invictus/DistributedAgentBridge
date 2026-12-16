# Milestone V2 implementation handoff

## Verified starting point

`feature/milestone-v2`: lifecycle in `e7cb233`; responsibilities and review in
`f1b5398`; initial Manager consolidation in `96feea6`. These are development
commits, not a production deployment or manual acceptance. The runtime runs
the two-worker workflow without invoking any model. The current candidate also
contains the Assignment B Chief package review path; nothing is integrated,
Git-verified, or accepted at milestone level by this increment.

## Source of truth

| Boundary | Implementation and contract |
|---|---|
| Authentication | `runtime/identity.py`, `runtime/transport.py`, and `runtime/daemon.py`. The daemon loads an operator-owned, mode-0600 regular file with `token`, `principal_id`, `role`, and explicit `projects` per entry. Use distinct high-entropy credentials, stable principal IDs, and restart for changes. Legacy and principal-bound RPC credentials are disjoint. |
| Authorization | `Organization._authorize` checks the server-bound principal, role, project grant, and exact owner when applicable. `owner_id` on assignment/transfer is a target, never the actor. `milestones.owner` is descriptive only. |
| Lifecycle | `organization.py` is the V2 command boundary. `milestones.lifecycle` distinguishes historical `legacy` from `v2`; `status` remains the single milestone state. V2 planning/execution uses `planned@1 -> ready@2 -> planning@3 -> executing@4`; Assignment B adds exact-package `executing -> engineering_review -> verification` with correction returning to `executing`. |
| Persistence | `storage.py` migrations 6 through 9 extend the same DB; `tasks` stores assignment intent and task state, not a new task database. `engineering_responsibilities` owns handoffs; `deliverable_submissions`, `deliverable_decisions`, `consolidated_packages`, and `package_review_decisions` are append-only exact-revision evidence. Existing job/attempt/review/integration rows remain legacy evidence, not V2 substitutes. |
| Compatibility | `taskstore.py`, legacy principal packets, and `integration.py` fence old writers. No new legacy milestones or milestone-linked legacy tasks. After a project has a V2 milestone, legacy task creation and project metadata writes for that project are rejected; historical tasks and milestones retain their existing semantics. V2 dependency edges are immutable at creation, same-project and V2-only; historical `done` is never V2 `accepted`. |
| Read models | `v2_responsibility_queue` shows only the current owner's open responsibilities and associated task/review/correction context. Cursor sorts by `responsibility_id`; each page is a SQLite snapshot, not a cross-page snapshot. `v2_accepted_deliverables` returns exact accepted revisions and separate cancelled task IDs for the assigned consolidation owner. |

### Transaction and ownership rules

- Each mutation runs under the store lock and `BEGIN IMMEDIATE`, with checks,
  state, event rows, and request receipt committed together. Preserve this unit:
  do not call legacy store methods that commit from inside a V2 transaction.
- Successful requests are replayable by `(principal_id, project_id, request_id)`;
  changing the operation or validated payload gives `409`. Retrying a failed
  transaction can reuse the key; replay returns the original committed response,
  not current state. Following a lost response, retry the same key and payload.
  This is local mutation deduplication, not exactly-once external delivery.
- The DB partial unique index gives one active V2 milestone per project, even
  across runtime connections. Scope and dependency targets are checked on
  creation; all dependencies must be V2 `accepted` at initiation. Because
  acceptance is not implemented, dependent milestones can be readied but cannot
  yet be initiated through the public interface. Suspension blocks fresh workflow
  writes, not reads or receipt replay; Product Owner can explicitly resume.
- Planning, review, and consolidation are named Engineering Manager
  responsibilities; execution/correction is a named worker responsibility.
  Each starts `assigned@1`; exact owner acknowledges to `acknowledged`.
  Chief may transfer an open responsibility to a configured same-role principal
  in the project, bumping revision and resetting acknowledgment. Work/review
  cancellation is Chief-only, terminal for the task, and retains all evidence.
  Planning and consolidation cannot be cancelled independently of the future
  milestone cancellation contract.
- Manager materializes the acknowledged plan in one bounded batch, completing
  planning. Existing task state advances from `READY` to `RUNNING` at worker
  acknowledgment (no job implied), then `AWAITING_REVIEW` on submission. One
  open responsibility per task is enforced in SQLite. Submission closes work
  and assigns review in the same transaction. Manager acknowledges and decides
  the exact submission ID, never their own submission. Correction closes review
  and creates work for the submitting worker; resubmission names its predecessor
  and creates a new review for the Manager who requested correction. Initial
  reviews and consolidation route to the Manager who completed planning. If an
  owner is removed from the credential file, Chief must explicitly transfer the
  resulting open responsibility; restart never silently reassigns it.
- Accepting a submission sets `AWAITING_INTEGRATION`, not `COMPLETED`. When
  every assignment is accepted or cancelled, the runtime creates one
  consolidation responsibility. An all-cancelled batch has no accepted output;
  no subsequent gate may interpret it as successful. Any future cancellation
  policy must account for required scope explicitly.

## Runtime RPC contracts

Use `POST /v1/rpc`, `Authorization: Bearer <principal token>`, and
`{"protocol_version":1,"op":"...","params":{...}}`. All operations below take
`project_id`; all mutations take `request_id`. Request schemas reject unknown
fields and type coercion. `400` is invalid input (including unsupported target
names), `403` is authorization failure, `404` is absent in the provided scope,
and `409` is a current-state, stale-revision, suspension, or replay conflict.

| Operation (`v2_` prefix) | Caller | Additional params and result |
|---|---|---|
| `create_milestone` | Chief | `title`, `objective`, nonempty `scope`; optional `exclusions`, `priority`, `acceptance_policy` (`manual`), `required_deliverables`, `verification_requirements`, `depends_on`. Returns `{milestone, depends_on, planning}`. |
| `advance_milestone` | Chief | `milestone_id`, `expected_revision`, `target`, `reason`; `manager_id` required for `planning` only. Same result; initiation includes assigned `planning`. |
| `recover_planning` | Chief | `milestone_id`, `expected_revision`, `manager_id`, `reason`. Only for a v6 `planning` row with no responsibility; existing assignment must use transfer. |
| `set_suspension` | Product Owner | `suspended`, `reason`, `expected_revision` (initial `0`); returns project with `metadata.execution_revision`, suspension and reason. |
| `start_execution` | Assigned Manager | `responsibility_id`, `expected_revision`, `expected_milestone_revision`, `assignments` (1–16). Each has `worker_id`, `title`, `spec`, `acceptance_criteria`, exact repo-relative `authorized_files`, optional `max_revisions` (default 3, range 1–10). Returns `{milestone, planning, assignments}`. |
| `acknowledge_responsibility` | Exact assigned owner | `responsibility_id`, `expected_revision`; returns updated responsibility. |
| `transfer_responsibility` / `cancel_responsibility` | Chief | `responsibility_id`, `expected_revision`, `reason`; transfer also takes new `owner_id`. Returns updated responsibility. |
| `submit_deliverable` | Assigned worker | `responsibility_id`, `expected_revision`, `artifact_ref` (`git:` plus 40 lowercase hex or `sha256:` plus 64), `summary`; returns `{submission, review}`. |
| `review_deliverable` | Assigned Manager | `responsibility_id`, `expected_revision`, `submission_id`, `verdict` (`accept` / `correct`), `feedback`; returns `{decision, next_responsibility}`. Correction cannot exceed the planned revision budget. |
| `responsibility_queue` | Worker, Manager | Optional `after` and `limit` (1–50). Returns `{items, next_cursor}`, each item containing `responsibility`, optional `task`, `submission`, `feedback`. |
| `accepted_deliverables` | Consolidation owner | `milestone_id`; returns `{accepted: [{submission, decision}], cancelled_task_ids}`. |
| `consolidate_deliverables` | Assigned Manager | `responsibility_id`, `expected_revision`, exact `accepted_submission_ids` and `accepted_decision_ids`, `scope_coverage` mapping each covered requirement to accepted submission IDs, `known_limitations`, `proposed_verification`. Returns `{package, handoff}` and advances to `engineering_review`. |
| `chief_review_package` | Assigned Chief | `responsibility_id`, `expected_revision`; returns only the exact package bound to that open Chief responsibility. |
| `review_consolidation` | Assigned Chief | `responsibility_id`, `expected_revision`, `package_id`, `package_revision`, `verdict` (`approve` / `correct`), `feedback`. Approval advances to `verification`; correction retains the package and hands a new consolidation responsibility to the prior Manager. |
| `chief_roadmap` / `manager_project` | Chief / Manager | Bootstrap reads return the project and, for Chief, milestones. These are not new queue authorities. |

Examples (use IDs and revisions from the preceding responses):

```json
{"protocol_version":1,"op":"v2_create_milestone","params":{"project_id":"p","request_id":"create-1","title":"Fixture tests","objective":"Verify parsing","scope":["CSV fixtures"],"verification_requirements":["Parser tests pass"]}}
```

```json
{"protocol_version":1,"op":"v2_advance_milestone","params":{"project_id":"p","request_id":"init-1","milestone_id":"ms-example","expected_revision":2,"target":"planning","reason":"Scope reviewed","manager_id":"manager-1"}}
```

```json
{"protocol_version":1,"op":"v2_start_execution","params":{"project_id":"p","request_id":"plan-1","responsibility_id":"resp-plan","expected_revision":2,"expected_milestone_revision":3,"assignments":[{"worker_id":"worker-1","title":"Parser fixture","spec":"Add a quoted-field case","acceptance_criteria":["Existing parser handles quoted field"],"authorized_files":["tests/test_csv.py"]}]}}
```

```json
{"protocol_version":1,"op":"v2_review_deliverable","params":{"project_id":"p","request_id":"review-1","responsibility_id":"resp-review","expected_revision":2,"submission_id":"sub-example","verdict":"correct","feedback":"Assert the decoded value, not merely that parsing succeeds"}}
```

## Verification and limitations

In the isolated runtime worktree, install the development dependencies into a
local `.venv` (Python per `pyproject.toml`). Run:

```bash
PYTHONPATH=src .venv/bin/python -m pytest -o addopts='' -q tests/test_milestone_v2.py tests/test_organization_workflow.py tests/test_migration.py tests/test_runtime_protocol.py
PYTHONPATH=src .venv/bin/python -m pytest -o addopts='' -q
```

`test_organization_workflow.py` is the executable sequence through loopback
HTTP and a real daemon, with an isolated Git repository and a fresh database.
It covers credential and owner isolation, rollback after a decision write but
before handoff, multi-connection concurrent review, migration/restart behavior,
correction/resubmission, exact consolidation inputs, package rollback and
Chief correction/review. Lifecycle concurrency
and migration are independently exercised in `test_milestone_v2.py` and
`test_migration.py`. The fixture repository and submitted digests do not prove
artifact existence; implementation work was intentionally simulated without a
worker adapter or model invocation.
The focused command passed 61 tests after Assignment B; the final full
hermetic suite passed 649 tests for the current candidate.

Known limits: digest syntax is checked but contents, repository provenance,
file boundaries on disk, and test claims are not yet verified. Assignment B
does not add Git integration, artifact verification, or milestone acceptance.
There is no V2 job launcher, outbox/notification delivery, integration
authorization or verified landing, milestone acceptance, or automatic
progression. Legacy credential holders remain trusted operators of the legacy
API; unscoped freeform jobs are not a V2 isolation sandbox or evidence source.
Keep legacy credentials out of role sessions. An operator with direct SQLite
file/DDL access is outside the application authorization boundary. V2 events
are not activated by the old manager dispatcher. No production migration or
configuration change is implied by the implementation.

## Dependency-ordered assignments

| ID and prerequisites | Assignment and files | Required acceptance evidence |
|---|---|---|
| A. Foundation | **Manager consolidation.** Extend `organization.py` and the next schema migration. Use current acknowledged consolidation ownership and the exact accepted-set projection; store immutable package revision with submission/decision IDs, scope coverage, cancellations, known limitations and proposed verification. Commit package, executing-to-engineering-review handoff and lifecycle event together. | Reject missing/foreign/stale inputs, unmet required scope and empty/all-cancelled sets. Replay produces one package and one Chief responsibility. Do not reinterpret a cancelled task as accepted. |
| B. A | **Chief review.** Consume the exact package from A, with an acknowledged Chief responsibility; amend principal-bound RPCs, not the legacy `principal_submit` applier. Record package-level approve/correct; correction replaces the package revision with retained history and hands ownership back to Manager. | Wrong role/project/owner, stale package, duplicate/restart and correction tested. Only an approval at the latest exact revision can proceed to verification. |
| C. B; design binding with A | **Verified Git integration.** Extend `integration.py`, existing `integrations`, and organization commands. Bind package approval, selected submission, repository identity, authorized diff, exact commit/base and target branch. Reuse staging and verification under operator policy; no record-only success. Persist intent before Git effects, reconcile the observed branch/ref after a crash, surface unknown outcomes, never blindly rerun landing. | Disposable Git tests cover wrong repo/commit, out-of-scope changes, conflicts, test failure, branch advance, and crash before/after landing. Task completion requires executor evidence. No remote push or production opt-in. |
| D. B, C | **Milestone verification and manual acceptance.** Bind required checks, integration evidence and manual tests to an immutable evidence package. Use Product Owner responsibility; acceptance on current revision only. Keep automatic acceptance disabled until a separate policy contract and tests exist. | Missing checks, stale results, recorded-only merges, cancellation policy, suspension and replay all block correctly. Corrections preserve prior evidence and reopen only authorized work. A subsequent milestone can depend on the newly accepted one. |
| E. Foundation | **Durable communications.** Implement transactional outbox and delivery/ack receipts in a separate module and forward migration. Reference real source records; distinguish delivery state, receipt acknowledgment and engineering responsibility acknowledgment. | Crash/retry tests show deduplicated local claims; ambiguous downstream sends become `unknown` and reconcile. No conversations manufactured from task events; no claim of exactly-once external delivery. |
| F. Foundation; consumes A/B/E as available | **Role context.** Add read-only builders adjacent to `manager/packet.py` and `manager/principal_packet.py`. Use scoped authoritative queries and bounded references to exact revisions. | Snapshot role/project isolation tests; explicit omissions and budget limits; constraints survive compaction; no default transcripts or model inference from reads/navigation. |
| G. Foundation; extend after A–D | **Queue projections.** Extend the authorized read interface in a separate projection module. Derive waiting reasons/next action from open responsibilities, exact evidence and suspension; use per-query snapshots and bounded cursors. | No cross-project leakage, duplicate queue tables, false ownership, or claims that a job equals acceptance. Test pagination, transfers, restart and concurrent updates. |
| H. G read schemas | **Milestone dashboard.** Work only on `feature/engineering-control-center` in its own checkout; consume authenticated projections and add role-specific controls after each mutation contract lands. | Browser tests cover roadmap/queue/evidence, project switching and stale responses, composer DOM/cursor, history/scroll and no inference from navigation. UI distinguishes configuration, availability, assignment, and observed activity. |
| I. D, E, F, G | **Autonomous progression.** Add explicit opt-in and a runtime-owned event consumer. Use the same initiation gate, stable effective request IDs, capacity/budget and explicit suspension; activate through durable work, not model polling. | Competing starts, lost responses, restart, unavailable owners, exhausted budgets, no expensive fallback, and acceptance preconditions tested. Default remains off. |
| J. A–I | **Full end-to-end validation.** Extend the existing fixture through consolidation, Chief review, isolated staged Git, verification, manual acceptance and dependency eligibility. | Run the full hermetic suite and browser suite on coordinated candidate revisions; inject crash, duplicate, unavailable worker, rejection and rollback cases. Preserve evidence and test summaries without secrets. |
| K. J and separate operator approval | **Coordinated deployment.** Rehearse against an isolated DB copy and inventory orphan/historical rows first. Pin candidate runtime/dashboard builds, back up and test restore, fence old writers, provision principal credentials out of band, and document rollback and manual checks. | Approved change window and verified backup/restore. Deploy only when authorized; record running revisions and DB identity separately from pushed commits. Obtain manual operator acceptance separately. |

### Parallel work and shared contracts

E, initial F and G can run alongside A once input interfaces are pinned; H can
build against G fixtures without touching runtime. Develop C's isolated Git
tests alongside B, but do not enable execution until its evidence contract is
bound to B. Serialize actual schema-version allocation and registry changes;
do not merge migrations that independently claim the same version. Keep
`Organization` transaction semantics, task lifecycle mapping, owner checks,
event/receipt writes, and legacy fences together in review. If outbox is added
after A/B, wire it into the same transaction before enabling consumers. Do not
split package state, review, and transition into independent writing agents.

## Cost-first evidence

Statuses apply to this foundational increment, not the whole product.

| Principle | Status | Evidence or follow-up |
|---|---|---|
| 1 | Implemented and verified | Deterministic `Organization`; zero model use in both workflow tests. |
| 2 | Architecturally supported but not implemented | Principal-driven workflow is provider-agnostic; local-model activation is I. |
| 3 | Deferred to a specific future phase | I integrates existing budget policy before any external activation. |
| 4 | Implemented and verified | Empty worker configuration and no model credentials in real daemon fixture. |
| 5 | Implemented and verified | No V2 inference dispatch and no legacy manager event activation from V2 events. |
| 6 | Architecturally supported but not implemented | Durable audit and responsibilities; E/I add event-triggered activation. |
| 7 | Partially implemented | Single bounded plan batch; A/B consolidate decisions before Chief review. |
| 8 | Partially implemented | Bounded assignment/queue fields with no transcripts; F adds token-aware context. |
| 9 | Implemented and verified | Request receipts, unique active slots, exact revisions and concurrent/replay tests. |
| 10 | Architecturally supported but not implemented | RPCs do not encode providers; only configured principals. |
| 11 | Deferred to a specific future phase | I must choose lowest-cost capable configured model. |
| 12 | Partially implemented | Revision/decision and rework evidence persisted; no V2 invocation or verified Git-output metrics yet. |
| 13 | Deferred to a specific future phase | I must bind activation to existing budget policy; no V2 invoker now. |
| 14 | Implemented and verified | No model escalation path exists in the deterministic workflow or fixtures. |
| 15 | Implemented and verified | Regression suite plus persisted rollback, restart, authorization and concurrency evidence; does not prove production readiness. |
