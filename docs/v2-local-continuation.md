# V2 local-model continuation

## Checkpoint

This is an **isolated preview, not EngineeringSandbox trial readiness**. The
Product Owner has not started or accepted the engineering trial. Use local
models only for all remaining development. Start with this file, then read
`milestone-organization-design.md`, `milestone-v2-implementation-handoff.md`,
`milestone-organization-progress.md`, and `cost-first-orchestration.md`.

| Checkout | Branch | Starting point for this increment |
|---|---|---|
| `/tmp/opencode/dab-milestone-v2` | `feature/milestone-v2` | `8d1bcce` |
| `/home/nmc220/code/DistributedAgentBridge-dashboard` | `feature/engineering-control-center` | `4b42d14` |

Continue at the pushed heads of those branches. Do not merge the two branches,
operate on the primary runtime checkout, migrate production, or touch ForgeCAD.
A-F remain the domain authority; no new schema was needed for this increment.
The V2 trial launcher deliberately uses an empty legacy worker registry. The
dashboard has separate, pinned trial session clients. This is **not** runtime
activation, Manager delegation, or a worker dispatch path. Job
`job-3918fa93986f` stalled after 900 seconds and supplied no patch. The other
delegated job was cancelled and no worker code was imported.

### Current interface and limits

`v2_project_projection` in `runtime/protocol.py` delegates to
`Organization.project_projection` and `organization_projection.py`. A bound
Chief or Product Owner with the project grant can query a single project.
Manager/worker calls still use `v2_role_context` or the existing responsibility
queue. Input: `project_id`, `section` (`roadmap`, `responsibilities`, `tasks`,
`communications`, `evidence`, `principals`), optional `milestone_id`, `after`,
`limit` (1–20). Response: `{project, active_milestone, items, next_cursor}`.
`active_milestone` is null or the roadmap record `{milestone, display_status,
depends_on, task_counts, waiting_reason, next_action}`. The six item shapes
are visible in the projection module. The cursor is exclusive, scoped by the
caller's filters, and pagination is a per-query SQLite snapshot, not a
multi-page historical snapshot. Communications are actual outbox records
ordered by creation and ID; delivery and receipt acknowledgment are distinct.
The acceptance view binds exact evidence and responsibility revisions, not a
task status or branch name. Existing runtime authorization and Git rechecks
are unchanged.

Dashboard `app.py` exposes authenticated `GET /api/organization`,
`GET /api/document`, and a closed CSRF-protected, request-keyed `/api/organization/`
action set: `suspension`, `acknowledge`, `accept`, `correct`. The only principal
token in this application path is the project-scoped Product Owner token on
the server. Never pass it to the browser, OpenCode, tool output, or model.
`documents.py` serves only bounded UTF-8 regular committed blobs (Markdown or
text), not arbitrary checkout files or symlinks. Session worktrees must have
the same Git common directory and be within explicit safe roots. The preview
requires exact role/project session binding in the dashboard store. That store
is not a workflow or assignment database. Organization views are implemented
in `static/organization.js`; `static/project-workspace.js` owns session DOM.

Assignment G is partial: waiting actions are coarse, the active milestone
summary names only one open responsibility, history within task cards is
bounded without a nested cursor, and there is no execution-backed readiness,
blocked/queued status, or session link. Package review before milestone
verification is not projected separately. Assignment H is partial: milestone,
task, activity, acceptance and role shells are usable, but role views lack
accurate queued/active execution, worktree links and correction detail. The
overview does not yet show accepted deliverable coverage. Document dialog
has a restricted Markdown renderer, not full Markdown; revisions beyond HEAD,
uncommitted documents, and agent-referenced document links are not supported
yet. The existing Chief composer sends a standalone pinned OpenCode prompt;
it does not create, initiate, or course-correct an authoritative milestone.
Its suspension precheck is not an atomic runtime dispatch gate. Do not use its
delivery receipt as proof of inference completion. Stop is cooperative only;
it cannot stop undiscovered external sessions or any future V2 activation
until it is wired to the activation ledger. Legacy registration cannot grant
a new project a V2 credential; provision grants explicitly. Restart the
isolated daemon to change grants. Unrestricted progression stays off.

### Preview and evidence

- Dashboard `http://127.0.0.1:14390` (use an SSH local port forward if remote);
  runtime `http://127.0.0.1:14310`; user unit `engineering-sandbox-v2-preview`.
