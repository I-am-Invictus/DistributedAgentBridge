# Engineering Control Center V1.0 Progress

## Status

- Current milestone: M20A/M20B, Chief Engineer Session Control
- State: M19 accepted by operator; M20A/M20B failed initial manual acceptance; Priority 0 corrective pass deployed for Manual Checkpoint C
- Last updated: 2026-12-15

## Initial assessment

The 2026-12-15 production usability audit remains applicable. The deployed
dashboard is live and read-only, but production startup does not reject mock
mode, deployment provenance is not exposed, Live Operations says "Mock
telemetry" in live mode, Cost & Performance uses obsolete counter names, the
Jobs state filter has no handler, and null telemetry lacks field-level reason
and freshness semantics. Organization-wide primary/manager/session discovery,
session presentation, operator messaging, acceptance workflow, and broader
telemetry remain later milestones.

Reusable components include the authenticated dashboard server and closed
runtime read allowlist, bounded snapshot/source-status handling, runtime job
and telemetry protocol operations, existing principal/manager stores, and the
existing responsive frontend. M17 changes are dashboard-only and do not
restart the runtime or OpenCode services.

OpenCode session discovery and safe delivery capabilities have not yet been
implemented in the dashboard. The existing worker adapter owns bridge-job
session correlation; primary and manager endpoints require a separate,
explicitly authorized read-only integration in M18/M20.

## Milestones

### M17

- [x] Production mock mode guard
- [x] Deployment fingerprints and settings visibility
- [x] Correct live labels and canonical KPI mappings
- [x] Functional Jobs state filtering
- [x] Existing source status/freshness semantics preserved; field-level reasons remain limited by runtime contract
- [x] Automated verification
- [x] Dashboard-only deployment
- [ ] Manual Checkpoint A

## M17 evidence

- Focused dashboard tests: passed, 13 tests
- Full dashboard suite: passed, 632 tests
- JavaScript syntax: `node --check src/agent_bridge_dashboard/static/app.js` passed
- Live health: `mode=live`, `read_only=true`, dashboard service active
- Live authenticated snapshot: 5 workers, 2 projects, 13 jobs, `stale=false`, no unavailable sources
- Live counters observed under canonical runtime names: `worker.tokens_in`, `worker.tokens_out`, `tasks.completed`, `tasks.integrated`
- Live cost honesty observed under `cost.honesty.note`; frontend now maps it correctly
- Deployment: dashboard service restarted at 2026-12-15 09:23 EST; runtime/OpenCode/inference services were not restarted
- Deployment provenance: unknown unless explicitly configured; no Git HEAD is reported as running identity

### M19 requirements added

- Persistent selector for Chief Engineer, Engineering Manager, Worker A, Worker B, and configured agents.
- Compact session header with role, display name, observed/configured model, project, assignment, and status.
- Dark, compact OpenCode-inspired chronological conversation; Show Thinking is permanently absent.
- Actual assistant/operator messages, timestamps, compact tool rows, grouped reads/searches, patches, shell/test/build evidence, delegation, and implementation reports.
- Expandable redacted tool output, optional changed-files/diff panel, bounded incremental history, follow-latest, jump-to-latest, and per-agent scroll preservation.
- Explicit session binding and authorized historical sessions; no most-recent-session inference.
- Read-only manager/worker sessions. Chief-engineer composer and acceptance actions remain M20/M21 controlled mutations.
- Manual Checkpoint B requires visual comparison with OpenCode with Show Thinking disabled.

## M18/M19 discovery findings

OpenCode 1.18.27 exposes `GET /api/session` and `GET /session/{id}/message` with
structured session/message records. Session status and SSE streams are not
reliable on this installation; bounded polling and message-log reconciliation
are required. The primary endpoint has multiple sessions, including unrelated
implementation and engineering sessions, so explicit role/session binding is
mandatory. Manager and workers use separate loopback servers and credentials.
The dashboard will use server-side credential files and allowlisted GETs only;
credentials and raw reasoning never cross the dashboard API.

## M19 evidence

- Implemented authenticated `/api/session-overview` and `/api/session-monitor`.
- Configured live roles discovered: Chief Engineer, Engineering Manager, Worker A, Worker B.
- Live bounded session counts observed: 50, 7, 50, and 30 respectively.
- Live chief-engineer monitor verification: 56 messages, zero reasoning/thinking parts; observed part types were text, tool, and step markers.
- Server-side output redaction covers credentials and bounded tool output; raw JSON is not rendered by default.
- Dashboard-only deployment restarted at 2026-12-15 09:43 EST. Runtime and all OpenCode services remained running.
- Automated verification after M19 changes: full dashboard suite passed; JavaScript syntax and systemd unit validation passed.
- M19 was manually accepted by the operator after the corrective deployment; the
  session viewer is now the baseline for M20.

