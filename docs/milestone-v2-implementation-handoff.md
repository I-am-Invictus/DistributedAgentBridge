# Milestone V2 implementation handoff

**Current continuation:** [V2 local-model continuation](v2-local-continuation.md)
records the partial Assignment G/H preview, empirical browser and local model
results, exact isolated startup commands, and dependency-ordered local tasks.
The historical checkpoints below do not describe the deployed preview.

## Verified starting point

`feature/milestone-v2`: lifecycle in `e7cb233`; responsibilities and review in
`f1b5398`; initial Manager consolidation in `96feea6`. These are development
commits, not a production deployment or manual acceptance. The runtime runs
the two-worker workflow without invoking any model. The current candidate also
contains the Assignment B Chief package review path (`ff42de4`) and Assignment
C's verified local Git landing. Milestone-level verification and manual
acceptance are not implemented. Nothing has been deployed.

## Source of truth

| Boundary | Implementation and contract |
|---|---|
| Authentication | `runtime/identity.py`, `runtime/transport.py`, and `runtime/daemon.py`. The daemon loads an operator-owned, mode-0600 regular file with `token`, `principal_id`, `role`, and explicit `projects` per entry. Use distinct high-entropy credentials, stable principal IDs, and restart for changes. Legacy and principal-bound RPC credentials are disjoint. |
| Authorization | `Organization._authorize` checks the server-bound principal, role, project grant, and exact owner when applicable. `owner_id` on assignment/transfer is a target, never the actor. `milestones.owner` is descriptive only. |
| Lifecycle | `organization.py` is the V2 command boundary. `milestones.lifecycle` distinguishes historical `legacy` from `v2`; `status` remains the single milestone state. V2 planning/execution uses `planned@1 -> ready@2 -> planning@3 -> executing@4`; review uses `executing -> engineering_review -> verification`; successful verification uses `verification -> awaiting_operator_acceptance`; Product Owner acceptance uses `awaiting_operator_acceptance -> accepted`; authorized correction uses `awaiting_operator_acceptance -> executing`. |
| Persistence | `storage.py` migrations 6 through 13 extend the same DB. `tasks` stores task state, `engineering_responsibilities` owns handoffs, and submissions, deliverable decisions, packages, package decisions, milestone evidence, acceptance decisions and communications are durable. Schema 12 binds evidence/revisions to responsibilities; schema 13 adds the transactional outbox and receipts. |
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
`project_id`; mutations take `request_id` except `run_integration`, which uses
the durable integration ID as its replay boundary. Request schemas reject unknown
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
| `submit_deliverable` | Assigned worker | `responsibility_id`, `expected_revision`, `artifact_ref` (`git:` plus 40 lowercase hex or `sha256:` plus 64), `summary`, optional `git_base` (40 lowercase hex, Git only). Returns `{submission, review}`. A digest-only artifact cannot land. |
| `review_deliverable` | Assigned Manager | `responsibility_id`, `expected_revision`, `submission_id`, `verdict` (`accept` / `correct`), `feedback`; returns `{decision, next_responsibility}`. Correction cannot exceed the planned revision budget. |
| `responsibility_queue` | Worker, Manager | Optional `after` and `limit` (1–50). Returns `{items, next_cursor}`, each item containing `responsibility`, optional `task`, `submission`, `feedback`. |
| `accepted_deliverables` | Consolidation owner | `milestone_id`; returns `{accepted: [{submission, decision}], cancelled_task_ids}`. |
| `consolidate_deliverables` | Assigned Manager | `responsibility_id`, `expected_revision`, exact `accepted_submission_ids` and `accepted_decision_ids`, `scope_coverage` mapping each covered requirement to accepted submission IDs, `known_limitations`, `proposed_verification`. Returns `{package, handoff}` and advances to `engineering_review`. |
| `chief_review_package` | Assigned Chief | `responsibility_id`, `expected_revision`; returns only the exact package bound to that open Chief responsibility. |
| `review_consolidation` | Assigned Chief | `responsibility_id`, `expected_revision`, `package_id`, `package_revision`, `verdict` (`approve` / `correct`), `feedback`. Approval advances to `verification`; correction retains the package and hands a new consolidation responsibility to the prior Manager. |
| `configure_integration` | Operator-bound `runtime_service` | `target_branch` (full `refs/heads/...`), `verification_command` (argv text parsed with `shlex`). Requires an existing V2 milestone, returns the project, and cannot change policy once the first intent exists. Does not opt into legacy or autonomous landing. |
| `request_integration` | Exact approving Chief | `milestone_id`, `expected_revision`, `package_id`, `package_revision`, `package_decision_id`, `submission_id`, `target_tip` (exact prior target OID). Optional `source_base` explicitly binds older Git submissions without a recorded base; it may not override a submitted base. Returns the durable `v2_requested` receipt; no staging or ref writes. |
| `run_integration` | Exact approving Chief | `integration_id`, optional `abandon_unobserved` (default `false`). Runs the local executor or reconciles a prior attempt. No `request_id`; rerun with the same intent ID after a lost reply. Terminal calls return current recorded evidence. |
| `integration_status` | Project Chief or Product Owner | `integration_id`. Read-only snapshot of the integration and intent evidence. Does not recheck Git or accept a milestone. |
| `verify_milestone` | Exact approving Chief | Exact package/decision bindings, Product Owner target, revision-bound passing checks and optional manual tests. Rechecks repository identity, current target, exact markers, candidate reachability, and every accepted submission's merged V2 intent. Returns immutable evidence and a Product Owner responsibility. |
| `accept_milestone` / `correct_milestone` | Acknowledged Product Owner | Exact responsibility/evidence IDs and revisions plus feedback. Acceptance advances to `accepted`; correction reopens only named evidence-backed completed tasks through new responsibilities, preserves evidence, and creates a fresh acceptance responsibility. |
| `send_communication` | Authenticated project principal | `recipient_id`, `communication_type`, bounded `content`, actual V2 `related_event_id`, stable `idempotency_key`, and optional milestone/task/responsibility/evidence references. Creates one pending outbox record and an unacknowledged receipt. |
| `deliver_communication` | `runtime_service` | `communication_id`, `outcome` (`delivered`, `unknown`, `failed`) and optional error. Delivery is separate from recipient receipt acknowledgment; `unknown` is never converted implicitly. |
| `acknowledge_communication` | Actual recipient | `communication_id`. Requires runtime delivery `delivered`; persists the receipt independently of engineering responsibility acknowledgment. |
| `communication_list` | Project principal | Bounded cursor read restricted to sender/recipient. No generated summaries or inferred conversations. |
| `role_context` | Chief Engineer, Engineering Manager, or assigned Worker | Read-only authoritative snapshot. Chief receives roadmap/objective/results/evidence; Manager receives milestone/tasks/workers/submissions/reviews/corrections/blockers; Worker must name its owned responsibility and receives exact task/interfaces/files/criteria/feedback. `budget_bytes` is bounded; `omitted` explicitly reports dropped sections. |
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