- Root `/tmp/opencode/engineering-sandbox-v2`; repo
  `/tmp/opencode/engineering-sandbox-v2/repositories/EngineeringSandbox`;
  project ID `engineering-sandbox`; work branch `sandbox`, unchecked-out
  `delivery` ref. No production configuration or database used.
- Credentials and independent `runtime.sqlite3`, `dashboard.sqlite3`, and
  `workers.yaml` are under the mode-0700 root. Use username `operator` and
  the `password` field of `operator.json`; do not post the credential.
- Chief and Manager preview bindings use `127.0.0.1:4100` and
  `manager-serve.env`; Worker A `4098`/`worker-serve.env`; Worker B
  `4099`/`worker2-serve.env`. All are pinned to `thor2/qwen4-35b-a3b`. They
  use existing configuration and the existing local inference path. Health
  and model inventory are not proof of working inference. Product Owner and
  runtime service are non-model roles.
- Baseline runtime focused 79 / full 667 passed; after projection focused
  79 and full 667 passed. Focused real-daemon workflow with additional
  projection evidence and outbox assertions: 21 passed. Dashboard suite
  including the long stability regression: 38 passed, 1 opt-in smoke skipped
  before the final session-boundary hardening. After hardening, short dashboard
  coverage: 37 passed, 1 long test deselected, 2 opt-in tests skipped.
- Actual Chromium opt-in preview smoke passed. Screenshots in the root:
  `overview.png`, `document.png`, `sessions.png`. Checks include anonymous
  document denial, login/project selection, all five organization views,
  rendered document and clipboard content, suspension/resume, and multiline
  draft DOM identity/focus/selection across refresh. The project had no seeded
  workflow rows; populated views, browser registration and acceptance buttons
  have not passed integrated verification. Runtime workflow tests exercise
  real verified revisions and stale approval/acceptance, not operator UI.
- Single bounded browser Chief prompt returned delivery accepted; expected
  assistant text did not appear within 45 seconds. Test requested a stop.
  No full trial or successful worker inference is claimed. Verify known-ID
  OpenCode messages before attributing this to a frontend or inference failure.

### Operations

Current preview: `systemctl --user start engineering-sandbox-v2-preview` or
`systemctl --user stop engineering-sandbox-v2-preview`. Before stopping or
deleting data, use the dashboard's Stop All Agents and check the bound
OpenCode session log; process shutdown is not an abort confirmation. Never
stop or restart the shared OpenCode services to stop this preview. To clean
up, stop only the preview unit, confirm `14310`/`14390` are no longer bound,
archive screenshots/evidence, and remove only the preview root after verifying
its exact resolved path. OpenCode session history is kept on the shared server
and is not deleted by removing the preview database.

To recreate in a new root or after the transient unit is gone, use the runtime
checkout and its `.venv`:

```bash
PYTHONPATH=src .venv/bin/python scripts/engineering_sandbox.py init --root /tmp/opencode/engineering-sandbox-v2
PYTHONPATH=src .venv/bin/python scripts/engineering_sandbox.py start --root /tmp/opencode/engineering-sandbox-v2
```

The second command stays in the foreground; Ctrl-C stops the two private
processes. `--runtime-port` and `--dashboard-port` can be changed for a second
verification instance. Start performs zero inference. No `init` over an
existing directory. Start does not execute the trial or implicitly configure
integration. Configure `refs/heads/delivery` through `v2_configure_integration`
after a V2 milestone exists; use a fixed operator-owned verification command,
never a model-supplied command. The preview is not a sandbox for arbitrary code.

## Remaining assignments for local Qwen

Run R0, R1, R2, D1, and T1 in parallel in distinct worktrees (file boundaries
below). Integrate R1 first, then R3, then R4 then R5. Integrate D1 independently;
D2 waits for R3 and R5's runtime contracts. T2 waits for R5/D2/T1 and R0. Do not
send the remaining assignment list as one monolithic worker task.

