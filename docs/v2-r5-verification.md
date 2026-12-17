# V2 R5 Independent Verification

## Scope And Starting Point

This verification used a dedicated worktree and branch:

- Worktree: `/tmp/opencode/dab-r5-verification`
- Branch: `feature/v2-r5-verification`
- Starting revision: `4dd81a9` (`Integrate autonomous V2 R5B workflow`)
- Integrated source: pushed `origin/feature/milestone-v2` at the same revision

`4dd81a9` contains the R5A live handoff and R5B autonomous workflow commits.
The available R1-R5 documents and integrated source/tests were inspected. No
real model, paid fallback, production service, shared editable installation,
dashboard, or inference configuration was used.

The isolated environment is `.venv` inside this worktree. The parent test
process imported `/tmp/opencode/dab-r5-verification/src/agent_bridge`, and
process fixtures launched the same worktree `.venv/bin/python` with cwd set to
this checkout. No shared development environment was modified.

## Method And Results

The reported baseline was 750 passing tests. Collection in the verification
environment found 752 tests after two new regression tests were added. Final
results before branch integration were:

```
752 passed, 0 failed, 0 skipped, 0 deselected
```

`git diff --check` passed. Focused R5 tests, the autonomous fixture, recovery
tests, VerifiedGit tests, runtime verification/acceptance tests, R1-R4 tests,
process integration tests, and the complete suite passed.

The process-level autonomous daemon fixture passed independently. It used fake
loopback OpenCode endpoints and a disposable repository; the fake worker made
the actual candidate commit in a runtime-provisioned worktree and the runtime
performed manager review, durable integration, landing, and verification.

## Autonomous Fixture Evidence

The in-process full fixture starts one authorized Chief turn. It does not call
intermediate lifecycle RPCs or seed engineering state. The fake adapter only
returns bounded action JSON and creates disposable Git commits; all lifecycle,
authorization, scheduling, handoff, integration, and verification effects are
runtime operations.

Observed sequence:

1. Chief action receipt creates the milestone.
2. Chief continuations advance `planned -> ready -> planning`.
3. Manager acknowledges and starts execution.
4. Worker A and Worker B acknowledge and run concurrently in independent
   exact-base worktrees.
5. Both workers produce candidate commits and submissions.
6. Manager corrects Worker A and accepts Worker B.
7. Worker A submits revision 2; Manager accepts it.
8. Manager consolidates the exact current two-submission set.
9. Chief corrects package revision 1.
10. Manager creates package revision 2; Chief approves that exact package.
11. Runtime creates two durable integration intents, lands both in deterministic
    submission order, and runs the configured verification command.
12. Runtime records verification and creates the Product Owner acceptance
    responsibility.
13. The test explicitly acknowledges and accepts as Product Owner. No next
    milestone is automatically initiated.

The fixture reported 25 bounded model activations: Chief 7, Manager 12,
Worker A 4, and Worker B 2. It produced three immutable submissions (Worker A
revisions 1 and 2, Worker B revision 1), two merged integration rows, and a
runtime verification result bound to the final delivery tip.

The final acceptance step is intentionally manual. It is not evidence of
automatic acceptance.

## Confirmed Invariants

- One action receipt is bound to one activation, exact responsibility revision,
  project, principal, role, and runtime lease generation.
- Invalid or ambiguous model output is not automatically retried.
- Chief continuations use stable source-action origins; responsibility
  continuations use the acknowledged responsibility revision.
- Activation claims and capacity are ledger-controlled; terminal activation
  releases capacity and concurrent workers remain independent.
- Handoffs and communications are derived from committed events, have stable
  idempotency identities, and keep creation, delivery, and acknowledgement
  distinct.
- Event cursor advancement follows the event effect. Replay returns the same
  communication or durable lifecycle effect.
- Integration is package/submission/base/target bound, operator configured,
  lease fenced, staged, fast-forward landed, and never remote-pushed or
  force-updated.
- Runtime verification is distinct from model evidence and records actual
  command status, output, revision, and merge marker. Autonomous delivery is
  fail-closed without a configured verification command or a passing result.
- Product Owner authorization, evidence revision, delivery target, and
  verification evidence are required for acceptance. Acceptance does not start
  a subsequent milestone.
