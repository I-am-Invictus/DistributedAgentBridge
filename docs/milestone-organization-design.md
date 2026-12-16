# Milestone-Driven Engineering Organization: Audit and Design

Status: proposed design, not an implemented or deployed feature. The P0
session workspace corrections are a prerequisite to the larger rollout.
No existing records should be reclassified as verified on the basis of this
document.

## Existing authority and gaps

The bridge runtime database is the authoritative store for projects,
milestones, tasks, dependencies, attempts, reviews, integrations, and events
(`src/agent_bridge/storage.py`). It also stores manager decisions and
principal packets and responses. A milestone currently has a project, title,
plan reference, and one of four statuses. A task can reference a milestone,
but general task creation does not enforce same-project membership. Existing
tasks may legitimately have no milestone.

`src/agent_bridge/models.py` separates the task lifecycle from jobs: a
successful job enters task review rather than completing the task. Manager
decisions and principal responses already provide bounded review and planning
interfaces. The manager dispatcher consumes durable events for hierarchical
projects. The integration executor provides staged verification and landing
when explicitly enabled. These mechanisms must be extended, not replaced by a
second task database.

Important limitations to address before treating milestones as gates:

* Milestone status updates do not currently enforce a transition graph, and
  principal acceptance does not deterministically verify all member work.
* A record-only `merged` integration can complete a task without proof of Git
  landing. Distinguish this from executor-verified landing in all new gates.
* A manager decision or principal response can be persisted before all its
  effects are applied. Existing unique decision slots do not alone guarantee
  crash-safe application.
* Existing events are durable but are not a complete event-sourced history of
  every entity. Do not invent communications from task transitions.
* Identity strings in engineering decisions are not themselves authenticated
  principals. Authorization must derive from the authenticated caller and
  runtime-owned role assignment, not a caller-supplied role name.
* Schema version 4 migrations are forward-only, and older runtimes reject a
  newer version. Foreign keys cannot be presumed enforced for historical data.

Relevant implementation seams include `tasks.py`, `taskstore.py`,
`manager/dispatcher.py`, `manager/decisions.py`,
`manager/principal_service.py`, `integration.py`, and `runtime/protocol.py`.
The dashboard is a separate checkout; its current uncommitted session changes
must be preserved and reconciled before editing those same files.

## Target domain and migration

Extend the existing milestone record with objective, scope, exclusions,
priority/order, owner, acceptance policy, requirements, revision and timestamps.
Use normalized milestone dependency edges, evidence references, and append-only
decisions where independent querying or history is needed. Extend existing task
records with ownership, responsibility, priority and evidence requirements;
retain attempts, reviews and integrations as their existing authoritative
records. Add immutable revision-bound deliverable and consolidated-package
records, linking reviews to the exact deliverable and attempt. Store document
and Git references, not copies of entire repositories.

Introduce durable responsibility and communication records only for concepts
not already represented by tasks, reviews, integrations or events. Queue views
must project authoritative responsibilities and their owners, not independently
maintain duplicate task statuses. Communications must originate from actual
submitted messages or handoffs, reference their source, and have unique delivery
keys and durable processing/acknowledgment state. An activity feed may link an
existing event but must not render it as a conversation that never occurred.

Use an additive, replay-safe versioned migration. Inventory orphan references,
cross-project associations, statuses, open integrations and record-only merges
on an offline copy first. Preserve null milestone IDs as legacy/unclassified;
do not fabricate milestone associations or completion evidence. Retain legacy
milestone status and distinguish legacy `done` from newly verified acceptance.
New milestone-scoped rules apply to newly created engineering work, with an
explicit compatibility path for historical records and existing clients rather
than silently rewriting them. Cross-project links and cycles must be rejected
at the service boundary, including when database foreign keys are unavailable.

Take and verify a consistent database backup before a separately approved
runtime cutover. Test upgrades from every supported schema, interrupted migration
replay and newer-schema rejection. Rollback requires stopping all writers and
restoring a verified pre-upgrade backup with the corresponding binary; this
loses post-backup writes unless a separately tested export/replay procedure is
available. Do not run old and new writers against the same upgraded database.

## Lifecycle and responsibility

For newly managed milestones use the following guarded transitions, recorded
with actor, reason, evidence revision, and timestamp in the same transaction as
the state change:

| From | To | Authority and guard |
| --- | --- | --- |
| planned | ready | Chief Engineer; scope and dependencies valid |
| ready | planning | Chief Engineer; project authorized, dependencies accepted, active-milestone policy satisfied |
| planning | executing | Engineering Manager; bounded assignments and ownership established |
| executing | engineering review | Engineering Manager; required deliverables reviewed and consolidated |
| engineering review | verification | Chief Engineer; package approved at its exact revision |
| verification | awaiting operator acceptance | Runtime after required verification and integration evidence, for manual or explicit-decision policies |
| verification | accepted | Runtime only for automatic policy after all engineering, verification, authorization and integration guards pass |
| awaiting operator acceptance | accepted | Product Owner accepts the exact current evidence package |
| awaiting operator acceptance | executing | Product Owner requests corrections or reports a defect; retain decision and evidence |