| ID | Ownership and implementation | Acceptance / focused verification |
|---|---|---|
| R0 | Diagnose real local connectivity with `tests/dashboard/test_v2_live_preview.py::test_single_local_chief_connectivity`, `adapters/session_driver.py`, and `docs/opencode-adapter.md`. Read exact test session's message log; distinguish accepted prompt, recorded user turn, assistant error/completion, and UI rendering. If inference is unavailable stop; don't change shared services/models or silently increase budget. | One bounded prompt on each configured endpoint using a disposable directory, no tools. Capture model and observed result separately; abort exact session only when necessary. Preserve evidence without secrets. |
| R1 | Own `storage.py`, new `organization_activation.py`, `tests/test_v2_activation.py`, migration tests. Add schema 14: activation ID, project, slot kind, immutable origin ID/revision, bound principal/role, canonical context digest, lease generation, configured endpoint key, model, session ID, status, timestamps/outcome. Unique `(project_id, slot_kind, origin_id, origin_revision)`; Chief prompt origin is request key, and changed digest conflicts. | Atomic claim rechecks current ownership/revision, project opt-in, suspension, finite per-project and per-principal capacity, runtime lease. Race two DB connections; restart never retries an ambiguous send. No Git/network in transaction. Run focused activation and migration tests. |
| R2 | Own `adapters/v2_opencode.py` and `tests/test_v2_opencode.py`; reuse `adapters/session_driver.py` for authenticated HTTP, session/message completion rather than `/session/status`. Accept only configured endpoint identifier and pinned local model. Return exact session ID from create before sending. Configure a dedicated, capability-restricted OpenCode agent for each role, with no production tokens in process context; previews on shared endpoints remain diagnostic only. | Fake OpenCode verifies session mapping, 204 then placeholder, terminal assistant info/error, timeout, stop ack vs confirmed abort, no replay and no paid fallback. One bounded real probe after R0. |
| R3 | Own new `organization_live.py`, `runtime/protocol.py`, `service.py`, `runtime/daemon.py`, `tests/test_v2_live_dispatch.py`. Expose `v2_start_chief_turn` (authenticated Chief, explicit `project_id`, `request_id`, text), `v2_activation_status`, `v2_activation_list`, `v2_stop_activation` (project Product Owner); project owner token cannot invoke Chief turn. Wire post-commit responsibilities wakeup and startup scan of durable *unclaimed* eligible responsibilities, never inference from polling. Use same lease/epoch as existing service. | Concurrent start yields one activation; stop/suspend blocks new send and result application; capacity permits two configured workers and never exceeds bound; after a crash an armed or unknown prompt is observed or manually retired, not resent. No dependent milestone initiation. |
| R4 | Own `organization_agent_actions.py` and `tests/test_v2_agent_actions.py`. Parse one bounded JSON object with `kind` and typed payload using existing Pydantic request types. Server injects exact bound IDs/revisions/request keys, not model-supplied identities. Map Chief first turn to create/ready/initiate one milestone; Manager planning/review/consolidation and Chief package review to exact owned responsibility. Worker work/correction in distinct `WorktreeManager` worktrees, fresh exact base (for rework after landing use current configured delivery tip), single checked commit and actual file scope before submit. | Unknown keys/action, foreign scope, stale transfer, duplicate response, malformed result, wrong Git base or paths do not change state. Two parallel workers, required Manager correction, consolidation, and Chief approve/correct via fake OpenCode and real Git. Add transactional outbox handoff mapping next. |
| R5 | Own `organization_live_handoff.py`, `organization_projection.py`, and new end-to-end tests. Convert actual explicitly produced handoffs into transactional communications tied to existing event IDs; mark delivery only from observed adapter receipt. Issue verified Git integration for exact approved submission in order using existing `request_integration`/`run_integration` and lease guard. Verify required command(s) on exact target through `verify_milestone`. End at manual acceptance; Chief role cannot accept. | Simulate crash around exact marker landing and lost communication response; preserve unknown until reconciliation. Project activated blocked/queued/working/stopped and output refs separately from durable ownership. No SQLite mutation directly from an agent result. Run organization workflows and full runtime suite. |
| D1 | Own `static/organization.js`, `organization.css`, document and browser tests; keep existing UI route and RPC shapes. Add per-owner role filters, task detail/history and correction destinations, progress by required deliverable coverage, package review before verification, drill-in evidence, manual checks, referenced Git document links. No fabricated assignments or inaccessible raw log primary view. | Real records against T1 fixture; route/project switch ignores late results; acceptance form not reset by refresh and old evidence decision gets 409. Display distinct endpoint observation, job status and ownership. |
| D2 | Own dashboard `app.py`, `operator_sessions.py`, `static/project-workspace.js`; integrate R3/R5. Send Chief prompt only through allowlisted runtime Chief method for enabled V2 trial project; remove direct OpenCode dispatch there, consume durable activation session bindings plus exact endpoint/role, retain direct sessions only for explicitly separate legacy workflows. Stop through R3. Fix per-role restoration; preserve composer, independent evidence/conversation scrolling, and visible uncertain states. | Request replay/CSRF/wrong grant, stop with pending sessions, role restore, registration transient outcomes, long draft and older-history tests. No unexpected browser call contains runtime token; project switch and refresh cause no inference. |
| T1 | Own dashboard `tests/dashboard/test_v2_live_preview.py` and new disposable fixture helper only. Seed an isolated test instance via real V2 RPCs and Git, not application database writes; reuse the deterministic `tests/test_organization_workflow.py` flow for 2 workers, correction, review, verified release, and acceptance awaiting state. | Chromium clicks through actual records, communication states, registration, exact acceptance/correction and stale response; capture screenshots without secrets. Separate fixture root/ports from the empty Product Owner target. |
| T2 | Coordinate only after above. Build and pin both branches, execute hermetic suites and integrated Chromium/real short connectivity without starting the full trial. Prepare fresh Product Owner sandbox and publish URL/build revisions/manual steps. | Only mark ready after the operator can initiate from dashboard without any manual RPC and all evidence/authorization checks have passed. Product Owner starts the full trial manually. |