## Verified Git integration

1. Configure an operator-owned local Git repository with a named delivery
   branch **not checked out in any worktree**. Set Git committer identity and
   use `v2_configure_integration` with an explicit project-scoped
   `runtime_service` credential. The authority may supply a command; Chief
   and workers cannot. A worker submits one exact local commit and its exact
   single parent. Older Git submissions may use a Chief-attested `source_base`
   which Git must still independently validate. Old digest-only approvals stay
   blocked; never invent a Git reference. Reopening those submissions is a
   future correction decision, not a migration or operator override.
2. The approving Chief explicitly requests one intent per selected accepted
   submission at the current verification revision. Authorization, the
   `integrations` row, `v2_integration_intents` row, event and request receipt
   commit together. Repository identity is read during authorization; no worktree
   or ref is written before the intent commits. The intent captures canonical
   root/common directory and local filesystem identity, the exact approval and
   submission, target and old tip, source/base, policy, and exact file scope.
3. `Organization` owns the state transitions. `verified_git.py` validates the
   commit objects in that repository, requires the submitted base on target
   history, and independently checks NUL-delimited source and landed diffs
   against the assignment. It stages a two-parent merge in a detached worktree
   and runs the existing verification command runner on that exact candidate.
   Both before and after verification the staging HEAD and tracked checkout must
   match. The result includes command, exit code, output tail, candidate OID
   and actual source/landing paths. Neither model claims nor record-only Git
   statuses qualify.
