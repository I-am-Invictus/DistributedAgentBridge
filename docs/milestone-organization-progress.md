# Milestone Organization Implementation Progress

Status: in progress. No production migration or deployment has been performed.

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

## Remaining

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