## M19 limitations requiring explicit acceptance

- OpenCode 1.18.27 does not provide reliable session status/SSE events here; bounded five-second message polling is used.
- Session history uses bounded 15-message windows over the installed message-log API; native offset/cursor pagination is unavailable.
- Active versus idle is currently endpoint/session-source status, not token-generation status, because the installed status endpoint is unreliable.
- Changed-file evidence distinguishes session patch parts from authorized current-worktree Git state.
- Chief-engineer messaging is intentionally not enabled; it belongs to M20 and no mutation endpoint was added.

## M19 initial manual acceptance failure

Manual Checkpoint B was performed against the deployed dashboard. The visual
direction was accepted, but M19 was not accepted because Chief Engineer and
Worker B conversations appeared blank, and Manager/Worker A conversations
returned to the top during refresh. Root causes and corrective evidence will be
recorded below before a second checkpoint; M19 must not be marked accepted from
automated tests alone.

### Corrective implementation record

- Root cause: the deployed OpenCode message retrieval path assumed a four-second timeout and 1.5 MB response cap. Large primary/worker histories exceeded those assumptions; the backend returned 503 and the frontend converted the failure into a blank state. A separate frontend role-selection race could submit an empty role while the session selector was being rendered.
- Chief Engineer loading: corrected with 20-second bounded retrieval, 12 MB response cap, explicit errors, and role/session authorization validation.
- Worker B loading: corrected by the same retrieval and role-selection fixes; post-deployment API returned HTTP 200 with 15-message bounded history.
- Scroll reset: global five-second snapshot rendering rebuilt the conversation while the session-specific refresh restored only its own saved offset. Stable session rendering now reconciles messages, preserves expanded tool details, tracks bottom-following, and restores per-session positions.
- Pagination: implemented as a bounded compatible strategy over the installed message-log API. The server uses native `limit=15` initially, retrieves the full log only after an explicit Load Older action, then caches it and serves 15-message windows with stable IDs, deduplication, and prepend anchor compensation. Unchanged polling returns a compact unchanged response and does not transfer conversation messages.
- Authorized Git diff integration: implemented for configured authorized worktree roots, including branch, commit, status, line counts, staged/uncommitted diff from `HEAD`, and explicit unavailable reasons. Session patch evidence remains separate.
- Corrected deployment: dashboard-only restart completed at 2026-12-15 10:59 EST; runtime, OpenCode, and inference services were not restarted.

## M19 corrective verification

- Full dashboard suite: passed after corrective changes.
- JavaScript syntax: passed.
- Browser regression: long-session scroll, refresh reconciliation, older-history loading, and deduplication passed.
- Production API after final deployment: Chief Engineer HTTP 200 (224,788 bytes), Manager HTTP 200 (5,038 bytes), Worker A HTTP 200 (264,621 bytes), Worker B HTTP 200 (342,390 bytes).
- Production browser verification: all four roles rendered conversation messages with no page errors; Chief Engineer 15, Manager 2, Worker A 15, Worker B 15 visible bounded messages. Chief Engineer remained at scroll offset 500 across an 11-second refresh observation.
- Production health remained `mode=live`, `read_only=true`.
- No additional inference requests, engineering jobs, runtime restarts, OpenCode restarts, or inference restarts were performed.
- Commit identifier: none; repository policy requires explicit approval before committing.

## M19 second manual acceptance failure

The operator confirmed all four roles load after the first correction, but the
conversation still moves during manual reading. M19 remains unaccepted. The
second corrective pass prioritizes the latest 15 messages and must establish
whether polling, DOM replacement, or application scroll calls are responsible
using deployed-browser instrumentation before changing behavior.

## M19 second corrective implementation