4. Before landing, SQLite commits `v2_landing` with the candidate and passing
   verification. A separate short write transaction rechecks authorization,
   policy, suspension and runtime ownership; Git compares the exact authorized
   target ref against the old OID and writes the candidate plus a unique
   `refs/agent-bridge/verified/<integration_id>` marker in one Git ref
   transaction. No remote operation or update to a checked-out target is
   requested. The lock at `<db>.v2-git.lock` serializes executor calls on the
   database and is inherited by the landing child across parent interruption.
5. The executor observes the exact marker and exact target ref. Only a marker
   equal to the verified candidate, with the target containing that candidate,
   can produce V2 `merged` and `tasks.COMPLETED` in one SQLite transaction.
   `merged_commit` is the candidate, not a later target tip. The status payload
   includes `integration`, `package_decision_id`, `submission_id`,
   `milestone_revision`, `repository`, `candidate_commit`, `observed_tip`,
   `observed_marker`, and `updated_at`. Milestone state stays `verification`.

### Recovery Contract

| Durable state | Same-ID action after restart or lost response |
|---|---|
| `v2_requested` | No target write was authorized yet. Run may stage again, subject to current authorization/suspension. |
| `v2_landing` / `v2_unknown` | Observe Git only, even during suspension. Exact marker and reachability can finalize previously executed work. Missing, mismatched, or inaccessible proof stays `v2_unknown`; no Git update is repeated. |
| `failed`, `conflict`, `verification_failed` | Return the existing outcome. A new explicit intent may be requested, subject to all current gates. |
| `merged` | Return immutable application-level landing evidence. This is a historical observation, not a new check of branch contents. |

For an unobserved attempt, the approving Chief can explicitly pass
`abandon_unobserved: true` while unsuspended. This retires the attempt only
if the recorded repository is still present, the target is exactly the old
tip, and there is no marker. A fresh request is separate. If the marker and
target disagree or the target moved without proof, investigate; do not create
a marker by hand, reset the target, or clear DB evidence to retry. Direct Git
and SQLite operators remain trusted; do not externally rewrite the marker
namespace, rebind repositories, or check out the target during integration.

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
Chief correction/review, and two real reviewed commits integrated through the
daemon. It also covers wrong repositories/objects/bases, scope boundaries,
conflicts, dirty or failing verification, checked-out targets, CAS races,
suspension, unauthorized and legacy attempts, replay, injected lost outcomes,
and abrupt executor process exit immediately before and after the ref update.
Lifecycle concurrency
and migration are independently exercised in `test_milestone_v2.py` and
`test_migration.py`. Fixtures use disposable repositories, staging worktrees,
isolated SQLite databases and no model or worker adapter. Assignment C focused:
79 passed. Assignment D/E/F focused workflow, protocol and migration command:
56 passed. Full hermetic runtime suite: 667 passed.

Known limits: SHA-1 Git, a single-parent source, an operator-managed repository
and an unchecked-out target only. Local object availability and validated
lineage are not a cryptographic identity attestation for the worker. The
verification worktree is not a sandbox: the operator must trust the command,
repository configuration and any reviewed code it executes. The short final
Git gate holds the SQLite writer lock; this is not a distributed transaction
or a guarantee against external ref rewrites, filesystem substitution races,
or split Git/DB backups. An abrupt exit may leave a detached staging worktree;
inspect it before removing it. Use a local filesystem with working advisory
locks; do not unlink the lock file while the runtime may be active. There is no
V2 job launcher, outbox, background integration retry, or automatic progression. Product Owner acceptance is authenticated and manual; automatic acceptance and autonomous progression remain disabled. Legacy credential holders remain trusted operators of the legacy
API; unscoped freeform jobs are not a V2 isolation sandbox or evidence source.
Keep legacy credentials out of role sessions. An operator with direct SQLite
file/DDL access is outside the application authorization boundary. V2 events
are not activated by the old manager dispatcher. No production migration or
configuration change is implied by the implementation.