- Authenticated project grants filter projections and operations. Projection
  reads do not invoke inference and expose bounded pagination.

## Confirmed Defects And Fixes

### Continuation cursor loss

`EngineeringHandoffCoordinator` previously logged a continuation dispatch
exception and advanced the event cursor. A missing binding, temporary dispatch
failure, or lease/capacity conflict could therefore strand otherwise eligible
work permanently. Continuation scheduling now returns success/failure and the
cursor remains before the event on failure, allowing deterministic replay.

Regression: `test_failed_continuation_keeps_event_cursor_for_recovery`.

### Stale lease action application

Action application checked the activation generation but not current lease
ownership after the execution result became terminal. A runtime that lost its
lease in that interval could apply a stale lifecycle mutation. The action gate
now requires both exact generation and current lease ownership.

Regression: `test_completed_activation_cannot_apply_after_lease_loss`.

### Final verification lease fence

Automatic delivery checked the lease before integration but not immediately
before creating milestone verification evidence after the final landing. A
takeover at that boundary could let the stale runtime create verification and
Product Owner state. A final ownership check now fences verification.

### Unconfigured handoff behavior

Pending communication for an unbound Product Owner is valid in the autonomous
fixture because acceptance remains an explicit operator action. Unconfigured
non-Product-Owner recipients continue to produce no fabricated delivery. The
condition is now explicit and limited to autonomous projects, preserving the
existing non-autonomous projection contract.

## Recovery And Concurrency

Existing recovery coverage passed for activation reattachment, settled and
unlocatable sessions, cancellation, stale lease generations, cursor replay,
duplicate communications, duplicate integrations, restart reconciliation,
integration serialization, failed verification, timeout, conflict, suspension,
and target mutation. The autonomous fixture verified concurrent worker
execution and capacity release through the full workflow.

The added failure-injection coverage verifies event cursor preservation across
continuation dispatch failure and lifecycle mutation fencing after lease loss.
The Git intent/marker boundary and process restart tests verify that a landed
authorized candidate is not blindly reintegrated. No production crash test or
real OpenCode ambiguity test was claimed here.

## Transport Warning Investigation

The reported HTTP `ConnectionResetError` was not reproduced in the isolated
process integration suite. All process daemon, restart, MCP stdio, and
autonomous loop tests passed, including graceful SIGTERM shutdown. The test
client already treats startup connection refusal as a readiness race, while
the daemon fixture waits for clean process termination. There is therefore no
evidence in this revision of an unresolved runtime transport defect and no
exception suppression or transport workaround was added.

## D2 Readiness

D2 can use the authenticated runtime operations and read-only projections for
roadmap/milestone state, principals and bindings, responsibilities and exact
activation observations, tasks/submissions/reviews, communications, packages,
integration evidence, verification evidence, acceptance readiness, and manual
acceptance/correction operations. `v2_start_chief_turn` is the authorized
Chief initiation boundary; intermediate engineering RPCs are not required for
the autonomous path.

Projection data is bounded and project-grant filtered. Credentials and live
endpoint bindings remain server-side. Model/session fields are observed values
and are not inferred from aliases or physical hosts. Read-only operations do
not trigger inference.

Verified for D2: the existing authenticated protocol surface is sufficient for
the dashboard control and read paths. Not verified: production dashboard
behavior, real Worker B connectivity, OS-level role isolation, credential
isolation, and production capability policy.

## Cost-First Compliance

The verified paths create handoffs, communications, recovery effects, Git
intents, integration, verification, and projections deterministically without
inference. Model activations are single bounded actions with role-specific
context; duplicate activations, handoffs, integrations, and verification use
durable identities. No paid fallback or automatic escalation was enabled, and
usage values were not fabricated. Invalid output is not retried automatically;
correction loops are bounded by immutable revisions and lifecycle guards.

## Remaining Prerequisites

No deployment was performed. Before production use, independently validate
real Worker B connectivity, endpoint registration, credential and OS-level
worktree isolation, role-specific capabilities, operator lease deployment,
configured target/verification commands, and live transport behavior. The
fake-adapter result must not be treated as real-model validation.
