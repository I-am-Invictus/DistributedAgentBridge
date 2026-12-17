# V2 R5B Completion Evidence

## Transition Matrix

| Committed origin | Preconditions | Receiver/effect | Activation/recovery identity |
| --- | --- | --- | --- |
| `v2.action.processed` create/advance | Applied Chief receipt, current V2 milestone | Chief continuation to the next explicitly bounded transition | `<action_id>:ready` or `<action_id>:planning` |
| `v2.responsibility.assigned` | Durable owner, role, revision | Event-derived communication and existing R3 activation | `responsibility_id:revision` |
| Applied responsibility acknowledgement | Receipt bound to revision 2+ | Manager planning, Worker submission, review, consolidation, or Chief package-review continuation | `<action_id>:<permitted_action>` plus responsibility revision |
| `v2.deliverable.submitted` | Immutable Git candidate and exact base | Manager review responsibility and communication | Existing submission review responsibility |
| `v2.deliverable.reviewed` | Exact current submission and review decision | Worker correction or consolidation eligibility | Existing new work/consolidation responsibility |
| `v2.consolidation.committed` | Exact accepted set and scope coverage | Chief package-review responsibility | Existing package responsibility revision |
| Approved `v2.package.reviewed` | Exact latest package, autonomous delivery opt-in, lease | Server-owned integration intents, VerifiedGit landing, runtime verification | `r5b:integration:<decision>:<submission>` and `r5b:verify:<decision>` |
| `v2.milestone.verified` | All verified landings and runtime checks | Product Owner acceptance responsibility and readiness communication | Existing evidence-bound acceptance responsibility |

The lifecycle and R1/R3 activation ledger remain authoritative. The handoff
coordinator only consumes committed state and invokes existing authorized
operations.

## Autonomous Delivery

Project metadata `autonomous_integration=true` is the explicit server-owned
delivery authorization. The coordinator resolves the approved package and
accepted submission set, orders submissions by stable submission identity,
uses the configured full target ref and verification command, creates durable
integration requests, and invokes `Organization.run_integration` under the
runtime lease. It never accepts a target or command from model output, pushes
remotes, or force-updates refs.

After all intents report verified `merged`, the coordinator calls the existing
`verify_milestone` operation with runtime-sourced checks. That operation runs
the configured command against the exact current delivery tip, records actual
verification results, and creates the Product Owner responsibility. A failed or
ambiguous intent leaves the package blocked; no new inference is requested.

Worker responsibility dispatch provisions an exact-base detached worktree
through `WorktreeManager.create_for_assignment`. Continuation submissions reuse
the persisted worktree binding. Worker A and Worker B therefore execute
concurrently in independent worktrees when capacity permits.

## Communications

Assignment, submission, review, correction, package review, verified landing,
and verification events produce bounded JSON communications from committed
event payloads. Sender and recipient are resolved from authenticated principal
records. The stable key is based on the consumer and event id. Delivery and
acknowledgement remain separate outbox states. For an autonomous fixture,
communications can be created for an unbound Product Owner because the message
is still durable and delivery remains pending; no acknowledgement is inferred.

The cursor is advanced only after the event effect completes. A restart before
cursor acknowledgement replays the same communication or lifecycle request
through its existing idempotency key. A restart after cursor acknowledgement
reconciles approved packages through the durable integration rows and the
stable request ids.

## Fixture Event Sequence

The verified disposable fixture uses one authorized Chief instruction and a
fake adapter. Its observed sequence is:

1. Chief action receipt: `create_milestone`.
2. Chief continuations: `advance_milestone -> ready`, then `planning`.
3. Manager responsibility acknowledgement and `start_execution`.
4. Two Worker acknowledgements and concurrent submissions in detached
   responsibility worktrees.
5. Manager reviews one submission as `correct`, the other as `accept`.
6. The assigned Worker submits immutable revision 2; Manager accepts it.
7. Manager acknowledges and consolidates the exact two-submission set.
8. Chief acknowledges, requests package correction, and Manager produces package
   revision 2 through a new consolidation responsibility.
