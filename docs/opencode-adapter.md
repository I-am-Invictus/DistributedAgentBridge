# OpenCode Worker Adapter (Phase 2A)

How DistributedAgentBridge drives real OpenCode servers as workers, what was
verified against the installed version, and what remains before the first
real worker is connected.

## 1. Verified OpenCode capabilities (installed version 1.18.27)

All endpoints below were taken from the **installed server's own OpenAPI
document** (`GET /doc` on a running `opencode serve` instance), not from
assumptions. The primary OpenCode session on thor128 runs
`opencode serve --hostname 0.0.0.0 --port 4097`; it was probed read-only and
was not modified.

| Capability | Endpoint | Notes |
| --- | --- | --- |
| Server health | `GET /global/health` | `{healthy: true, version}` |
| Create session | `POST /session?directory=<path>` | Body: `title`, `metadata`, optional `parentID`/`agent`/`model`. Returns `Session{id: "ses..."}`. |
| Submit task (async) | `POST /session/{id}/prompt_async` | Body: `parts: [{type: "text", text}]`. Returns **204 "Prompt accepted"** immediately; the agent loop runs independently. |
| Session status | `GET /session/status` | `{<sid>: {type: "idle" \| "busy" \| "retry"}}` |
| Wait for completion | `POST /api/session/{id}/wait` | Blocks until the agent loop is idle; **204** on success, 404 unknown session, 503 unavailable. |
| Read conversation | `GET /session/{id}/message` | `[{info, parts}]`; assistant `info.error` is a typed union (`MessageAbortedError`, `APIError`, `ContextOverflowError`, ...). |
| Files changed | `GET /session/{id}/diff` | `[{file, patch, additions, deletions, status}]` |
| Interrupt | `POST /session/{id}/abort` | Returns boolean; aborted work surfaces as `MessageAbortedError` on the assistant message. |
| Session metadata | `POST /session` body / `PATCH /session/{id}` | Used to stamp `bridge_job_id` onto the OpenCode side for traceability. |
| Worktrees | `POST /experimental/worktree` | Exists (`{name, startCommand}`); **not used in Phase 2A** (isolation policy is Phase 2B). |
| Sessions in separate directories | `directory` query param | Confirmed: each session can run in its own working directory. |

Auth: the server accepts HTTP Basic credentials from the environment variables
`OPENCODE_SERVER_USERNAME` / `OPENCODE_SERVER_PASSWORD`; every endpoint returns
401 without them when configured. The bridge reads these env vars at request
time and never stores credentials in the registry or logs them.

Model configuration stays inside OpenCode: the adapter sends **no** `model` or
`agent` fields, so each worker uses its own server-side configuration.

## 2. Adapter design

`src/agent_bridge/adapters/opencode.py` implements the existing
`WorkerAdapter` contract unchanged — job management, the state machine, the
MCP tools, and SQLite persistence are untouched.

```
BridgeService._build_opencode_adapter(worker)
    reads worker.metadata["opencode"] -> {url, username_env?, password_env?}
    builds OpenCodeAdapter(url=..., on_event, on_finish)

OpenCodeAdapter.submit(job)                  # returns immediately
    POST /session?directory=job.repo_path    # metadata: bridge_job_id
    POST /session/{sid}/prompt_async         # task as a single text part
    spawn background watcher task

watcher (background, off the MCP request path)
    poll GET /session/status until busy      # bounded race guard (30s)
    POST /api/session/{id}/wait              # blocks until idle (long timeout)
    GET  /session/{id}/message + /diff       # collect once, compact
    on_finish(...)                           # -> JobManager state transition

OpenCodeAdapter.cancel(job_id)
    POST /session/{sid}/abort                # worker confirms via
                                             # MessageAbortedError -> CANCELLED
```

Key properties:

- **Independent sessions.** One OpenCode session per bridge job, created with
  the job's `repo_path` as its directory. The job id is stamped into session
  metadata (`bridge_job_id`) and the mapping is held in the adapter.
- **Non-blocking.** `submit` returns after two fast HTTP calls. Completion is
  detected by a background watcher using the server's blocking `wait`
  endpoint — no continuous polling, and nothing is streamed to the
  orchestrator. Only a compact `JobResult` (summary, files changed, duration)
  reaches the bridge; raw conversation stays in OpenCode.