- Instrumented deployed behavior showed the conversation container was replaced on each five-second session poll, with repeated programmatic restoration setters. This was the actual scroll defect.
- Unchanged polling now returns a compact `unchanged` response, performs no conversation render, creates no message DOM mutations, and does not issue scroll changes.
- Changed polling reconciles stable message IDs only; manual-reading mode remains fixed and displays a New Activity control. Following resumes only at the bottom or via Jump to Latest.
- Initial and incremental history windows are 15 messages. Load Older is positioned above the conversation and prepends 15 messages while compensating the scroll anchor.
- New browser regression coverage verifies 15-message initial rendering, unchanged polling, stable message DOM identity, expanded tool persistence, long-session anchor behavior, and older-history deduplication.
- Production 60-second observation: 15 initial messages, scroll offset 500 remained 500, message count remained 15, DOM mutations were 0, first message node identity was unchanged, 14 monitor requests were made, and response sizes were 15-message initial payload plus 913-byte unchanged payloads.
- Production all-role verification after deployment: Chief Engineer 15 messages, Manager 2, Worker A 15, Worker B 15; all loaded without retrieval errors.
- Corrective dashboard deployment completed at 2026-12-15 11:57 EST. Runtime, OpenCode, and inference services were not restarted.

## M20A/M20B implementation evidence

- Added explicit chief-engineer session creation and prompt endpoints; no generic
  OpenCode proxy or arbitrary path forwarding was added.
- Added SQLite persistence for created sessions, idempotency keys, and audit
  records under the dashboard-managed state directory.
- Added CSRF token, same-origin validation, required idempotency keys, strict
  project/model allowlists, session authorization checks, and bounded prompt
  validation.
- Chief-engineer models are now discovered from the authenticated primary
  OpenCode `/provider` inventory. The dashboard observed 43 connected OpenAI
  models, defaults to `openai/gpt-5.6-luna`, and exposes the runtime inventory
  rather than a hardcoded model list. Confirmed options include Luna, 5.6 Sol,
  6.1 Sol, and 6.2 Sol. Existing manager and worker assignments are unchanged.
- OpenCode schema was verified read-only against the installed server: POST
  `/session?directory=...` and POST `/session/{id}/prompt_async`.
- Focused dashboard tests: 13 passed; full dashboard suite: 633 passed.
- JavaScript syntax and systemd unit validation passed.
- Dashboard-only deployment completed after adding the managed state directory;
  runtime, OpenCode, and inference services were not restarted.
- Production verification: mutation-token endpoint succeeded; invalid CSRF was
  rejected with 403; unauthorized project was rejected with 409. No inference
  request or engineering session was created.
- Production provider verification: primary OpenCode `/provider` reported
  `openai` as connected and the dashboard session overview reported the expected
  authenticated OpenAI model inventory and Luna default. No inference request
  was sent.

## Cost-first compliance

## M20 initial manual acceptance failure and Priority 0 correction

The initial M20A/M20B manual acceptance failed before a real ForgeCAD session
could be created. The deployed dashboard was served from plain HTTP at
`http://thor128.local:4390`. Browser instrumentation confirmed that this is not
a secure context (`window.isSecureContext === false`); modern Chromium still
exposed `crypto.randomUUID`, but that API is not portable to the deployed
browser baseline. The frontend called it directly for creation and follow-up
submission idempotency keys, producing `crypto.randomUUID is not a function` in
the failing browser.

The composer also lived inside the global five-second snapshot render path.
Every snapshot replaced the session shell, which cleared the textarea and lost
focus, cursor position, selections, and in-progress operator state. New-session
mode was additionally coupled to selecting an existing historical session.

The corrective pass adds `static/p0-session.js` and loads it after the accepted
M19 viewer. It provides a UUID v4-compatible fallback using
`crypto.getRandomValues` only, keeps creation and follow-up idempotency keys on
the request boundary, adds an explicit New Session control, persists per-project
and per-session drafts in browser local storage, validates the 20,000-character
limit without discarding input, and suppresses unrelated snapshot renders while
the session composer is active. Server-side mutation serialization now closes
the concurrent duplicate-submission window around durable idempotency records.

Priority 0 browser coverage runs on an HTTP non-localhost origin mapped to
`thor128.local`, preserves a long multiline draft through twelve snapshot
cycles, checks focus/cursor/project/model stability, verifies one failed session
submission and draft preservation, and checks the secure-random fallback API.
The existing M19 conversation and scroll tests remain passing.

Verification: dashboard suite passed; browser suite passed (including the two
Priority 0 cases); JavaScript syntax checks passed. No production session,
prompt, worker assignment, autonomous integration, or external inference was
created by verification. This corrective pass is deployed from the current
checkout. There is no new Git commit identifier; the deployment base revision
is `5a86ceb9eafebf7eaceb7b42df8edf9f61fad7af` plus the working-tree M20
changes.