### Assignment D Start Here

1. Add a forward migration and immutable milestone evidence referencing the
   current milestone revision, approved package and decision, each exact
   accepted submission and its joined V2 `merged` intent. Reject legacy
   merges, unknown outcomes, and incomplete or cancelled required scope.
2. Independently recheck repository identity, exact target and marker refs,
   and reachability for every referenced candidate at the chosen target
   snapshot. Bind required automated checks and manual test results to that
   snapshot and package. A previously completed task is not evidence that a
   later ref still contains its changes, and a per-merge verifier is not a
   substitute for a required milestone-level check.
3. Add a named Product Owner responsibility and authenticated revision-checked
   manual accept/correct mutation. Commit evidence binding, decision,
   transition, audit and request receipt together. Block stale, suspended,
   incomplete and mismatched evidence; preserve history on corrections and
   define how to reopen only authorized work without replaying landed intents.
4. Extend the real-daemon workflow through manual acceptance and dependency
   eligibility; add stale ref/check, cancellation, suspension, replay and
   correction tests. Re-run the focused and full hermetic commands above.
    Do not enable automatic acceptance or production integration.

### Assignment D implementation

Schema 11 adds append-only `milestone_verification_evidence` and
`milestone_acceptance_decisions`. A Chief creates evidence only for the exact
latest approved package and decision at the current verification revision. The
verifier independently checks repository identity, current target ref, each
intent's exact marker, candidate and merged evidence, current target
reachability, and passing per-integration verification. Required milestone
checks must be complete and passing at the supplied Git revision; failed or
omitted checks, cancelled scope, record-only integrations, stale bindings, and
changed refs fail closed.

Evidence creation, Product Owner responsibility, decision, lifecycle
transition, audit event and request receipt share the existing `BEGIN
IMMEDIATE` transaction. Correction is historical and immutable: it does not
undo a landed task or replay an integration intent. Product Owner correction
can reopen only named evidence-backed completed tasks through new
responsibilities. Only successful Product Owner acceptance sets
`status=accepted`, the existing dependency eligibility gate.

Assignment D corrections add the explicit `awaiting_operator_acceptance` state.
Milestone checks are executable runtime checks: each is run in a detached
worktree at the exact target revision and stores command/exit/result evidence.
Chief-reported status cannot satisfy a required check; manual results are
separate human attestations. Acceptance responsibilities bind the exact
evidence ID/revision, and acceptance rechecks repository identity, target tip,
markers, package approval, submission revisions and candidate reachability.
Product Owner correction must name evidence-backed completed task IDs. Those
tasks move to `CHANGES_REQUESTED` and receive new worker responsibilities;
their existing integration intents and evidence remain historical and are
never blindly repeated. New submissions receive new explicit intents.

Assignment E adds schema 13 communications and receipts. A communication must
reference an actual project V2 event and a configured project principal. The
sender/project/idempotency key is unique; delivery is `pending`, `delivered`,
`unknown` or `failed`, and recipient receipt acknowledgment is a separate
authenticated mutation. No model, polling loop, activity-feed synthesis or
exactly-once external delivery is claimed. Runtime restart preserves all
outbox rows and unknown outcomes for explicit reconciliation.

Assignment F adds `v2_role_context`. It performs all principal, project,
milestone and assignment checks before querying authoritative SQLite records.
The response is deterministic structured data plus bounded markdown, exact
task/submission/evidence/event/document/repository references, critical
requirements and an explicit omission list. It contains no transcripts, raw
logs or inference output. Optional sections are dropped by fixed priority;
critical requirements remain available as a separate field even when the
rendered budget is exhausted. The interface is provider-independent and can
be used by a later live OpenCode adapter without changing authorization.

## Dependency-ordered assignments

