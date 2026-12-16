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