## M20 authorization correction and project workspace

The production rejection was traced end to end without a mutation request. The
runtime project record for ForgeCAD is `proj-0a8a00d02535`, named `ForgeCAD`,
with authorized repository `/home/nmc220/code/solidcraft`. The dashboard’s
previous live configuration had no explicit project environment override, so
`make_config()` supplied the stale fallback identity `forgecad` and the
nonexistent directory `/home/nmc220/code/ForgeCAD`. The frontend selected the
runtime snapshot ID, but the backend compared it against that stale mutation
allowlist and returned the combined authorization error. The provider inventory
was not the cause: primary OpenCode port 4097 reports `openai` connected and
includes `openai/gpt-5.6-luna`.

Authorization now uses one canonical source. When no explicit dashboard
project allowlist is configured, registered runtime project records provide the
project ID, display name, and authorized repository path. The same resolved
project is used by the frontend selector, preflight, session creation, and
follow-up validation. Model validation uses the authenticated provider
inventory and exact provider/model identifiers. Non-mutating
`GET /api/chief-engineer/preflight` applies the same checks as creation and
returns sanitized actionable states for unregistered projects, unavailable
directories, invalid requests, unavailable providers, and unauthorized models.

The dashboard now has a Projects landing page and project workspaces with
Overview, Sessions, Milestones and Tasks, and Activity views. Sessions are
filtered through explicit persisted project bindings or provider project IDs;
unbound historical sessions are not silently assigned to a project. New
sessions from a project use its canonical ID, default to
`openai/gpt-5.6-luna` when available, preserve drafts per project, and retain
CSRF, authorization, audit, and idempotency controls. Jobs and Events are
consolidated into one filtered operational page while preserving both record
types.

## Priority 0 deployment and production verification

- Restarted only `agent-bridge-dashboard.service` for the final M20 deployment
  at 2026-12-15 13:48 EST.
  Runtime, OpenCode, inference, and worker services were not restarted.
- Final dashboard PID is `628260`; runtime PID remained `401148`; OpenCode worker PID
  remained `2340`.
- Existing operator SQLite state was preserved at
  `/home/nmc220/.local/state/agent-bridge-dashboard/operator.sqlite3` (24,576
  bytes). Verification did not modify session, audit, or idempotency records.
- Served `p0-session.js` SHA-256:
  `4d063f426e0cca6c44e07c76f9a39c5feb3f828435712d8104b951524da25ace`.
- Served `index.html` SHA-256:
  `fe261bc754835d1b5c3886f88a9eb77ee00c0d0b7f52f255121801fc099e35b1`.
- Production health remained live and existing authentication/configuration was
  retained.
- Production authorization preflight returned `authorized: true` for
  `proj-0a8a00d02535` and `openai/gpt-5.6-luna`, with directory
  `/home/nmc220/code/solidcraft`.
- Project-scoped session overview returned zero unrelated sessions for ForgeCAD
  across Chief Engineer, Engineering Manager, Worker A, and Worker B.
- Production browser verification opened ForgeCAD from Projects, exposed
  Sessions directly, defaulted to Luna, preserved a 9,312-character multiline
  draft through 12 polling cycles, and preserved focus, cursor, and model.
- Switching between ForgeCAD and the second registered project preserved
  independent drafts. Jobs & Events opened as one operational page.
- The deployed browser remained non-secure HTTP (`isSecureContext: false`),
  generated a 32-byte UUID value from `crypto.getRandomValues`, and reported no
  page errors.
- HTTP browser verification confirmed the composer and explicit New Session
  control appear without selecting an existing session first.
- A 60-second observation across 12 polling cycles preserved a long multiline
  draft, focus, cursor position, project selection, model selection, and
  composer visibility.
- The actual HTTP origin reported `window.isSecureContext === false`; secure
  random bytes from `crypto.getRandomValues` generated a UUID-shaped value.
- Existing Chief Engineer session viewing loaded 15 messages and exercised the
  older-history control without browser errors.
- Production verification observed zero Chief Engineer mutation requests, sent
  no prompts, created no sessions, and changed no assignments.

Manual Checkpoint C is active: the operator must create the real Chief Engineer
session and send the first productive prompt. M20 remains unaccepted until
that operator action succeeds.

Manual checkpoint: verify over `http://thor128.local:4390` that a real Chief
Engineer session can be created and that a follow-up prompt is communicated.
M20 must remain unaccepted until that operator check succeeds.