| ID and prerequisites | Assignment and files | Required acceptance evidence |
|---|---|---|
| A. Foundation | **Manager consolidation.** Extend `organization.py` and the next schema migration. Use current acknowledged consolidation ownership and the exact accepted-set projection; store immutable package revision with submission/decision IDs, scope coverage, cancellations, known limitations and proposed verification. Commit package, executing-to-engineering-review handoff and lifecycle event together. | Reject missing/foreign/stale inputs, unmet required scope and empty/all-cancelled sets. Replay produces one package and one Chief responsibility. Do not reinterpret a cancelled task as accepted. |
| B. A | **Chief review.** Consume the exact package from A, with an acknowledged Chief responsibility; amend principal-bound RPCs, not the legacy `principal_submit` applier. Record package-level approve/correct; correction replaces the package revision with retained history and hands ownership back to Manager. | Wrong role/project/owner, stale package, duplicate/restart and correction tested. Only an approval at the latest exact revision can proceed to verification. |
| C. B; design binding with A | **Verified Git integration.** Extend `integration.py`, existing `integrations`, and organization commands. Bind package approval, selected submission, repository identity, authorized diff, exact commit/base and target branch. Reuse staging and verification under operator policy; no record-only success. Persist intent before Git effects, reconcile the observed branch/ref after a crash, surface unknown outcomes, never blindly rerun landing. | Disposable Git tests cover wrong repo/commit, out-of-scope changes, conflicts, test failure, branch advance, and crash before/after landing. Task completion requires executor evidence. No remote push or production opt-in. |
| D. B, C | **Milestone verification and manual acceptance.** Bind required checks, integration evidence and manual tests to an immutable evidence package. Use Product Owner responsibility; acceptance on current revision only. Keep automatic acceptance disabled until a separate policy contract and tests exist. | Missing checks, stale results, recorded-only merges, cancellation policy, suspension and replay all block correctly. Corrections preserve prior evidence and reopen only authorized work. A subsequent milestone can depend on the newly accepted one. |
| E. Foundation | **Durable communications.** Implement transactional outbox and delivery/ack receipts in a separate module and forward migration. Reference real source records; distinguish delivery state, receipt acknowledgment and engineering responsibility acknowledgment. | Crash/retry tests show deduplicated local claims; ambiguous downstream sends become `unknown` and reconcile. No conversations manufactured from task events; no claim of exactly-once external delivery. |
| F. Foundation; consumes A/B/E as available | **Role context.** `manager/context.py` and `organization.py` provide the authenticated `role_context` read model. Use scoped authoritative queries and bounded references to exact revisions. | Snapshot role/project isolation tests; explicit omissions and budget limits; constraints survive compaction; no default transcripts or model inference from reads/navigation. |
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

Statuses apply through Assignment C, not the whole product.

| Principle | Status | Evidence or follow-up |
|---|---|---|
| 1 | Implemented and verified | Deterministic `Organization`; zero model use in both workflow tests. |
| 2 | Architecturally supported but not implemented | Principal-driven workflow is provider-agnostic; local-model activation is I. |
| 3 | Deferred to a specific future phase | I integrates existing budget policy before any external activation. |
| 4 | Implemented and verified | Empty worker configuration and no model credentials in real daemon fixture. |
| 5 | Implemented and verified | No V2 inference dispatch and no legacy manager event activation from V2 events. |
| 6 | Architecturally supported but not implemented | Durable audit and responsibilities; E/I add event-triggered activation. |
| 7 | Partially implemented | Single bounded plan batch; A/B consolidate decisions before Chief review. |
| 8 | Implemented and verified for F | `role_context` uses bounded deterministic sections, preserves structured critical requirements, reports omitted sections, and never includes transcripts or raw logs. |
| 9 | Implemented and verified | Request receipts, unique active slots, exact revisions, serialized V2 execution, and read-only ambiguous-landing recovery tested. |
| 10 | Architecturally supported but not implemented | RPCs do not encode providers; only configured principals. |
| 11 | Deferred to a specific future phase | I must choose lowest-cost capable configured model. |
| 12 | Partially implemented | Revision, rework and exact local landing/verification evidence persisted; no V2 invocation accounting, verification duration metrics or aggregated verified-output/cost metrics. |
| 13 | Deferred to a specific future phase | I must bind activation to existing budget policy; no V2 invoker now. |
| 14 | Implemented and verified | No model escalation path exists in the deterministic workflow or fixtures. |
| 15 | Implemented and verified | Regression suite plus persisted rollback, restart, authorization and concurrency evidence; does not prove production readiness. |
