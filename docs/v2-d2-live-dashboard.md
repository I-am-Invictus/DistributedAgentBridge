# V2 D2 Live Dashboard

## Scope

D2 integrates the Engineering Control Center with the V2 runtime pinned at
`4dd81a9`. The dashboard remains a presentation and authorization boundary;
it does not proxy arbitrary RPC, run Git commands, or invoke inference while
polling.

## Runtime boundary

V2 projects use the server-side `v2_start_chief_turn` operation. The dashboard
keeps separate configured runtime credentials for the Product Owner projection
and the Chief Engineer invocation. Browser requests contain only the selected
authorized project, instruction, and an idempotency key. The browser cannot
choose a runtime principal or create a standalone V2 session.

The returned activation and session identities are retained in the operator
store and are used to authorize later session-history reads. Unknown delivery
is persisted against the original request identity; a later refresh reconciles
an activation with the same runtime origin instead of submitting a replacement.

The dashboard exposes explicit activation enable/disable, project suspension
and resume, and activation/session stop requests. Suspension is shown as a
dispatch fence, not proof that remote inference stopped. Stop outcomes retain
the runtime's distinction between requested, uncertain, and confirmed.

## Projection and evidence

Roadmap, responsibilities, tasks, communications, verification evidence,
integration records, and Product Owner acceptance are read from
`v2_project_projection` and the existing bounded runtime operations. The UI
does not convert a completed session or model response into milestone
completion. Exact evidence and revision checks remain runtime-owned.

Role cards and session views display configured and observed values separately.
Endpoint reachability is not treated as proof of execution, and an endpoint or
provider alias is not used to infer a physical inference host.

## Usability and security

The persistent composer keeps drafts until acceptance is confirmed, retains
multiline text and selection during polling, and does not create a session when
the operator only opens a role tab. Existing CSRF, authentication, project
authorization, bounded request sizes, replay handling, and safe document
boundaries remain in force.

## Verification status

The D2 branch is implemented against the pinned runtime baseline. Focused
runtime-boundary tests cover server-selected Chief credentials, durable
activation/session binding, and unknown-outcome reconciliation. JavaScript
syntax and `git diff --check` pass.

The full Chromium live workflow and isolated screenshots are not claimed here
until the fixture is updated to execute the runtime-owned R5 handoffs. No
static fixture image is presented as live evidence. Expected evidence paths
for that run are `/tmp/opencode/control-center-screenshots/` and the fixture
root emitted by `scripts/control_center_fixture.py`.

## Cost-first compliance

| Principle | Evidence in D2 |
| --- | --- |
| 1 | Dashboard reads are deterministic and bounded; no model is used for polling. |
| 2 | Runtime scheduling and local-model preference remain authoritative and unchanged. |
| 3 | Chief execution is an explicit authorized action with runtime budget policy intact. |
| 4 | Read-only browsing remains available without inference credentials when runtime data is available. |
| 5 | Navigation, refresh, sessions, documents, and acceptance evidence do not invoke inference. |
| 6 | No supervisory model or automatic escalation was added. |
| 7 | The dashboard does not schedule decisions or create persistent model contexts. |
| 8 | Projection and activation responses are bounded; transcripts are not embedded in projections. |
| 9 | Stable idempotency keys and unknown-outcome reconciliation prevent duplicate Chief submission. |
| 10 | Configured and observed model fields remain separate and runtime-sourced. |
| 11 | No model-routing policy or assignment was changed. |
| 12 | Usage is displayed only when supplied by authorized session/runtime metadata. |
| 13 | Budget and provider disablement remain runtime/operator controls. |
| 14 | The dashboard never automatically escalates or retries paid inference. |
| 15 | Verification uses an isolated branch and deterministic tests; live fixture evidence remains pending. |

## Dependencies and remaining work

- The dashboard must receive `_v2_owner_token` and `_v2_chief_token` from the
  deployment's server-side principal configuration.
- The pinned runtime must expose the R5 successor changes without changing the
  V2 operation contracts used here.
- The isolated fixture still needs actual Chief-to-Manager-to-Worker runtime
  bindings and browser synchronization for the complete autonomous workflow.
- Production Worker B connectivity, credential isolation, confinement,
  capability policy, deployment authorization, and T2 acceptance remain
  outside D2 and are not deployed by this branch.
