# V1 Live Verification Report

**Date:** 2026-12-14
**Scope:** M12, M13, M14, and safe M16 work. M15 is deferred by the V1
acceptance change.

## Result

The dashboard now has a usable live read-only adapter, but production acceptance
is not complete. The adapter is compatible with the current runtime protocol and
never invokes inference or mutates engineering state. Live activation still
requires operator approval, a protected runtime token, and an authenticated
desktop preview.

## Commissioning evidence

The dashboard service is installed, enabled, and active as a user systemd
service. It listens only on `127.0.0.1:4390`; the runtime remains on
`127.0.0.1:4310`. Authenticated comparison against direct runtime RPC results
reported matching identifiers and counts:

- 5 workers, including 2 available OpenCode workers and 3 unavailable registry
  entries.
- 2 projects: ForgeCAD and f6-acceptance.
- 6 tasks with states including `QUEUED`, `READY`, `COMPLETED`, and
  `CANCELLED`.
- 67 bounded runtime events in the first page.
- 0 pending principal approvals, 0 escalations, and 2 integration records.
- Aggregate metrics and cost-policy records returned successfully.

The currently running runtime predates the additive `job_list` and
`telemetry_snapshot` operations, so the dashboard reports those capabilities as
unavailable rather than claiming zero jobs. After the approved runtime restart,
it will report
project milestone/progress measurements as unavailable because the current
project response contains identity and metadata only. Worker state is derived
only from authoritative `available` and `active_jobs` fields: unavailable,
running, or idle. No worker was shown as unknown after commissioning.

## Actual sources

| Dashboard data | Existing source | Live status |
|---|---|---|
| Runtime readiness | `GET /health` | Available; bearer protected |
| Workers | `worker_list` | Available |
| Projects | `project_list` | Available |
| Tasks | `task_list` | Available |
| Runtime events | `worker_events` | Available; cursor and 100-record limit |
| Aggregate metrics | `bridge_metrics` | Available |
| Cost policy/usage | `cost_status` | Available; unknown values preserved |
| Approvals | `principal_pending` | Available, read-only |
| Escalations | `escalation_list` | Available, read-only |
| Integration evidence | `integration_list` | Available, read-only |

The adapter performs no database reads, filesystem inspection, worker calls,
session creation, model loading, or inference requests.

## Availability and correctness

Live mode initializes empty structures marked by capability metadata. It never
uses the mock fixture as a fallback. A failed individual source is listed in
`unavailable`, marked in `source_status`, and makes the snapshot stale. A
runtime health failure returns HTTP 503. The browser retains the last successful
snapshot only as a visibly stale client-side view while retrying.

The current runtime protocol does not expose bounded job history, tool/session
activity, current tool execution, source modification summaries, worker
heartbeats, host resources, token generation rates, or per-worker inference
attribution. No runtime extension was activated.

## Telemetry extension decisions

| Missing requirement | Existing information | Smallest extension | Restart/risk | Activation and rollback |
|---|---|---|---|---|
| Job list and job/task correlation | Tasks, worker registry, aggregate event/metric counters | Versioned read-only `job_list` with bounded limit/cursor and task/worker IDs | Implemented; runtime restart required | Activate after approval; remove operation and restart runtime to roll back |
| Tool starts/completions and current tool | Generic event records, no adapter session records | Versioned bounded `telemetry_snapshot` published by adapters with worker/job correlation | Runtime/adapter restart likely; risk of extra event volume and sensitive text leakage | Publish typed metadata only, cap retention, test failure isolation; disable operation and restart runtime to roll back |
| Source modification/test timestamps | Worktree paths exist in job records but dashboard cannot inspect remote worktrees safely | Worker-published signed/bounded worktree summary | Worker/runtime restart likely; risk of filesystem exposure and stale claims | Restrict fields to timestamps/counts/commit IDs, verify identity; disable publisher and restart affected worker/runtime |
| Token generation rate/per-worker inference | Aggregate token counters only | Session/request correlation fields in adapter telemetry | OpenCode/adapter restart likely; risk of attribution errors and token metadata exposure | Validate against endpoint counters without inference; remove correlation and restart affected services |
| Host CPU/memory/temperature | No collector operation | Authenticated bounded host telemetry endpoint or sidecar | Collector installation/restart required; additional privilege and attack surface | Operator-reviewed least-privilege collector; stop/remove collector to roll back |
| Milestone/progress | Task `milestone_id`, project metadata | Read-only milestone/progress operation or derived authoritative task rollup | Runtime restart only if protocol changes; semantic risk if progress is inferred | Define semantics and tests first; remove operation/roll back protocol deployment |

