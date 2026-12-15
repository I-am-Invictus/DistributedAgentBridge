# Engineering Control Center Design

Status: read-only Live Operations release prepared, live adapter verified against
the runtime protocol, deployment prepared but not activated.

## Architecture

The dashboard is one lightweight Python process serving a same-origin static
SPA and JSON API. In live mode it is a server-side authenticated client of the
runtime daemon. The browser never receives the runtime bearer token and cannot
forward arbitrary RPC operations. Mock mode uses deterministic in-process
fixtures and never contacts production.

The server binds to `127.0.0.1:4390` by default. A browser polls one bounded
`/api/snapshot` every five seconds; the snapshot is assembled from explicit
read-only operations. No inference endpoint is contacted and no LLM is used.

## Capability matrix

| Information | Source of truth | Existing operation | Update | Limitation / implementation |
|---|---|---|---|---|
| Runtime health | daemon transport | `GET /health` | 5s | Supported; timeout becomes stale/error |
| Workers | scheduler registry | `worker_list` | 5s | Supported; model/host enrichment is fixture/config only |
| Projects | task store | `project_list` | 10s target | Supported |
| Tasks | task store | `task_list`, `task_get` | 10s target | Supported; dependencies are not returned by current list response |
| Jobs/history | authoritative job store | `job_list` | 5s | Implemented additively; bounded cursor/filters |
| Events | append-only event log | `worker_events` | cursor | Supported; live first page is bounded |
| Approvals | principal store | `principal_pending`, `principal_status` | 10s | Supported as summaries; no mutation |
| Escalations | manager store | `escalation_list` | 10s | Supported |
| Integrations | task store | `integration_list` | 10s | Supported; decisions and landed outcomes remain distinct |
| Metrics/cost | metrics and policy stores | `bridge_metrics`, `cost_status` | 30s target | Supported; unknown remains unknown |
| Hardware telemetry | hosts/collectors | none | 5s target | Explicitly unavailable live; mock only. No remote collector installed |
| Tool execution/activity | adapter/session records | `telemetry_snapshot` | bounded cursor | Correlation/lifecycle evidence; detailed tool fields remain unknown until publisher activation |
| Source/worktree progress | registered worktree | none in current live protocol | bounded fixture summary | No arbitrary filesystem inspection |
| Per-worker inference | session/request records | none in current live protocol | aggregate counters only | Never attributed from endpoint totals |
| Operational warnings | deterministic classifier | mock evidence only | snapshot | Suspected and informational |

## Semantics

Task state is authoritative and is not inferred from job state. Worker
completion means output is available for review, not that a task, milestone, or
project is accepted. Integration records are displayed as requested, merged, or
landed only when the runtime reports the corresponding outcome. Missing token,
cost, telemetry, or principal data is not converted to zero.

## Security

The public surface is limited to `GET /api/health`, `GET /api/snapshot`, static
assets, and `POST /api/login`. The backend allowlists 13 read-only runtime
operations. There is no RPC proxy, filesystem browser, shell endpoint, job
dispatch, cancellation, approval, integration, or configuration mutation.
Worker and runtime text is escaped before DOM insertion. Runtime credentials
are environment-only. Loopback is the default; LAN access requires an
operator-managed HTTPS tunnel or reverse proxy and a protected environment.

The session cookie is HttpOnly, SameSite=Strict, and signed with a deployment
secret. This is intentionally a private-network foundation rather than a full
identity provider. Use an authenticated SSH tunnel for the development preview.

## Technology and deployment

The backend uses only the Python standard library and the existing repository's
Python runtime. The frontend is bundled vanilla JavaScript/CSS to avoid a node
build dependency and CDN supply-chain risk. A systemd user unit is provided in
`deploy/agent-bridge-dashboard.service`. It is independent of the runtime unit
and does not own its database or scheduler.

## Future additive extensions

The runtime now includes bounded, read-only `job_list` and deterministic
`telemetry_snapshot` operations. They are additive protocol-v1 operations and
must be activated by an approved runtime restart. The dashboard remains honest
when an older runtime rejects them: each capability is marked unavailable.

The PWA service worker caches only the application shell. It bypasses every
`/api/` request, so authenticated records and credentials are never cached.

## Live snapshot semantics

Live snapshots retain successful source results and expose `source_status`,
`unavailable`, `stale`, and `runtime_error` fields when an individual read
operation fails. The dashboard never replaces a failed live source with the
mock fixture. Runtime events are read incrementally from the last returned
cursor, with a maximum batch of 100 records per poll. A health failure returns
503; a partial source failure returns a stale, explicitly incomplete snapshot.

## Live Operations

Live Operations presents bounded worker timelines, assignments, activity phases,
tool outcomes, source/test timestamps, inference evidence, warnings, and human
intervention requirements where available. Missing measurements remain
unavailable rather than zero. Warnings combine independent signals and never
cancel, restart, approve, integrate, or create formal escalations.
