# V2 D2 Live Dashboard

## Scope

D2 integrates the Engineering Control Center with V2 runtime revision
`066189c` (R5 verification `926b750`, integrated on `feature/milestone-v2`).
The dashboard remains a presentation and authorization boundary;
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

## Browser Environment

Browser verification uses the isolated `/tmp/opencode/dab-d2-venv` environment
with Playwright 1.66 and the pre-existing Chromium 1259 headless shell at
`/home/nmc220/.cache/ms-playwright/chromium_headless_shell-1259/`. No shared
editable installation or production service was changed. The fixture imports
dashboard source from `/tmp/opencode/dab-d2-live-dashboard/src` and runtime
source from `/tmp/opencode/dab-d2-runtime/src`; the runtime checkout is exactly
`066189c`.

## Verification status

The D2 branch is implemented against the pinned runtime baseline. Focused
runtime-boundary tests cover server-selected Chief credentials, durable
activation/session binding, and unknown-outcome reconciliation. JavaScript
syntax and `git diff --check` pass. The complete runtime suite reports `752
passed, 0 failed, 0 skipped, 0 deselected`.

The complete autonomous Chromium fixture passed with one dashboard Chief
instruction and no intermediate lifecycle RPCs. Runtime evidence recorded 25
bounded activations, three immutable worker submissions, two merged VerifiedGit
integrations, runtime verification, and Product Owner acceptance. The final
fixture root was `/tmp/opencode/d2-autonomous-77_n1xj_`; screenshots are in
`/tmp/opencode/d2-autonomous-screenshots-final/`.

The existing dashboard suite reports `43 passed, 3 skipped, 0 failed, 0
deselected`. The skips are explicit opt-in preview/acceptance variants. The
control-center browser suite reports `4 passed`; the D2 autonomous browser
test reports `1 passed`.

The fixture uses the verified R5 deterministic `WorkflowAdapter`. It creates
real disposable Git commits and exercises the real runtime, handoffs,
WorktreeManager, VerifiedGit, verification, projection, and acceptance
boundaries, but it is not real-model execution.

## R5 Reconciliation

The delta from `4dd81a9` to `066189c` adds no incompatible dashboard contract.
Continuation failures now preserve the handoff event cursor for retry; action
application and final verification require current runtime lease ownership; and
unconfigured Product Owner handoffs remain durable pending records for
autonomous projects without fabricating delivery. These changes improve
recovery and evidence accuracy and do not alter Chief initiation, activation
status, session binding, project controls, projection authorization, Git
integration, verification, or acceptance request shapes.

The dashboard fixture was updated to run against the verified successor and to
reconcile handoffs through the runtime's normal deterministic loop. No runtime
source was modified.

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
- Session-history inspection for fake adapter activations remains bounded by
  the fixture adapter: activation/session identities are authoritative, while
  production OpenCode message transport still requires configured role session
  endpoints.
- Production Worker B connectivity, credential isolation, confinement,
  capability policy, deployment authorization, and T2 acceptance remain
  outside D2 and are not deployed by this branch.
