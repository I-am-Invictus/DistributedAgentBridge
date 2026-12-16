# Milestone Organization Implementation Progress

Status: V2 Assignments A through F implemented and verified on the development
branch. No production migration, deployment, or production manual acceptance has been performed.

## Assignment D Corrections and Assignment E Checkpoint

Assignment D corrections add the explicit `awaiting_operator_acceptance`
lifecycle state. Required checks are executed by the runtime in a detached
worktree at the exact target revision; Chief-reported pass claims cannot
satisfy them. Human manual attestations are stored separately. Acceptance
responsibilities bind exact evidence IDs/revisions, and Product Owner
acceptance revalidates repository identity, target tip, markers, package
approval, submission revisions and candidate reachability. Product Owner
correction names evidence-backed completed tasks, reopens them as
`CHANGES_REQUESTED`, assigns new worker work, and preserves prior landed
intents and evidence without replaying them.

Schema 13 adds durable communications and receipts. `v2_send_communication`
requires a real V2 event and configured project recipient; the sender/project
idempotency key is unique. Runtime delivery (`pending`, `delivered`, `unknown`,
`failed`) and recipient receipt acknowledgment are separate authenticated
records. Unknown delivery remains unknown until an explicit runtime
reconciliation. No conversations, summaries, polling activation or
exactly-once external delivery are fabricated.

## Assignment F Checkpoint

`v2_role_context` is a read-only, authenticated context boundary. Chief,
Manager and Worker requests use separate role-specific projections from V2
SQLite records. Workers must identify an owned work responsibility; managers
must own the milestone planning responsibility; Chiefs require project access.
The context includes exact revisions and references for milestones, tasks,
responsibilities, submissions, reviews, evidence, events, repository and
governing documents. It excludes transcripts and raw logs. Fixed section
priority, a configurable bounded byte budget, an explicit `omitted` list and a
separate `critical_requirements` field preserve constraints under compaction.
No inference or provider configuration is involved.

Evidence: the real-daemon workflow tests Chief, Manager and Worker projections,
worker assignment isolation, repository/document references, critical criteria
and 512/1024-byte bounds. The protocol registry exposes `v2_role_context`.

Evidence: focused workflow and migration tests cover the corrected lifecycle,
detached verification, acceptance binding/revalidation, and outbox delivery,
unknown recovery, duplicate requests and recipient isolation. Focused command
and full-suite results are recorded below after the final run.

## Assignment D Checkpoint

Schema 11 adds immutable `milestone_verification_evidence` and
`milestone_acceptance_decisions`, and extends named responsibilities with
`acceptance`. `v2_verify_milestone` is an authenticated Chief operation that
binds the exact current approved package and decision, all accepted submission
revisions and their V2 `merged` intents, the repository identity and current
target snapshot, required passing checks, and optional passing manual tests.
It re-observes marker refs and candidate reachability rather than trusting a
recorded integration status or completed task.

Verification, Product Owner responsibility assignment, acceptance/correction,
milestone transitions, audit events and request receipts are transactional.
Product Owner acceptance is acknowledged, revision checked and authenticated;
only it produces `accepted`, enabling dependent milestone initiation.
Corrections retain prior evidence and decisions, reopen only named
evidence-backed completed tasks through new worker responsibilities, and never
replay landed intents. Automatic acceptance and autonomous progression remain
disabled.

Evidence: the real-daemon workflow in `tests/test_organization_workflow.py`
now covers two verified Git landings, evidence creation, missing/stale owner
authority, correction, evidence history, re-verification and final Product
Owner acceptance. Protocol registry and migration tests cover the new RPCs and
schema 11 startup/replay. Focused command: `PYTHONPATH=src
.venv/bin/python -m pytest -o addopts='' -q
tests/test_organization_workflow.py tests/test_runtime_protocol.py
tests/test_migration.py tests/test_milestone_v2.py`.

### Assignment D cost-first evidence

| Principles | Status and evidence |
|---|---|
| 1, 4, 5, 14 | Implemented and verified: verification, Git observation, persistence and acceptance are deterministic; the real-daemon fixture has no model credentials or paid path. |
| 2, 3, 10, 11, 13 | Architecturally supported or deferred: RPCs remain provider agnostic; no inference routing, external invocation, or budget-consuming path was added. Assignment E must not enable one implicitly. |
| 6, 7, 8 | Partially implemented: bounded exact IDs/revisions and one evidence batch avoid transcripts and duplicate work; event-triggered model activation and broader batching remain future work. |
| 9 | Implemented and verified: request receipts, immutable evidence, exact revisions, marker checks, and correction history prevent duplicate acceptance or unverified progression. |
| 12 | Partially implemented: verification results, rework/correction history and durable evidence are tracked; model tokens/cost and aggregate verified-output metrics remain outside D. |
| 15 | Implemented and verified: failed/missing/stale Git and check evidence fail closed, correction preserves history, and focused/full regression suites are required. |