The job and snapshot extensions are implemented but not activated in the
running daemon. The dashboard does not inspect the
production database or filesystem to fill the gaps.

Local collector verification on 2026-12-15 read thor128 `/proc`, `/sys`,
`tegrastats`, and disk usage successfully. The two registered local inference
endpoints returned authenticated-free read-only `/metrics` and `/v1/models`
responses: llama-swap exposed host/GPU metrics and llama.cpp exposed aggregate
token/request counters. No inference request was generated. thor128-2 remote
collection is implemented as an authenticated collector/client template but is
not installed or activated.

## Host inspection

Read-only inspection found `agent-bridge-runtime.service` active and enabled,
with listeners on loopback ports 4310 and 4390. `GET
http://127.0.0.1:4310/health` without a token returned `401 unauthorized`.
The dashboard service is installed/enabled and was restarted during commissioning
after a user-service sandbox incompatibility was corrected. No production
service was restarted, no production database was opened, and credentials were
not printed or logged.

## Deployment and rollback

The approved installation used `docs/dashboard-runbook.md` and
`deploy/agent-bridge-dashboard.service`. The unit is independent of the runtime,
binds to loopback, and has verified systemd resource/sandbox limits. Rollback is
`systemctl --user stop agent-bridge-dashboard.service`, disable/remove only that
unit and its private env file, and restore the prior dashboard build. Do not
stop the runtime or worker units.

## Verification evidence

- `.venv/bin/pytest -q` baseline: passed, 100% of the repository suite.
- Targeted live adapter tests: passed, 7 tests.
- `node --check src/agent_bridge_dashboard/static/app.js`: passed.
- Existing Chromium browser suite covers authentication, navigation, refresh,
  mobile layout, service worker, disconnect handling, and Live Operations.
- Live Chromium commissioning verified authentication, `LIVE MODE`, actual
  project/task/worker/event pages, unavailable telemetry labels, and refresh
  recovery.
- Browser screenshots were not captured in this environment.
- Trusted LAN access verified through `http://thor128.local:4390`; dashboard
  binds to `192.168.0.115`, runtime remains on `127.0.0.1:4310`, and TCP/4390
  firewall rules accept only `192.168.0.0/24`.

## Cost-first compliance

| Principle | Status and evidence |
|---|---|
| 1, 5, 6 | Implemented and verified: deterministic HTTP/RPC reads; no LLM polling or paid API path (`app.py`, runtime protocol, tests). |
| 2, 3, 4 | Partially implemented: dashboard is local/read-only and credential-independent apart from the runtime token; model routing is outside scope. |
| 7, 8, 9 | Implemented and verified: one bounded snapshot, cursor events, 100-record cap, no retries beyond browser polling. |
| 10, 11 | Architecturally supported: dashboard consumes versioned protocol data and does not select models. |
| 12 | Partially implemented: aggregate counters are displayed; worker duration, rework, and verified output remain runtime limitations. |
| 13, 14 | Deferred: runtime cost controls exist, but dashboard does not alter them and never escalates. |
| 15 | Implemented and verified: hermetic regression and browser tests remain green. |

## Remaining approvals

1. Perform the manual desktop preview against actual ForgeCAD records.
2. Approve activation of the backward-compatible `job_list` and
   `telemetry_snapshot` runtime operations with one runtime restart.
3. Keep M15 mobile/VPN/HTTPS deferred until after V1 acceptance.
