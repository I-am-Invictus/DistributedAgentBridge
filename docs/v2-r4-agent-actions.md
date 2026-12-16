# V2 R4 Engineering Actions

Status: implemented on `feature/v2-r4-agent-actions`; this increment stops at
engineering action application and candidate validation. It does not perform
handoffs, verified integration, Product Owner acceptance, or automatic
milestone progression.

## Architecture

`ActivationCoordinator` remains the only live execution coordinator. A terminal
successful adapter observation is first persisted by `ActivationLedger` as a
completed activation. `EngineeringActionProcessor` then parses exactly one
bounded JSON object and invokes an existing `Organization` lifecycle command.
It does not expose an RPC proxy, shell command, database mutation API, or
parallel lifecycle.

The ordering is:

1. OpenCode reports a terminal observation for the persisted session.
2. The coordinator checks that the observation session ID equals the activation
   session ID and commits the bounded execution outcome.
3. The processor validates the action object and exact activation binding.
4. The lifecycle command commits its existing request receipt, state changes,
   and events in its normal transaction.
5. The processor records `v2_action_receipts` and an action event.
6. The coordinator issues the existing post-commit scheduler wakeup.

The lifecycle mutation and action receipt are not one SQLite transaction. If a
process stops between them, the stable action request ID is recovered from
`organization_requests` and the receipt is written without repeating the
mutation. A failed or malformed action is durably rejected and never repaired
or retried through inference.

## Action Protocol

The model receives `{version: 1, kind, payload}` and must return one JSON
object, with no prose, array, unknown envelope keys, or unknown payload keys.
The output budget is 6,000 characters. An output ending in `...` or containing
`...[bounded]` is rejected as truncated. The runtime supplies the project,
principal, role, responsibility, revisions, activation, lease generation,
request ID, and repository binding; model identity claims never establish
authorization.

Supported action kinds and payloads:

```json
{"version":1,"kind":"create_milestone","payload":{"title":"Parser","objective":"Validate CSV","scope":["parser"],"exclusions":[],"required_deliverables":[],"verification_requirements":[],"priority":1,"depends_on":[]}}
```

```json
{"version":1,"kind":"advance_milestone","payload":{"milestone_id":"ms-1","expected_revision":1,"target":"ready","reason":"Scope reviewed"}}
```

```json
{"version":1,"kind":"start_execution","payload":{"expected_milestone_revision":3,"assignments":[{"worker_id":"worker-a","title":"Fixture","spec":"Add the fixture","acceptance_criteria":["test passes"],"authorized_files":["tests/test_fixture.py"],"max_revisions":3}]}}
```

```json
{"version":1,"kind":"submit_deliverable","payload":{"responsibility_id":"resp-1","artifact_ref":"git:0123456789012345678901234567890123456789","git_base":"abcdefabcdefabcdefabcdefabcdefabcdefabcd","summary":"Added the fixture"}}
```

Other supported payloads are `acknowledge_responsibility` with
`responsibility_id`, `review_deliverable` with `responsibility_id`,
`submission_id`, `verdict` (`accept` or `correct`) and bounded `feedback`,
`consolidate_deliverables` with the exact accepted IDs, scope coverage,
limitations, and verification, and `review_consolidation` with the exact
responsibility, package ID/revision, verdict (`approve` or `correct`), and
feedback.

The runtime derives action identity as `<activation_id>:0`. A replay with the
same payload returns the original result. A changed payload conflicts. One
action per activation is intentional; batches and partial action sequences are
not accepted.

## Authorization Matrix

| Role | Allowed actions |
|---|---|
| Chief Engineer | create milestone, ready/initiate milestone, review exact Manager package |
| Engineering Manager | acknowledge planning/review/consolidation, start bounded execution, review exact Worker submission, consolidate exact accepted submissions |
| Worker | acknowledge assigned work, submit a validated candidate commit |
| Product Owner | none in R4; acceptance remains an authenticated lifecycle command |
| Runtime service | none; it schedules and persists but does not impersonate an engineering role |

