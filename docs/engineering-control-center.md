# V2 Engineering Control Center

## Verification and reproduction

The dashboard reuses the deployed V2 projection and mutation contracts. `control-center.js` owns project navigation, execution controls and persistent session DOM. `organization.js` renders project records. `document-viewer.js` owns its modal and never remounts the underlying workspace. Polling uses authenticated reads; project mutations and instruction delivery require explicit actions.

```bash
.venv/bin/python -IB scripts/control_center_fixture.py --check
.venv/bin/python -IB scripts/control_center_fixture.py --port 46088
DAB_CC_FIXTURE=/tmp/opencode/control-center-fixture-... DAB_CC_URL=http://127.0.0.1:46088 DAB_CC_DESTRUCTIVE_FIXTURE=1 .venv/bin/pytest -o addopts='' -q tests/dashboard/test_control_center_browser.py
node --test tests/dashboard/test_service_worker.js
```

The fixture reports its private credential file and creates a separate empty project. It runs the deployed V2 runtime source (`8f56c56` at verification) with a private database, repository, principals and Git target. No agent is run. It exercises Manager and Chief corrections, verified Git integrations, communications, and Product Owner acceptance. Restart the disposable fixture before repeating the acceptance test. The session scrolling test doubles only the read-only session transport; it is not evidence of a live inference run. Chromium screenshots default to `/tmp/opencode/control-center-screenshots`.

## Delegation and integration

Three isolated `openai/gpt-5.6-luna` sessions provided the record renderers, document viewer, and browser test scaffold. The integration review replaced positional acceptance binding, corrected the worker principal attribution, added polling guards and evidence checks, and completed the shell and session workspace. The separate fixture assignment was executed by the general agent; its underlying model was not reported. No trustworthy token or spend measurements were available for these assignments. No replacement assignments or paid fallback were launched.

## Runtime dependencies

- Deployed projections provide responsibility ownership and assignment state, not per-role live execution or a Worker A/B endpoint-to-principal mapping. Worker principal queues are displayed by their actual IDs; the role cards explicitly mark the mapping as unreported. Acknowledgement is not treated as execution.
- Deliverable-level acceptance is not exposed as a complete progress series. The UI distinguishes exact verified deliverable revisions, pending acceptance, and a Product Owner-accepted milestone. It does not convert completed tasks or Manager reviews into Product Owner acceptance.
- The backend supplies bounded cursor-paginated projections. Filters apply to communications loaded in the browser; overview summaries are bounded and may omit older or later pages. Standalone Chief package decision history is not projected; related runtime events remain in Jobs & Events.
- Only the Chief Engineer can start or receive operator instructions using the existing authenticated endpoint. Other roles can inspect authorized session history where bound. Project suspension blocks dispatch; it is not confirmation that in-flight sessions stopped. Future R1–R5 integration can enrich execution state and session binding without changing these conclusions.
- Markdown rendering is a safe subset; raw download and copy preserve the original content. Older Chromium-compatible browsers may support the HTTP clipboard fallback; others get an explicit failure message.

## Trial workflow audit

- **Project setup:** authenticated `POST /api/projects/register` takes `{name, repo_path, mode}` and calls `project_create` followed, if needed, by `project_set_mode`. A successful create followed by an unconfirmed mode change returns `{accepted: true, project, mode_confirmed: false, mode_error}`. Use **Configure mode**, which calls `POST /api/projects/mode` with `{project_id, mode}`, instead of registering again. Neither route provisions V2 principals or enables V2 dispatch.
- **Chief composer:** the draft belongs to the project, not the selected history. The explicit send is a new runtime turn, not a session reply. The browser keeps drafts for ambiguous/non-completed results and checks the bounded activation list by request origin without re-sending. An activation record alone is not proof of delivery. Session switches clear the previous session's Git evidence.
- **Read models:** a task's current responsibility, activation, Manager decision, Git candidate/landed commit, and Product Owner acceptance are distinct. The Activity view separates delivery from receipt acknowledgement and labels the scope of its filters.