Historical usage dashboard, structured acceptance workflow, and other M21-M25
work remain deferred. The operator must complete the real-session checkpoint
before M20 is accepted.

M17 uses only deterministic startup/configuration logic, runtime RPC reads, and
browser rendering. It adds no inference calls, polling models, external model
invocations, retries, or engineering jobs. This implements and verifies
principles 1, 4, 5, 8, 9, and 15 for this milestone; principles 2, 3, 6, 7,
10-14 remain unchanged, supported by existing runtime policy, or deferred to
the milestones that own those capabilities.

## Deployment state

## M20C investigation and corrective increment

- Preserved the productive ForgeCAD session created by the operator: `ses_d84ea7054ffejVMM1JrKjinzbg`, runtime project `proj-0a8a00d02535`, repository `/home/nmc220/code/solidcraft`, model `openai/gpt-5.6-luna`. The operator SQLite record, authoritative session messages, and initial prompt delivery record were verified read-only. The prompt was accepted once; it was not resubmitted. Existing assignments `job-2008bc39ee34` and `job-260ef0804d62` remained running and were not interrupted.
- Session navigation root cause: creation correctly returned and durably stored the authoritative session ID, but the frontend discarded it after asynchronous inventory refresh and routed to a global monitor that selected only from the next inventory cycle. The correction carries the returned ID through browser state, scopes session discovery to the active project, and selects that exact session after inventory reconciliation. No recency guessing or duplicate mutation is introduced.
- Jobs & Events root cause: runtime `job_list` and cursor events were available, but the page depended on the slower all-source snapshot and read only its flattened result. A timeout or unrelated unavailable source therefore rendered the generic empty state. Added the narrow read-only `/api/jobs-events` source, with actual job/event records, project filtering, explicit unavailable status, and no fabricated fallback records.
- Persistent dashboard data was backed up before this increment at `/home/nmc220/.local/state/agent-bridge-dashboard/operator.sqlite3.pre-m20c-20261215`.
- This increment does not register projects, create sessions, send prompts, start workers, change model assignments, enable autonomous integration, or restart runtime/OpenCode/inference services.

- Required next deployment evidence: focused tests, JavaScript syntax checks, dashboard-only restart, exact served asset hashes, and browser verification of direct session opening plus actual job/event records.

## M20C deployment evidence

- Focused dashboard tests: 15 passed. Full dashboard suite: 633 passed. Browser regression suite: 8 passed. JavaScript syntax checks and `git diff --check` passed.
- Dashboard commit deployed: `58f095831350c863b6c5a18da177d8aadf57d0bc`; service restarted at 2026-12-15 14:25 EST with dashboard PID `671749`.
- Production health: `mode=live`, `read_only=true`. Authenticated `/api/jobs-events` returned 17 jobs and 100 events with both sources `ok`; no records were fabricated.
- Production session verification: ForgeCAD project-scoped inventory returned the preserved session `ses_d84ea7054ffejVMM1JrKjinzbg`; monitor returned the same ID, Luna model, `/home/nmc220/code/solidcraft`, and 15 bounded messages.
- Continuity verification: OpenCode worker PID `2340` and its service start timestamp were unchanged. Runtime, OpenCode, worker, and inference services were not restarted.
- Manual acceptance remains partial: the operator-facing exact-session and Jobs & Events corrections are deployed and production-verified. Project registration, full project-integrated conversation layout, structured progress reporting, historical usage collection, and visual screenshot acceptance remain outstanding.

## M20C Cost-First Compliance

| Principle | Status and evidence |
|---|---|
| 1. Deterministic operations | Implemented and verified: routing, filtering, source collection, and idempotency use deterministic code; no summarization model was added. |
| 2. Prefer local inference | Deferred: this increment does not select or invoke engineering models. |
| 3. External inference optional and authorized | Implemented and verified by existing authenticated model/project allowlists; no new inference was invoked. |
| 4. Credential-independent operation | Partially implemented: monitoring remains read-only and source failures are explicit; authenticated session viewing still requires configured credentials. |
| 5. No automatic paid API use | Implemented and verified: tests and production verification made no inference requests. |
| 6. Event-triggered manager calls | Deferred: no manager invocation was added. |
| 7. Batch decisions | Deferred: no model decision workflow was added. |
| 8. Compact context | Implemented and verified: session monitoring remains bounded to 15 messages and Jobs & Events is bounded to 100 records. |
| 9. Duplicate prevention | Implemented and verified: durable idempotency remains on session creation/prompt mutations; navigation uses returned IDs rather than retries. |
| 10. Interchangeable providers | Implemented and verified by existing provider/model identifier validation; no provider-specific dashboard contract was added. |
| 11. Lowest-cost capable routing | Deferred to runtime policy; dashboard does not route models. |
| 12. Usage tracking | Partially implemented by existing runtime counters; historical dashboard collection remains deferred to M24A. |
| 13. Budgets and disablement | Implemented and verified by existing runtime cost policy; this increment adds no invoker. |
| 14. No speed-based escalation | Implemented by scope: no escalation behavior was added. |
| 15. Quality and verification | Implemented and verified: 633 full tests, 8 browser tests, syntax/diff checks, production source checks, and service continuity checks passed. |