Each responsibility action must match the activation's project, principal,
role, responsibility ID, responsibility revision, current owner, open state,
and current milestone state. The current project must not be suspended, and
the activation must be completed under the current runtime lease generation.
Stopped, superseded, failed, ambiguous, stale, cross-project, wrong-session,
and wrong-principal results are rejected.

## Worker Isolation And Git

`WorktreeManager.create_for_assignment` provisions a deterministic detached
worktree at an exact 40-character base commit. It reuses an identical durable
mapping, rejects conflicting mappings, keeps the worktree root outside the
repository, and does not require or alter the operator checkout's cleanliness.
Independent assignment IDs therefore receive independent paths. This is
worktree isolation, not an OS sandbox: the deployment still needs a capability
restricted worker process and OS-level role isolation.

Worker submission validation requires an actual commit and exact submitted base
as its sole parent. The object must exist in the authorized project repository,
and the changed paths must be non-empty and within the task's authorized file
scope. Symlink and submodule changes are rejected. The lifecycle then records
the immutable submission; submission is not integration, verification, or
acceptance. Existing `VerifiedGit` remains the authority for later staged
integration and landing.

## Recovery And R5 Contract

`v2_action_receipts` is append-only per activation action and records the exact
payload digest, role and responsibility binding, result or rejection, and
timestamps. R5 should consume `v2.action.processed` events and the receipt,
then use the existing lifecycle events and responsibility rows to construct
communications or explicit next activations. It must not resend inference to
recover a missing receipt. A lifecycle request with the same action ID is the
recovery marker.

R5 extension points are the existing post-commit `Organization` hook and
`ActivationCoordinator.wakeup`, plus responsibility rows in `assigned` or
`acknowledged` state. R4 does not automatically activate a child handoff,
deliver a communication, run integration, verify a milestone, accept a
milestone, or initiate a subsequent milestone.

## Cost-First Compliance

| Principle | R4 status and evidence |
|---|---|
| 1 | Implemented and verified: parsing, authorization, receipts, and Git checks are deterministic; `tests/test_v2_agent_actions.py`. |
| 2 | Partially implemented: the configured adapter remains local/provider-configured; no external fallback is added. |
| 3 | Architecturally supported but not implemented: R4 does not add an external invocation path. |
| 4 | Implemented and verified: action tests use no model or external credential. |
| 5 | Implemented and verified: invalid output never triggers paid or replacement inference. |
| 6 | Implemented and verified: coordinator dispatch remains event/wakeup driven, not polling for model work. |
| 7 | Implemented and verified: one bounded action per completed activation and no duplicate replay. |
| 8 | Implemented and verified: role context injects a compact action contract and existing bounded context; no transcripts are forwarded. |
| 9 | Implemented and verified: activation identity, organization request receipts, and action receipts fence duplicate effects. |
| 10 | Implemented and verified: action processing is provider-independent and uses server bindings. |
| 11 | Deferred to future routing work: R4 does not select models. |
| 12 | Partially implemented: adapter usage remains linked to activation outcomes; aggregate verified-output cost accounting is future work. |
| 13 | Deferred to existing cost-policy controls and R5 routing. |
| 14 | Implemented and verified: no automatic escalation or retry path exists. |
| 15 | Implemented and verified for this boundary: focused R4 tests plus the complete hermetic regression suite. |

## Verification And Limitations

Focused R4 action, migration, live activation, and existing organization tests
pass. The complete suite is run from the dedicated worktree and reported with
the final integration revision. The tests prove deterministic validation and
repository evidence handling, not production OS confinement. Git object
availability is not cryptographic worker identity attestation. Action receipt
writing remains a short non-atomic boundary after the lifecycle transaction;
the stable organization request makes that boundary replay-safe.

R5 dependencies are: durable communication/outbox mapping from actual action
and lifecycle events, responsibility handoff activation, runtime-owned
verification, verified Git integration requests, correction reactivation, and
Product Owner acceptance readiness. No R5 behavior is enabled by this document.