- **Busy-race guard.** `prompt_async` returns when the message is *queued*;
  calling `wait` before the loop starts could return immediately (false
  completion). The watcher first waits (bounded, 30s) for the session to
  report `busy`, then blocks on `wait`.
- **Failure semantics.**
  - Assistant `info.error` of any kind → job `FAILED` with `Name: message`.
  - `MessageAbortedError` → cancelled finish → bridge moves
    `CANCEL_REQUESTED → CANCELLED` (worker-confirmed cancellation).
  - Connection loss during the watch → job `FAILED` ("connection error").
  - Server unreachable at submit → `WorkerUnavailableError`; the scheduler
    fails that dispatch or keeps the job queued (auto-pick path).
- **Availability.** `is_available()` is a cached value updated by a background
  health probe (`GET /global/health`, 15s interval) and by request failures.
  The probe is synchronous-free by contract: it never blocks MCP handlers.
- **Shutdown.** Cancels watchers and the health task, closes the HTTP client.
  Bridge-side restart recovery is unchanged: jobs RUNNING at restart are
  marked FAILED (OpenCode sessions may outlive the bridge — see §4).

## 3. Configuration

Workers are declared in `config/workers.yaml` like any other worker; the
adapter-specific settings live under `metadata.opencode` (the only place a
server URL may appear):

```yaml
workers:
  - worker_id: thor128-opencode
    machine: thor128
    worker_type: opencode-session
    adapter: opencode
    available: true
    metadata:
      opencode:
        url: http://127.0.0.1:4097        # OpenCode server base URL
        # username_env: OPENCODE_SERVER_USERNAME   # defaults shown
        # password_env: OPENCODE_SERVER_PASSWORD
```

Credentials come from environment variables of the *bridge process*, never
from this file. The shipped registry keeps the mock workers unchanged; the
opencode entry above is an example to enable at deployment time.

## 4. Remaining work before connecting the first real worker

1. **Dedicated server instance (recommended).** The primary OpenCode session
   on thor128 (port 4097) manages this repository. For worker traffic, run a
   separate `opencode serve` instance (its own port, its own auth env vars,
   ideally its own config directory) so bridge jobs never interleave with the
   primary session. Nothing in the adapter requires this, but it isolates
   load, configuration, and session listings.
2. **Auth provisioning.** Set `OPENCODE_SERVER_USERNAME`/`OPENCODE_SERVER_PASSWORD`
   (or the overridden names) in the bridge process environment for each
   worker's server.
3. **Working-directory policy.** Phase 2A runs sessions directly in
   `job.repo_path`. Before real use on a shared repo, decide the isolation
   model: per-job clones or `POST /experimental/worktree` worktrees (Phase
   2B), plus the safety rules from the architecture doc (never auto-merge,
   never overwrite user changes).
4. **Orphaned sessions.** If the bridge restarts, RUNNING jobs are failed but
   their OpenCode sessions may still be running. Phase 2A does not reconcile
   them; an operator (or a future cleanup pass using session metadata
   `bridge_job_id`) should abort orphans.
5. **Long-running jobs.** `wait` uses a 6-hour ceiling; jobs expected to run
   longer need a different completion mechanism (e.g. the `session.execution.*`
   event stream).
6. **Permissions.** OpenCode sessions may raise permission requests (tool
   approvals). Phase 2A does not answer them; either configure the worker
   server's permission ruleset to non-interactive policies for bridge work,
   or add permission handling in Phase 2B.
7. **Multi-machine workers.** Connecting orin/thor workers means running an
   OpenCode server (or an SSH/tunnel path to one) on each execution machine
   and adding a registry entry — no code changes.

## 5. Testing approach

`tests/fake_opencode.py` is a scriptable stdlib fake of the verified API
subset (health, session create, prompt_async, status, wait, message, diff,
abort, basic auth, connection drop, hang/error/success completion modes).
`tests/test_opencode_adapter.py` (19 tests) covers session creation, task
submission, successful completion, failed execution, interruption,
connection loss, health/availability transitions, shutdown, restart recovery,
session-id ↔ job-id mapping, and service-level integration. No test touches a
real OpenCode server or the primary session.