An authorized operator may suspend or cancel a nonterminal milestone; a
responsible engineering role may block one with a recorded reason. Resuming a
blocked or suspended milestone requires an explicit authorized action and
revalidation of the saved prior state and current guards. Deferral remains at
the acceptance gate. Do not automatically resume a suspended project. For the
default single-active policy, claim the project execution slot atomically;
explicit parallel policy must define a limit and still enforce dependencies.

Task states remain distinct from job states. A worker submits an immutable
attempt/revision-specific deliverable; the Engineering Manager records an
acceptance or correction request against it. Corrections produce a new
submission, preserving earlier decisions. A Chief Engineer reviews a meaningful
consolidated package, not every minor task. Integration and verification are
separate evidence-bearing responsibilities; a job success or a record-only
merge is not evidence of verified landing. Roles and next actions come from
durable assignments and guards, not guesses based on model activity.

## Authorization, activation and recovery

Authenticate at the dashboard and runtime boundaries, bind project and session
ownership, and authorize each mutation against project access and a
runtime-controlled role. Preserve CSRF/origin checks, repository/worktree
boundaries, suspension, stop controls, integration opt-in, and existing model
and external-inference configuration. The Product Owner controls product
decisions and acceptance; the Chief Engineer directs milestones and reviews
packages; the Engineering Manager decomposes, assigns, reviews and coordinates;
workers submit only their assignments. No worker-to-Chief shortcut may silently
bypass manager review.

Use event-triggered, bounded activation rather than conversational polling.
Transactionally persist state changes, outbox messages and idempotency keys;
claim work using compare-and-set or unique constraints. Record decision
application progress per effect so restart can reconcile incomplete decisions
without reapplying completed effects. A transactional outbox alone cannot make
an external inference call or Git operation exactly once: use stable upstream
idempotency where available, persist unknown outcomes, reconcile against
authoritative external evidence, and escalate when the result cannot be proven.
Reconcile Git landing separately from database finalization and never retry a
potentially landed merge blindly. Bound retries and correction loops and
escalate exhausted or ambiguous cases.

Next-milestone eligibility requires accepted predecessor evidence, project and
milestone authorization, no suspension, capacity and budget, and all relevant
integration policies. Atomic initiation keys and assignment keys prevent
duplicate progression. No acceptance gate may be bypassed on restart.

## Context and dashboard

The Chief Engineer receives the roadmap, requirements, constraints and relevant
historical summaries; the Engineering Manager receives the active milestone,
dependency and task inventory, availability and review evidence; workers
receive only their assignment, interfaces, constraints, criteria and relevant
feedback. Include durable document references, explicit truncation indicators,
and measured token/context use where available. Preserve architectural
constraints even when compacting. Never transmit full histories by default.

The project overview should derive progress from accepted required work, not
cancelled tasks or job completion. Roadmap, queues, task flow and activity
views should display ownership, waiting reason, next action, actual review and
integration evidence, and links to sessions and documents. Show configured
model, endpoint availability, active assignment and observed session activity
as separate facts. Acceptance requests bind objective, delivered functionality,
integrated revision, verification, limitations, exact manual tests, expected
outcomes, documents and criteria to a package revision.

New views must not reconstruct the session composer on polling. Preserve DOM
identity, cursor, scroll anchoring, pagination, role navigation, restoration,
and document viewing; navigation must never invoke inference. Keep raw events
and logs separate from real engineering communications.

## Phases and verification gates

1. **P0 prerequisite:** reconcile the dashboard's existing uncommitted session
   work, then verify project/session authorization, ambiguous prompt delivery,
   truthful partial stop outcomes, navigation races, history pagination and
   scroll/composer stability. Exact-once external delivery requires upstream
   support; otherwise expose and reconcile unknown outcomes.
2. **A:** additive domain migration, explicit legacy handling, lifecycle and
   ownership guards, with migration and authorization tests.
3. **B:** revision-bound submissions, manager review/corrections, consolidated
   packages and queues; test role enforcement, recovery and duplicate claims.
4. **C:** durable real communications and bounded role-specific context; test
   outbox redelivery, unknown outcomes, context truncation and budget evidence.
5. **D:** dashboard views and browser tests, including P0 regression tests and
   screenshots; no production runtime mutation through navigation.
6. **E:** revision-bound acceptance and bounded progression; test stale
   decisions, policy guards, suspension, retries and concurrent initiation.
7. **F:** isolated hierarchical two-worker scenario including correction,
   consolidation, review, authorized integration, manual acceptance and next
   eligibility. Exercise restart, duplicate delivery, rejection and unavailable
   workers. Do not use active ForgeCAD execution for the scenario.

Each implementation phase must document evidence for all 15 principles in
`docs/cost-first-orchestration.md`; no compliance is claimed by this design.
Run unit, integration, migration, authorization and browser tests as applicable,
and report limitations rather than inferring production behavior from fixtures.
Commit and push only completed, independently verified phases. Production
runtime schema deployment requires a separate coordinated approval; no model
assignment, inference or autonomous integration policy is changed by this plan.