### Assignment E cost-first evidence

| Principles | Status and evidence |
|---|---|
| 1, 4, 5, 9, 15 | Implemented and verified: outbox persistence, deduplication, delivery reconciliation, isolation and receipts are deterministic and require no model or paid service; focused tests cover duplicate, unknown, restart and authorization behavior. |
| 6, 7, 8 | Partially implemented: communications are explicit, bounded and tied to actual events; no polling or generated summaries are introduced. Broader event-triggered batching remains future work. |
| 2, 3, 10, 11, 13, 14 | Architecturally supported or deferred: communications do not select providers or invoke models; future activation must remain behind existing budget and authorization policy. |
| 12 | Partially implemented: delivery attempts, unknown outcomes and engineering evidence are durable; model cost/token accounting remains outside Assignment E. |

### Assignment F cost-first evidence

| Principles | Status and evidence |
|---|---|
| 1, 4, 5, 8, 15 | Implemented and verified: context is deterministic, bounded, read-only, provider-independent, omission-explicit and covered by role-isolation tests. |
| 6, 7 | Partially implemented: role-specific sections and fixed priorities support compact activation context; event-triggered batching remains deferred. |
| 2, 3, 10, 11, 13, 14 | Architecturally supported or deferred: no context operation invokes inference, selects a model, or consumes a paid budget. |
| 9, 12 | Partially implemented: exact durable references are included; context token/cost telemetry remains outside Assignment F. |

## Assignment C Checkpoint

Schema 10 links existing integration evidence to a durable V2 intent. The
exact approving Chief authorizes and runs local integration for an accepted
submission; the operator configures the fixed target branch and required
verifier through the project-bound `runtime_service` RPC. The runtime validates
local commit and base provenance and both source and landing file boundaries,
then verifies a detached merge candidate before committing a landing checkpoint.
A Git compare-and-swap uses the authorized old tip and writes a per-intent
marker; reconciliation requires that exact marker and candidate ancestry.
Evidence and task completion commit together. Unknown outcomes are observed,
never blindly retried; the milestone remains in `verification`.

The real-daemon test lands two exact worker commits with actual Git changes and
checks parents, file contents, command exit code, marker and observed target.
The failure suite covers repository substitution, missing or invalid objects,
incorrect base, stale approvals, unauthorized files, conflict, failed or dirty
verification, checked-out targets, branch races, duplicate/legacy paths,
suspension and abrupt process exit on both sides of the Git ref transaction.
Focused D/E/F workflow, protocol and migration command: **56 passed**. Full
hermetic runtime suite: **667 passed**. Neither
fixture repositories nor fixture refs were pushed. No model or worker adapter
was used in the workflow.

See [the handoff](milestone-v2-implementation-handoff.md) for schema and RPC
contracts, recovery and operator limits, and the current per-principle
cost-first report. Production work remains intentionally unstarted.

## V2 foundation checkpoint

| State | Evidence |
|---|---|
| Implemented | Schema 6/7; authenticated and revision-checked milestone lifecycle through `executing`; durable planning, work, review, and consolidation responsibilities; exact-revision submissions, corrections, acceptance, and consolidation inputs. Later milestone transitions remain disabled. |
| Verified | 124 focused tests at the lifecycle increment, 60 focused tests at the workflow increment, and 648 tests in the final full hermetic suite (`PYTHONPATH=src .venv/bin/python -m pytest -o addopts='' -q`). The real daemon fixture uses two workers, separate credentials, isolated Git/SQLite, and no inference. |
| Committed | `e7cb233` lifecycle and `f1b5398` responsibilities and reviews. |
| Pushed | Both runtime commits on `origin/feature/milestone-v2`. Dashboard branch/worktree unchanged in this assignment. |
| Deployed | No. No production DB migration, service restart, credential/model change, inference enablement, integration opt-in, or ForgeCAD work. |
| Manually accepted | No. No deployed runtime was exercised for operator acceptance. Worker-deliverable acceptance in a fixture is not milestone or production acceptance. |

See [the implementation handoff](milestone-v2-implementation-handoff.md) for
RPC examples, invariants, test instructions, all 15 cost-first principle
statuses, and dependency-ordered follow-up assignments. Sections below retain
the historical audit and implementation record; unresolved statements there
describe the state before this checkpoint.