9. Chief approves package revision 2.
10. Runtime creates two exact integration intents, lands both with VerifiedGit,
    and runs the configured verification command.
11. Runtime commits evidence and transitions to
    `awaiting_operator_acceptance`.
12. Only the Product Owner acknowledgement and explicit acceptance are manual;
    no next milestone is initiated.

The fixture simulated 25 bounded model activations: Chief 7, Manager 12,
Worker A 4, and Worker B 2. No lifecycle operation between the initial Chief
instruction and the acceptance responsibility was issued by the test.

Correction evidence is explicit: the Manager returned `correct` for the
first Worker submission, causing Worker A's revision 2; the Chief returned
`correct` for package revision 1, causing Manager package revision 2; the
Chief then returned `approve` for that exact package.

Delivery evidence is two `integrations` rows ending in `merged`, each bound
to the approved package and candidate/base commits. The target was the
fixture's `refs/heads/delivery` branch. Runtime verification used the
operator-configured `git diff --check HEAD^ HEAD` command against the final
delivery tip and recorded passed checks before creating Product Owner
acceptance.

## Recovery

The durable action receipt remains `<activation_id>:0`; malformed output is
rejected once and never retried. Activation ambiguity remains fenced by R1/R3
and is never resent automatically. Handoff replay uses the event cursor and
existing organization request keys. Integration replay first observes durable
intent status and verified markers; it does not blindly repeat a landing.
Verification replay uses the stable `verify_milestone` request id and exact
package decision. Suspension and lease fencing are checked before mutation,
Git landing, and verification.

## D2 Interfaces

D2 can use the existing authenticated runtime protocol operations:

- `v2_start_chief_turn`, `v2_set_activation_enabled`, `v2_activation_list`, and
  `v2_stop_activation` for initiation and execution controls.
- `v2_project_projection` sections `roadmap`, `principals`,
  `responsibilities`, `tasks`, `communications`, and `evidence` for bounded
  authoritative reads.
- `v2_role_context` for bounded role-specific context.
- `v2_communication_list`, `v2_integration_status`, and activation status for
  observed execution and delivery evidence.
- Existing `v2_set_suspension`, communication delivery/acknowledgement,
  Product Owner acceptance, and correction operations for operator decisions.

Projection responsibility and task records now include the exact latest
activation binding where present: activation id, status, principal, role,
endpoint, model, session, timestamps, and bounded outcome. Reads do not invoke
inference. Unknown model/session/usage values remain absent rather than being
inferred.

Exact D2 integration dependencies are: an authenticated Chief principal; an
active runtime lease; activation enabled for the project; live bindings for
Chief, Manager, Worker A, and Worker B; a project repository identity; a
configured `integration_target_branch`; a configured `verification_command`;
autonomous integration opt-in; and the existing authorized organization,
VerifiedGit, WorktreeManager, event-log, and activation-ledger operations.
Production D2 additionally requires real Worker B endpoint registration,
credential isolation, OS-level worktree confinement, and role-specific
capability policy. Those dependencies are not activated by R5B.

## Cost-First Compliance

The handoff, worktree provisioning, communication creation, integration
ordering, verification invocation, recovery, and projection paths are
deterministic. The fake fixture uses no paid model and no automatic fallback.
Each model activation remains one bounded action with a role-specific context;
there is no supervisory session or wholesale transcript forwarding. Duplicate
actions, communications, integrations, and verification requests use durable
identities. Usage metadata remains activation-bound and unknown when the
adapter does not report it.

## Remaining Deployment Prerequisites

No production runtime or dashboard was deployed. Worker B real-model
connectivity, endpoint registration, credential isolation, OS-level worktree
confinement, and role-specific OpenCode capabilities remain T2 deployment
checks. The autonomous fake-adapter workflow is implemented and verified
without those production changes.