## M20D and M24A continuation

- Protected ForgeCAD reconciliation on 2026-12-15: session `ses_d84ea7054ffejVMM1JrKjinzbg` remains present, bound to `/home/nmc220/code/solidcraft`, with its original prompt and messages preserved. Assignments `job-2008bc39ee34` and `job-260ef0804d62` are now terminal `FAILED` with `infrastructure` errors; neither was retried, cancelled, replaced, or redirected by the dashboard work.
- M20D project workspace now renders the required order: compact project header, authoritative objective, task-derived progress, compact role activity, milestone task timeline, and operator attention. Sessions are rendered within `Projects / selected project / Sessions`, with role tabs, project-filtered session selection, conversation, evidence panel, and Chief Engineer composer. Manager and worker views remain read-only and unavailable states are explicit.
- Project registration has a visible action and an explicit capability limitation. The dashboard does not create a conflicting registry or expose a generic runtime mutation proxy. The current deployed runtime read allowlist has no narrow authenticated project-registration operation; implementing it requires a separately approved runtime protocol extension and deployment, not a dashboard-only workaround.
- M24A now persists provider-reported OpenCode session token metadata in `usage_samples`, deduplicated by role/session/session-update identity. The usage page groups observed totals by model, project, and role, distinguishes missing values from zero, and explicitly reports account-wide subscription allowance as unavailable. No transcript rereads or inference requests are used.
- This increment remains dashboard-only and does not alter ForgeCAD, retry assignments, model allocation, runtime state, autonomous integration, or inference services.

## M20D/M24A deployment evidence

- Dashboard code commit deployed: `f438b4f`; dashboard service restarted at 2026-12-15 15:06 EST with PID `732045`.
- Persistent database backup created before the usage schema addition: `/home/nmc220/.local/state/agent-bridge-dashboard/operator.sqlite3.pre-m20d-20261215`.
- Full dashboard suite: 633 passed. Focused browser project/navigation suite passed after the project workspace corrections. JavaScript syntax and diff checks passed.
- Production `/api/usage` collected 140 persisted session samples from authenticated OpenCode metadata. Observed totals: input `19,659,896`, output `6,444,969`, reasoning `104,752`, cached `687,526,935`. Account-wide subscription allowance was explicitly unavailable.
- Production browser inspection captured desktop 1440x900 and mobile 375x812 project workspace views. Project overview markers, project session workspace, and usage analytics rendered from actual production sources.
- Protected ForgeCAD session monitor API still returns `ses_d84ea7054ffejVMM1JrKjinzbg` with 15 bounded messages. Worker/OpenCode service continuity was preserved; no runtime, OpenCode, worker, or inference restart occurred.
- Remaining acceptance gap: runtime-dependent project registration capability and operator manual acceptance of sending a new course correction. The preserved session conversation is now visually verified in-project and the session API remains authorized.
- Follow-up `1ebb8eb` fixed a loading recursion exposed by the production browser selection check. After the dashboard-only restart, selecting the preserved ForgeCAD session rendered the in-project conversation and composer successfully; final conversation screenshot captured at 1440x900.

- Runtime: not modified or restarted
- Dashboard: deployed from the current checkout; no commit was created because repository policy requires explicit approval
- Production verification: dashboard health and authenticated snapshot verified
- Manual acceptance: M17 Checkpoint A remains unrecorded; M19 accepted; M20
  Checkpoint C is active and awaiting operator session creation

## Exact next action

Operator performs Manual Checkpoint C against `http://thor128.local:4390`:
open Projects, select ForgeCAD, open Sessions, select Luna, create the real
Chief Engineer session, send the first productive prompt and follow-up, verify
the response, switch projects, and inspect Jobs & Events. Do not mark M20
accepted until that workflow succeeds.