## Assignment A checkpoint: Manager consolidation

Assignment A is implemented and independently verified on the development
branch. Schema 8 adds the immutable `consolidated_packages` record and keeps
the existing responsibility, task, deliverable, decision, event, and request
receipt tables authoritative. `v2_consolidate_deliverables` is an authenticated
Manager mutation. It requires the acknowledged current consolidation
responsibility, projects the exact accepted submission/decision set in the same
`BEGIN IMMEDIATE` transaction, rejects empty coverage, unmet required
deliverable scope, incomplete non-cancelled work, and all-cancelled batches,
then records the package, completes the Manager responsibility, advances
`executing` to `engineering_review`, and assigns the exact milestone Chief.
The package and handoff replay through the original request receipt; immutable
package evidence is not rewritten. The Chief handoff can only be acknowledged
by the server-bound exact Chief owner. No integration, acceptance, progression,
model invocation, production migration, deployment, or ForgeCAD work was
introduced.

Evidence: `tests/test_organization_workflow.py` exercises the real daemon
`POST /v1/rpc` boundary with isolated SQLite and Git fixtures, including
package replay, exact accepted revisions, required-scope and all-cancelled
rejection, Chief ownership, and lifecycle handoff. The focused command passed
61 tests:
`PYTHONPATH=src .venv/bin/python -m pytest -o addopts='' -q
tests/test_organization_workflow.py tests/test_runtime_protocol.py
tests/test_migration.py tests/test_milestone_v2.py`.

### Assignment A cost-first evidence

| Principle | Status | Evidence or follow-up |
|---|---|---|
| 1 | Implemented and verified | `organization.py` performs package validation and persistence deterministically; the daemon workflow uses no model. |
| 2 | Architecturally supported but not implemented | The RPC and package contract contain no provider or model dependency; local-model activation remains future work. |
| 3 | Deferred to a specific future phase | External inference remains disabled; future progression must bind to existing budget policy. |
| 4 | Implemented and verified | Isolated daemon fixture runs with `workers: []` and no model credentials. |
| 5 | Implemented and verified | `v2_consolidate_deliverables` is deterministic and never dispatches inference. |
| 6 | Architecturally supported but not implemented | Durable responsibility and event records exist; event-triggered activation remains future work. |
| 7 | Partially implemented | One bounded accepted-set projection is committed as one package; broader decision batching remains future work. |
| 8 | Partially implemented | Package stores bounded IDs, scope, limitations, and verification proposals rather than histories or transcripts. |
| 9 | Implemented and verified | Request receipts, acknowledged-owner checks, exact revisions, immutable package rows, and replay tests prevent duplicate consolidation. |
| 10 | Architecturally supported but not implemented | The new RPC and schema are provider/model agnostic. |
| 11 | Deferred to a specific future phase | Lowest-cost model routing is outside Assignment A. |
| 12 | Partially implemented | Package, submission, decision, correction, cancellation, and event evidence are durable; inference and verified Git-output metrics remain future work. |
| 13 | Deferred to a specific future phase | No new inference or spending path is enabled; progression must bind budget controls later. |
| 14 | Implemented and verified | No escalation or paid fallback path exists in the deterministic consolidation workflow. |
| 15 | Implemented and verified | Focused RPC, migration, lifecycle, authorization, rollback, replay, and immutable-evidence tests pass. |

## Assignment B checkpoint: Chief review

Assignment B is implemented on top of the corrected Assignment A contract.
Schema 9 adds package bindings to responsibilities, state-scoped milestone
responsibility uniqueness, and immutable `package_review_decisions`. The Chief
can read only the exact package bound to an assigned or acknowledged Chief
responsibility. Chief approval or correction names the exact package ID and
revision and is applied transactionally with the decision, responsibility
completion, lifecycle event, and next handoff. Approval advances the milestone
to `verification`; correction preserves the prior package and decision, returns
the milestone to `executing`, and assigns a new consolidation responsibility to
the prior Manager. A subsequent package receives a new immutable package
revision and a new Chief review responsibility. No Git integration or artifact
content verification is claimed.

Evidence: the real-daemon workflow in `tests/test_organization_workflow.py`
covers exact-set duplicate/foreign rejection, rollback during consolidation
handoff, package and review-decision immutability, Chief package access, stale
package rejection, correction, revised consolidation, and approval to
`verification`. Focused and full-suite command results are recorded below.

Verification results: the focused command passed 61 tests and the full
hermetic runtime suite passed 649 tests in 1m53s.