### Runtime handoff

| Workflow not closed by the dashboard | Required runtime contract |
| --- | --- |
| Recover a project create whose reply was lost, and provision a new project for V2 | `project_create` currently accepts only `{name, repo_path}`. A scoped bootstrap mutation should accept `{request_id, name, repo_path, mode, principal_bindings}` and return `{project, provisioning_status, bound_principals, activation_enabled: false}`. Same principal/key/payload must return the same project after restart; a changed payload for that key must conflict. Bind only existing, permitted principal IDs on the runtime side. No dispatch. Dashboard V2 admission also needs to consume the resulting authorization rather than assume the new ID is on its static allowlist. |
| Exact read-back after an ambiguous Chief request | A project- and principal-scoped read by `{project_id, origin_id: request_id}` that returns `{activation: {activation_id, status, session_id, sent_at, outcome}}` or explicit not-found. Existing `v2_activation_status` requires an activation ID; the bounded `v2_activation_list` is not proof that an origin is absent. |
| Associate Worker A/B history with the correct live activation | An authorized projection of `{project_id, principal_id, role, endpoint_key, activation_id, session_id, status}` plus a stable configured endpoint-to-role binding. A role label, assignment acknowledgement, or guessed recency is not authorization to inspect a session. |

V2 integration configuration is **not** a missing RPC: `v2_configure_integration` accepts `{project_id, request_id, target_branch, verification_command}` under a `runtime_service` principal and returns an updated `Project`. It was not exposed through the Product Owner or Chief browser credentials; shell-command configuration requires a separate authorization decision. The existing activation and suspension controls remain the V2 policy controls in the workspace.

Trial evidence: the ECC Chromium suite exercises real project registration/mode, task and communication records, and acceptance against the disposable local fixture. The ambiguous Chief POST is intercepted in Chromium; no model is called. Cost-first principles 1, 4, 5, 6 and 14 are preserved by explicit mutations and read-only polling; 8 and 9 remain partial (bounded reads and client-side uncertainty, not durable runtime create deduplication); 3 remains partial (explicit authorization unchanged); 10 preserves runtime-owned model selection; 15 is covered by fixture and regression tests. Principles 2, 7, 11, 12 and 13 are unchanged and outside this dashboard patch.

## Cost-first compliance

| Principle | Status and evidence |
| --- | --- |
| 1 | Implemented and verified: workspace, document and polling reads in `static/control-center.js` and `static/organization.js`; fixture runs with no workers or manager dispatcher. |
| 2 | Unchanged: runtime scheduling and local model preference are outside this change. |
| 3 | Partially implemented: existing explicit instruction action and server-side authorization retained; budget enforcement unchanged. |
| 4 | Implemented and verified for this UI: the real V2 fixture has no inference credentials and still supports browsing and accepting evidence. |
| 5 | Implemented and verified for this UI: no automatic prompt in navigation, polling, document or evidence actions. |
| 6 | Unchanged: no Manager or Chief invocation is added to polls. |
| 7 | Unchanged: this UI does not schedule engineering decisions or inference contexts. |
| 8 | Partially implemented: bounded projection pages and session history, not a new model-prompt context policy. |
| 9 | Partially implemented: stale-response rejection, no concurrent polling per session, retained idempotency keys and delivery-uncertainty guard; no runtime retry changes. |
| 10 | Implemented at the UI seam: configured and observed model identities use backend data and existing model selection. |
| 11 | Unchanged: model routing policy is outside dashboard scope. |
| 12 | Unchanged: existing usage reporting, no new inference metering. |
| 13 | Unchanged: budget enforcement and provider disablement remain runtime/operator controls. |
| 14 | Implemented at the UI seam: no automatic model escalation or prompt retry. |
| 15 | Implemented and verified: isolated V2 acceptance with real Git verification, Chromium tests, and existing dashboard/backend regression tests. |