### Runtime execution constraints to preserve

An activation ledger may represent recorded execution, never ownership or a
second lifecycle. Claim only an eligible assigned/acknowledged responsibility.
Persist the session ID and the intention to send before issuing the prompt.
If control is lost between that write and a confirmed upstream response, block
automatic retry; inspect the exact session. Recheck owner, responsibility
revision, suspension, activation state, and service lease before applying any
result. Ack and decision are independent intentional operations with stable
request keys plus per-effect checkpoints. Under restart replay deterministic
effects by exact keys only, never resend an inference prompt to recover a DB
response. Child activation follows recorded handoff, never periodic model
polling or a model-created work queue. A retry or resume needs an explicit
authorized action that cannot revive a superseded slot. Use no automatic
external escalation and no model/API config changes. `verified_git.py` and
the existing milestone evidence gates remain the only Git/acceptance authority.

### Test commands

Runtime worktree:

```bash
PYTHONPATH=src .venv/bin/python -m pytest -o addopts='' -q tests/test_milestone_v2.py tests/test_organization_workflow.py tests/test_migration.py tests/test_runtime_protocol.py
PYTHONPATH=src .venv/bin/python -m pytest -o addopts='' -q
```

Dashboard worktree:

```bash
DASHBOARD_LOG_LEVEL=WARNING PYTHONPATH=src .venv/bin/python -m pytest -o addopts='' -q tests/dashboard
DAB_PREVIEW_ROOT=/tmp/opencode/engineering-sandbox-v2 PYTHONPATH=src .venv/bin/python -m pytest -o addopts='' -q tests/dashboard/test_v2_live_preview.py
```

Set `DAB_PREVIEW_PROMPT=1` only for the explicitly bounded real local test.
Dashboard's long stability case waits roughly 3 minutes by design.

### Cost-first evidence for this increment

| Principle | Status |
|---|---|
| 1 | Implemented and verified: projection/browser navigation are deterministic reads. |
| 2 | Partially implemented: trial hard-pins the existing local model; end-to-end local activation unverified. |
| 3 | Architecturally supported but not implemented in V2: inherited cost policy remains, no V2 external route. |
| 4 | Implemented and verified for this increment: runtime and browser navigation work without external credentials. |
| 5 | Implemented and verified: no paid inference path enabled for the trial. |
| 6 | Deferred to R3: no milestone-driven invocation wired yet. |
| 7 | Partially implemented: existing Manager consolidation remains batched, activation deferred to R4. |
| 8 | Partially implemented: existing role context is bounded and tested, but not yet used in the preview prompt path. |
| 9 | Partially implemented: existing mutation receipts and preview prompt key enforce replay boundaries; activation claim is R1. |
| 10 | Architecturally supported but not implemented for V2 dispatch: endpoint/model config is separate from workflow; R2. |
| 11 | Deferred to post-trial routing; no fallback. |
| 12 | Partially implemented: exact deliverable and Git evidence projected; activation duration and model usage linkage is R5. |
| 13 | Deferred to R1/R3 for activation caps; future external budget unchanged. |
| 14 | Implemented and verified in the preview configuration: no fallback or escalation. |
| 15 | Partially implemented: runtime and browser regressions run; real full trial and integrated evidence browser gates remain open. |