### Assignment B cost-first evidence

| Principle | Status | Evidence or follow-up |
|---|---|---|
| 1 | Implemented and verified | Chief package reads and decisions are deterministic database operations with no model invocation. |
| 2 | Architecturally supported but not implemented | Principal-bound RPCs remain provider agnostic; local-model activation is outside B. |
| 3 | Deferred to a specific future phase | No external inference or paid invocation is added. |
| 4 | Implemented and verified | The real-daemon workflow runs with isolated SQLite/Git fixtures and no worker/model credentials. |
| 5 | Implemented and verified | Chief review does not dispatch inference or change model configuration. |
| 6 | Partially implemented | Review is triggered by durable package handoff; autonomous event activation remains future work. |
| 7 | Partially implemented | Package-level review batches accepted deliverables; broader event batching remains future work. |
| 8 | Implemented and verified | Chief access is bounded to exact package IDs/revisions and excludes transcripts and repository contents. |
| 9 | Implemented and verified | Exact package references, request receipts, unique open responsibilities, immutable decisions, stale checks, and replay are tested. |
| 10 | Architecturally supported but not implemented | No provider or model assumptions enter the Chief review contract. |
| 11 | Deferred to a specific future phase | Cost-based model routing is not part of B. |
| 12 | Partially implemented | Package/review/correction evidence and revision history are durable; inference and verified Git-output metrics remain deferred. |
| 13 | Deferred to a specific future phase | No budget-consuming path is enabled. |
| 14 | Implemented and verified | There is no slower-cheaper to expensive-model escalation path. |
| 15 | Implemented and verified | Focused real-daemon tests cover authorization, stale revisions, rollback, immutable evidence, correction, replay, and final approval. |

## Development baselines

* Runtime V2: `feature/milestone-v2`, worktree `/tmp/opencode/dab-milestone-v2`,
  based on `main` at `58f30dc`. The original runtime checkout has unrelated
  uncommitted work and an earlier copy of the ownership guard; it is preserved.
* Dashboard: `feature/engineering-control-center`, worktree
  `/home/nmc220/code/DistributedAgentBridge-dashboard`, based on `38841b7`.
  This branch diverges from runtime `main`; do not merge them implicitly.
* Deployment worktrees are not proof of the running revision. Running
  revisions and production database identity remain unverified.

## Independently verified safeguards

* Runtime `694c032` rejects nonexistent or cross-project milestone task
  associations and preserves legacy null associations. The task, principal
  workflow and manager lifecycle suites passed (55 tests) in the isolated
  worktree using `PYTHONPATH=src`. This is not the full Phase A domain model.
* The isolated V2 branch contains an additive schema-v5 milestone field
  migration and domain round-trip tests. Migration startup serializes the v5
  column changes, and tests cover v4 data retention, partial migration replay,
  concurrent v5 migration, and malformed list input. Existing earlier-version
  migration locking remains a separate concern. Declared evidence requirements
  fail closed in the existing milestone status/principal path until evidence
  gates are implemented; unsupported acceptance policies are rejected. This
  does not establish a new milestone lifecycle or verified acceptance.
  The full hermetic suite passed using an isolated worktree virtual environment
  and isolated test databases. The first run lacked the worktree `.venv` and
  failed subprocess setup; it was rerun after fixing the test environment.
* Dashboard `34597fc` binds Chief Engineer prompts to the selected project's
  existing session association. Dashboard backend tests passed.
* Dashboard `5d4c9da` records an unknown outcome before external prompt
  delivery, reports partial stop outcomes, and upgrades the service-worker
  shell cache. The focused dashboard/backend/browser run passed 36 tests;
  service-worker unit tests passed 4. Prompt safety is at-most-once per
  idempotency key, not exactly-once external delivery. The dashboard and
  runtime branches were pushed; neither change has been deployed or manually
  accepted. Full dashboard suite and deployed-browser upgrade remain unverified.
* Dashboard `4b42d14` scopes session history requests to navigation identity
  and ignores stale responses. The complete browser-flow test file passed
  (12 tests). Historical pagination ordering and deployed-browser acceptance
  still require verification.

## Earlier remaining-work assessment

Browser acceptance and remaining history-pagination checks are still required.
Complete the Phase A migration and lifecycle, then workflow, communications,
UI, acceptance, progression and the isolated end-to-end phases in
`milestone-organization-design.md`. Record per-principle cost-first evidence
for each completed phase. Do not treat a recorded merge as verified landing,
or assign historical data fabricated milestones or acceptance evidence.
Production migration and coordinated deployment require separate approval.

An isolated communications prototype was reviewed and not integrated: it
does not yet implement delivery/acknowledgment or role authorization. Passing
its 27 isolated tests is not evidence of the required complete handoff workflow.

## Independent Review: Required Corrections

The review of `7db6c26` identified three unresolved architectural boundaries.
They are implementation requirements, not claims about current protection:

1. Introduce an explicit durable distinction between historical legacy
   milestones and newly managed V2 milestones. New V2 milestones must fail
   closed even when no deliverable or verification requirements were supplied:
   lifecycle, review, actual integration evidence, and policy-specific
   acceptance must all be verified. Retain legacy records and compatibility
   without allowing callers to select legacy mode to bypass V2 guards.
2. Replace the unconditional `TaskStore.update_milestone_status` write with
   one authoritative transactional transition boundary. It must enforce
   source and target state, authenticated actor/project/role authorization,
   current evidence revision and all transition-specific guards, recording
   the transition and audit event atomically. All internal and external paths
   must use the same boundary; caller-provided identity strings are not
   authentication. Test concurrent transitions, stale evidence, direct internal
   calls, unauthorized roles, restart and legacy compatibility.
3. Add durable role responsibilities with explicit assignment, ownership,
   acknowledgment, handoff and completion history. The milestone `owner`
   field is descriptive metadata, not proof of a role assignment or receipt.
   Role queues must project those authoritative records, not infer assignments
   from task state or the milestone owner.

The Phase B worker's read-only projection (`agent-bridge/job-3d3900c0f7c6`)
was independently reviewed and its 21 focused tests passed, but it was not
integrated. It infers responsibility from task states and milestone metadata,
can disclose cross-project dependency IDs, has no stable bounded pagination or
consistent snapshot, and is not exposed through an authorized runtime API.
Implement assignments and isolation first, then derive queues from them; do
not present the prototype as an authoritative work queue.

The legacy/V2 classification worker (`agent-bridge/job-45bbb01a9ffe`) was
reviewed and not integrated. Its focused migration/classification/principal
tests passed, but review found new milestones still routed through legacy
creation, direct completed-V2 insertion, a rejected update leaving a write
transaction open, and null/empty classifications potentially bypassing or
disrupting the guard. It also does not provide an authenticated transition
boundary. Its worktree is retained for reference.

The direct legacy store status writer now atomically rejects `done` for
declared evidence requirements, with a regression test that also verifies a
second connection can write after rejection. This is a narrow backstop, not
V2 classification, role authorization, or an acceptance gate. The full
hermetic suite passed after this change. The existing runtime transport
authenticates a shared bearer token (`runtime/transport.py`); it does not
establish distinct authenticated engineering-role identities. A trustworthy
identity binding must precede role-specific authorization.

## Principal Authentication Increment

The isolated runtime now accepts optional server-owned credential bindings via
`--principal-credentials` or `AGENT_BRIDGE_PRINCIPAL_CREDENTIALS`. The JSON
file must be a regular file owned by the runtime user with no group/other
permissions; symlinks are rejected. It contains a list of objects with exactly
`token`, `principal_id`, `role`, and `projects` (an explicit list of project
IDs). Provision unique high-entropy tokens out of band, never commit them;
changes require a runtime restart. Supported roles are `product_owner`,
`chief_engineer`, `engineering_manager`, `worker`, and `runtime_service`.
An empty project list grants no project access. Identity and grants are bound
by the server, independent of model names or caller-supplied role labels.

The transport carries the bound principal into principal-only RPC handlers.
`v2_chief_roadmap` authorizes a Chief Engineer and project; `v2_manager_project`
authorizes an Engineering Manager and project. These are read-only bootstrap
operations, not the V2 milestone workflow. Principal credentials cannot call
legacy operations and the legacy shared token cannot call principal-bound
operations. `runtime.identity.authorize` also supports an explicit assignment
owner check, but there are no authoritative assignments to apply it to yet.
Session binding, credential rotation without restart, responsibility lifecycle,
and enforcement of V2 invariants across legacy mutation paths remain undone.
The existing legacy token remains powerful within the legacy API; do not
interpret this increment as V2 mutation isolation or deploy it as such.

The full hermetic suite and focused runtime identity, transport, protocol and
daemon tests passed in the isolated worktree. No production credentials or
services were modified. Cost-first principles 1 and 15 are evidenced by the
deterministic code and regression tests; this increment does not change or
independently establish compliance with principles 2-14. Per-principle phase
reporting remains required when a phase is completed.
