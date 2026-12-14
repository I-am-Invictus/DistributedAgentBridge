# OpenCode Worker Adapter (Phases 2A/2B)

How DistributedAgentBridge drives real OpenCode servers as workers, what was
**empirically verified** against the installed version (1.18.27) — including
the documented signals that turned out to be unreliable — how the dedicated
worker server is deployed, and how job sessions and worktrees are mapped,
inspected, and cleaned up.

## 1. Empirical reality of OpenCode 1.18.27

Everything below was probed against a live `opencode serve` (the dedicated
worker instance; the primary session on port 4097 was only read). The
OpenAPI document (`GET /doc`) describes a richer event/status surface than the
installed server actually emits — **several documented signals do not work**
and the adapter deliberately avoids them:

| Signal | Documented | Observed on 1.18.27 |
| --- | --- | --- |
| `GET /session/status` | `{<sid>: {type: idle\|busy\|retry}}` | **Empty map `{}`** even while a loop is actively running. Unusable. |
| `POST /api/session/{id}/wait` | Blocks until idle; 204/404/503 | **503 in ~0.1 s** while the loop runs; also 503 for fresh idle and completed sessions; 404 unknown. Unusable as a completion signal. |
| SSE `GET /event`, `GET /api/session/{id}/event` | Session lifecycle events | Only `server.connected` + heartbeats (10 s); **no session events** (experimental event system appears disabled). |
| `GET /api/session/active` | Active sessions | `{"data": {}}` throughout runs. |
| `GET /session/{id}/diff` | Files changed | **`[]`** even after successful runs that wrote files. |
| `GET /session` (list) | All sessions | **Project-scoped**: sessions in git-repo directories (e.g. job worktrees) are *missing*; only the server's default project shows. Accepts a `?directory=` filter. |
| `GET /api/session` (new list) | Paginated list | **Lists sessions across all projects** (`{data: [SessionV2Info...], cursor}`) — but items carry **no `metadata`**. |
| `GET /session/{id}` | Session info | Works for any project; `SessionV2Info` has **no state/status field**. |
| `GET /session/{id}/message` | Message log | **The only reliable signal.** Works cross-project. |

The message log's exact behavior (observed):

- `prompt_async` (204) immediately creates a user message **and an assistant
  placeholder**: `info.role="assistant"`, `parts=[]`, `time.created` set, **no
  `time.completed`**. Collecting at this point yields a false completion —
  this is what a naive status/diff-based watcher did.
- Parts then appear incrementally (`step-start`, `reasoning`, `tool`,
  `patch`, `text`, `step-finish`).
- A turn is finished when its assistant message carries `info.time.completed`.
  At turn boundaries the next placeholder appears within the same poll tick.
- `patch` parts carry `files`: **absolute paths** (includes `__pycache__`
  noise) — the reliable source for `files_changed` (the diff endpoint is kept
  only as a fallback).
- Assistant `info` carries the model as **flat `modelID`/`providerID`
  strings** and usage as `tokens {total, input, output, reasoning, cache}` —
  the OpenAPI schema instead describes a nested `model {id, providerID,
  variant?}` object. The driver reads the wire shape first and accepts the
  nested one as a fallback (confirmed on the first real run; plan §9 R2
  acceptance A1).
- Turns can be quiet for **6+ minutes** mid-flight (an assistant message with
  zero parts for ~6 min, then completing normally) — stall detection must be
  generous (default 900 s).
- The session list can **lag behind session creation by many minutes** (an
  E2E session was absent from `GET /session` at +2 min and present at +15
  min). Reconciliation is therefore best effort (§6).

Working endpoints the adapter relies on:

| Capability | Endpoint | Notes |
| --- | --- | --- |
| Health | `GET /global/health` | `{healthy, version}` |
| Create session | `POST /session?directory=<path>` | Body `title`, `metadata`; returns `Session{id}`. Works for arbitrary directories (worktrees). |
| Submit task | `POST /session/{id}/prompt_async` | `parts: [{type:"text", text}]`; 204 immediately. |
| Message log | `GET /session/{id}/message` | Completion + result + files-changed source. |
| Interrupt | `POST /session/{id}/abort` | Cooperative; surfaces as `MessageAbortedError` on the assistant message. |
| Cross-project list | `GET /api/session?limit=N` | `{data, cursor}`; match by title (no metadata in items). |
| Diff (fallback) | `GET /session/{id}/diff` | Usually empty on 1.18.27. |

Auth: HTTP Basic from env vars named by `metadata.opencode.username_env` /
`password_env` (defaults `OPENCODE_SERVER_USERNAME`/`OPENCODE_SERVER_PASSWORD`);
401 without them when configured. The bridge reads them at request time and
never stores or logs credentials. The adapter sends **no** `model`/`agent`
fields — model choice lives entirely in the worker server's own config.

## 2. Adapter design

`src/agent_bridge/adapters/opencode.py` implements the `WorkerAdapter`
contract; job management, the state machine, the MCP tools, and SQLite
persistence are untouched.

```
BridgeService._build_opencode_adapter(worker)
    metadata.opencode  -> {url, username_env?, password_env?,
                           poll_seconds?, quiet_seconds?, stall_timeout?}
    metadata.worktree  -> {root, base?}   -> WorktreeManager

OpenCodeAdapter.submit(job)                       # returns immediately
    WorktreeManager.create(repo, job_id)         # clean HEAD or refuse
    POST /session?directory=<worktree path>      # title "agent-bridge <job_id>",
                                                 # metadata bridge_job_id/worker_id
    POST /session/{sid}/prompt_async             # task as a single text part
    spawn background watcher task

watcher (background, off the MCP request path)
    poll GET /session/{sid}/message              # every poll_seconds (default 1 s)
      settle when: every assistant message has time.completed AND
                   the newest assistant message has text or an error
                   AND quiet for quiet_seconds (default 5 s)
      fail on:     assistant info.error (Name: message),
                   stall beyond stall_timeout (default 900 s),
                   connection loss -> "opencode connection error: ..."
    collect: summary (last assistant text), files_changed (patch parts'
             `files`, __pycache__ filtered; /diff as fallback), duration
    on_finish(...)                               # -> JobManager transition

OpenCodeAdapter.cancel(job_id)
    POST /session/{sid}/abort                    # worker confirms via
                                                 # MessageAbortedError -> CANCELLED

OpenCodeAdapter.reconcile(job_ids)               # startup, best effort
    GET /api/session?limit=200 -> match titles "agent-bridge <job_id>"
    message-log liveness: abort sessions whose assistant turns are not
    all completed, or that have no messages at all
```

Key properties:

- **Isolation.** One session per job, running inside the job's own git
  worktree (§5), never the user's checkout. `worker_status` and
  `worker_result` expose the worktree as a structured block (`path`,
  `branch`, resolved `base` commit) so the orchestrator can review and
  integrate the branch with git-native commands — the bridge itself never
  merges, pushes, or deletes (§5; [orchestration.md](orchestration.md)).
- **Message-derived completion.** No reliance on `/session/status`, `wait`,
  SSE, or `active` — all empirically dead on 1.18.27. The watcher's settle
  rule (all assistant turns completed + newest has text/error + quiet window)
  avoids both the placeholder false-completion and premature mid-flight
  collection; the stall timeout bounds genuinely wedged sessions.
- **Non-blocking.** `submit` returns after worktree provisioning and two fast
  HTTP calls. Only a compact `JobResult` (summary, files changed, duration)
  reaches the bridge; the raw conversation stays in OpenCode.
- **Failure semantics.**
  - Assistant `info.error` → job `FAILED` with `Name: message`.
  - `MessageAbortedError` → cancelled finish → `CANCEL_REQUESTED →
    CANCELLED` (worker-confirmed).
  - Connection loss during the watch → job `FAILED` ("opencode connection
    error: ..."); the worker's availability flipping is left to the health
    monitor.
  - Server unreachable at submit → `WorkerUnavailableError`; the scheduler
    fails that dispatch or keeps the job queued.
  - Session creation failure (e.g. 500) → job `FAILED`; **no worktree is left
    behind** (the session is only created after the worktree succeeds, and a
    failed submit fails the job explicitly).
- **Availability.** `is_available()` is cached, updated by a background health
  probe (`GET /global/health`) and by request failures; it never blocks MCP
  handlers.
- **Shutdown.** Cancels watchers and the health task, closes the HTTP client.
  Bridge restart recovery: reconcile → recover → dispatch (§6).

## 3. Configuration

### Registry (`config/workers.yaml`)

```yaml
workers:
  - worker_id: thor128-opencode-qwen4
    machine: thor128                    # agent EXECUTION host
    worker_type: opencode-session
    adapter: opencode
    available: true
    metadata:
      opencode:
        url: http://127.0.0.1:4098      # dedicated worker server (§4)
        username_env: OPENCODE_BRIDGE_WORKER_USERNAME   # defaults: OPENCODE_SERVER_USERNAME/PASSWORD
        password_env: OPENCODE_BRIDGE_WORKER_PASSWORD
        # poll_seconds: 1.0             # message-log poll interval
        # quiet_seconds: 5.0            # settle window after last completion
        # stall_timeout: 900.0          # max silence before FAILED
      worktree:
        root: /home/nmc220/.local/share/agent-bridge/worktrees
        # base: main                    # optional; default = repo's HEAD
```

`metadata.worktree.root` is required for the OpenCode adapter (else
`ConfigError` at startup); `base` must be a string if given. Credentials come
from the **bridge process environment**, never from this file. The distinct
`OPENCODE_BRIDGE_WORKER_*` names avoid clashing with the primary server's
`OPENCODE_SERVER_*` when both are configured in one environment.

### Bridge process credentials

`~/.config/agent-bridge/bridge.env` (chmod 600):

```sh
OPENCODE_BRIDGE_WORKER_USERNAME=agent-bridge-worker
OPENCODE_BRIDGE_WORKER_PASSWORD=<generated secret>
# Worker B (port 4099, Phase 3B R5):
OPENCODE_BRIDGE_WORKER2_USERNAME=bridge-worker2
OPENCODE_BRIDGE_WORKER2_PASSWORD=<generated secret>
```

Start the bridge through `scripts/run-bridge.sh`, which sources that file
(override with `AGENT_BRIDGE_ENV_FILE`) and execs
`.venv/bin/agent-bridge "$@"`.

## 4. Dedicated worker server (deployment)

Bridge jobs must never interleave with the primary OpenCode session (port
4097, which manages this repository). A **dedicated** `opencode serve` runs
with fully isolated XDG directories and its own credentials, managed by a
systemd user unit:

| Piece | Path |
| --- | --- |
| Unit | `~/.config/systemd/user/agent-bridge-opencode-worker.service` |
| Server config | `~/.config/agent-bridge-worker/opencode/opencode.json` |
| Data / state / cache | `~/.local/share/agent-bridge-worker`, `~/.local/state/agent-bridge-worker`, `~/.cache/agent-bridge-worker` |
| Server credentials | `~/.config/agent-bridge/worker-serve.env` (chmod 600): `OPENCODE_SERVER_USERNAME`, `OPENCODE_SERVER_PASSWORD` |

Unit essentials:

```ini
[Service]
WorkingDirectory=/home/nmc220
Environment=XDG_CONFIG_HOME=/home/nmc220/.config/agent-bridge-worker
Environment=XDG_DATA_HOME=/home/nmc220/.local/share/agent-bridge-worker
Environment=XDG_STATE_HOME=/home/nmc220/.local/state/agent-bridge-worker
Environment=XDG_CACHE_HOME=/home/nmc220/.cache/agent-bridge-worker
Environment=OPENCODE_DISABLE_AUTOUPDATE=true
EnvironmentFile=/home/nmc220/.config/agent-bridge/worker-serve.env
ExecStart=/home/nmc220/.opencode/bin/opencode serve --hostname 127.0.0.1 --port 4098
Restart=always
RestartSec=5
```

Worker model config (`.../agent-bridge-worker/opencode/opencode.json`):
`model: "thor2/qwen4-35b-a3b"`, provider `thor2` = `@ai-sdk/openai-compatible`
with `baseURL: "http://127.0.0.1:8082/v1"` (the llama-swap endpoint on
thor128-2 — **inference only**; no OpenCode, repo, or bridge runs there),
`permission: {"*": "allow"}` (non-interactive; bridge jobs cannot answer
permission prompts).

Exact commands:

```bash
# lifecycle
systemctl --user status agent-bridge-opencode-worker
systemctl --user restart agent-bridge-opencode-worker
systemctl --user stop agent-bridge-opencode-worker
systemctl --user start agent-bridge-opencode-worker

# health / inspection (credentials from worker-serve.env)
set -a; . ~/.config/agent-bridge/worker-serve.env; set +a
curl -su "$OPENCODE_SERVER_USERNAME:$OPENCODE_SERVER_PASSWORD" \
  http://127.0.0.1:4098/global/health
curl -su "$OPENCODE_SERVER_USERNAME:$OPENCODE_SERVER_PASSWORD" \
  "http://127.0.0.1:4098/api/session?limit=20"

# logs
journalctl --user -u agent-bridge-opencode-worker -f
tail -f ~/.local/share/agent-bridge-worker/opencode/log/*.log
```

### Second worker: worker2 (port 4099, Phase 3B R5)

Worker B mirrors worker A exactly — same `opencode serve` binary, same
provider config (provider `thor2` → `http://127.0.0.1:8082/v1`, model
`qwen4-35b-a3b`, `permission: {"*": "allow"}`) — with everything isolated
along a parallel axis:

| Piece | Worker A | Worker B (worker2) |
| --- | --- | --- |
| Port | 4098 | 4099 |
| Unit | `agent-bridge-opencode-worker.service` | `agent-bridge-opencode-worker2.service` |
| XDG dirs | `agent-bridge-worker` (config/data/state/cache) | `agent-bridge-worker2` (config/data/state/cache) |
| Server credentials | `worker-serve.env` (`OPENCODE_SERVER_*`) | `worker2-serve.env` (`OPENCODE_SERVER_*`) |
| Bridge-side credentials | `OPENCODE_BRIDGE_WORKER_*` | `OPENCODE_BRIDGE_WORKER2_*` |
| Registry entry | `thor128-opencode-qwen4` | `thor128-opencode-qwen4-b` (`max_concurrent_jobs: 1`) |
| Worktree root | `…/agent-bridge/worktrees` | `…/agent-bridge/worktrees/worker-b` |

Both entries declare `inference_group: qwen4-thor128-2`; the registry's
`inference:` section caps the group at 2 concurrent jobs total (decision D5).
Lifecycle and health commands are worker A's with the `worker2`/4099
substitutions:

```bash
systemctl --user status agent-bridge-opencode-worker2
set -a; . ~/.config/agent-bridge/worker2-serve.env; set +a
curl -su "$OPENCODE_SERVER_USERNAME:$OPENCODE_SERVER_PASSWORD" \
  http://127.0.0.1:4099/global/health
journalctl --user -u agent-bridge-opencode-worker2 -f
```

#### Removing worker2

1. `systemctl --user disable --now agent-bridge-opencode-worker2`
2. Registry: set the `thor128-opencode-qwen4-b` entry `available: false`
   (soft) or delete the entry (hard) in `config/workers.yaml`.
3. Optional cleanup: the unit file, the four `agent-bridge-worker2` XDG
   dirs, `worker2-serve.env`, the `OPENCODE_BRIDGE_WORKER2_*` lines in
   `bridge.env`, and `…/agent-bridge/worktrees/worker-b` (after reviewing
   any preserved job worktrees).
4. Nothing else is affected: worker A, the primary server, llama-swap on
   thor128-2, and the tunnel are independent of worker2.

#### Inference tunnel dependency (decision D6)

Both workers reach Qwen4 on thor128-2 through a **local port forward**:

```
127.0.0.1:8082 (thor128)  --ssh-->  127.0.0.1:8081 (thor128-2, llama-swap)
```

The tunnel is a bare `ssh` process — deliberately not systemd-managed (D6):

```bash
ssh -NT -o BatchMode=yes -o ExitOnForwardFailure=yes \
    -o ServerAliveInterval=30 -o ServerAliveCountMax=3 \
    -L 127.0.0.1:8082:127.0.0.1:8081 nmc220@thor128-2
```

Operational assumptions:

- It has no boot persistence: after a thor128 reboot it must be re-established
  manually (the command above; the running instance uses exactly these flags).
- If it dies, worker servers stay *healthy* (`/global/health` does not touch
  :8082) but jobs fail at inference time. Detect with a smoke job or
  `scripts/verify_worker_config.py` (compares the registry's expected
  `inference_endpoint` against each server's provider config), then
  re-establish the tunnel.
- Nothing in the bridge or the workers should restart, reconfigure, or
  monitor llama-swap on thor128-2 — inference infrastructure is out of scope
  by design (docs/architecture.md §1).

The primary instance (`~/.config/systemd/user/opencode-serve.service`, port
4097, `OPENCODE_SERVER_*` env) must not be modified for bridge work; the two
servers share nothing but the host.

## 5. Worktree lifecycle and mapping

`src/agent_bridge/worktrees.py` (`WorktreeManager`) — adapter-independent,
backed by the `worktrees` SQLite table:

- **Layout**: `<root>/<repo-name>-<sha1-of-repo-path[:8]>/<job_id>` on branch
  `agent-bridge/<job_id>`, created from `base` (default: the repo's clean
  HEAD). Per-repo namespacing keeps multiple target repos separate.
- **Preconditions enforced before any session exists**: path must be a git
  repository; the working tree must be **clean** (untracked files included —
  a dirty repo fails the job explicitly); branch must not already exist;
  `job_id` must match `[A-Za-z0-9][A-Za-z0-9._-]*`; the worktree root may not
  live inside the target repo.
- **Idempotent per job**: re-dispatching a job reuses its worktree; a missing
  directory is an error, never a silent recreate.
- **Preserved** after COMPLETED / FAILED / CANCELLED. `remove(job_id)`
  refuses a dirty worktree without `force`, prunes gracefully when the
  directory is already gone, and **never deletes branches** (the human merges
  or discards).
- **Mapping** (three independent links, so any side can be inspected from any
  other):
  - job → session: `job_logs` line `opencode session <sid> created`;
    session `metadata.bridge_job_id`; session title `agent-bridge <job_id>`
    (the title is what startup reconciliation matches on, since
    `GET /api/session` items carry no metadata).
  - job → worktree: `worktrees` table row; job log `worktree ready at <path>
    (branch <branch>)`.
  - session → worktree: the session's `directory` (created with
    `?directory=<worktree path>`).

Inspect / cleanup commands:

```bash
DB=data/agent_bridge.db     # bridge database for the deployment

# job -> worktree mapping
sqlite3 "$DB" "SELECT job_id, path, branch, base, removed_at FROM worktrees;"

# what the target repo knows about bridge branches/worktrees
git -C <repo_path> worktree list
git -C <repo_path> branch --list 'agent-bridge/*'

# review a finished job's changes
git -C <worktree path> status
git -C <worktree path> diff main...HEAD    # or: git -C <worktree> log --oneline

# remove a worktree after review (branch is preserved)
#   via python: WorktreeManager(store=...).remove(job_id, force=True)
git -C <repo_path> worktree remove --force <worktree path>
git -C <repo_path> branch -D agent-bridge/<job_id>   # only when discarding
```

## 6. Recovery and reconciliation

`BridgeService.startup()` runs, in order:

1. **Reconcile** (per adapter, per-adapter try/except): collect job ids not
   in a terminal state; for OpenCode, `GET /api/session?limit=200`, match
   titles `agent-bridge <job_id>`, then check message-log liveness — a
   session whose assistant turns are not all completed, or that has no
   messages at all, is aborted (`POST /session/{sid}/abort`).
2. **Recover**: `RUNNING` → `FAILED` ("interrupted by server restart; work
   lost, re-submit the task"); `ASSIGNED` → `QUEUED`.
3. **Dispatch** queued jobs.

The summary (`{"reconciled", "recovered", "dispatched"}`) is logged at startup.
Recovery ownership is guarded by a **lease** (`<db>.lease`): the file carries
a `lease_id` ownership token, the owner pid, and a `heartbeat_at` timestamp
refreshed every 10 s (TTL 60 s). A second bridge process that starts while
another live bridge owns the database with a fresh heartbeat skips
reconcile/recover/dispatch and serves read-only, so it cannot abort sessions
the owner is actively watching. A lease with a dead pid — or a live pid
whose heartbeat has gone stale (hung owner) — is taken over at the next
startup; ownership is re-checked before every recovery phase and dispatch
sweep, so a taken-over bridge stops dispatching new work even while still
alive. A clean shutdown releases the lease only while the releasing process
still owns it. Legacy lease files without `heartbeat_at` are honored
conservatively: only a dead pid is taken over.

**Known limitations (deliberate, documented):**

- Reconciliation is **best effort**: the session list can lag session
  creation by minutes, and title matching only finds sessions the adapter
  itself created. An orphan may occasionally be missed; the job-state
  recovery is the authoritative part and always runs.
- Between a bridge crash and the next startup, an orphaned OpenCode loop
  keeps running (it finishes on its own or is aborted at the next startup).
- Reconcile aborts sessions whose turns are not all completed — including one
  that *just* finished its final turn but whose completion hadn't been
  collected. The job is failed either way; re-submitting is the contract.
- Uncertain jobs are **never silently marked**: every failure path produces
  an explicit error message on the job (`worker unavailable`, `connection
  error`, `Name: message` from the assistant, stall timeout, or the restart
  message above).

## 7. Testing

- `tests/fake_opencode.py` — scriptable stdlib fake of the *empirical* API
  subset: real `wait` semantics (404/503/204), `drop_on_message` (connection
  loss mid-poll), `fail_session_creation`, hang/error/text completion modes,
  basic auth, health flips, `GET /api/session` in the real `{data, cursor}`
  shape. (`fake.stop()` alone does **not** simulate a dead server: orphaned
  daemon handler threads keep serving established keep-alive connections —
  hence the explicit switch.)
- `tests/test_opencode_adapter.py` (30 tests) — session creation/mapping,
  submission, completion (including fast completion and placeholder
  mid-flight guards), worker errors, abort/cancel, connection loss, stall
  timeout, health/availability, shutdown, restart recovery, reconcile
  (title matching, liveness inference, metadata-only sessions ignored),
  worktree config validation, service integration.
- `tests/test_worktrees.py` (17 tests) — real temp git repos: isolated
  creation, base override, dirty/untracked refusal, existing-branch refusal,
  invalid job ids, root-inside-repo refusal, re-dispatch reuse, distinct
  worktrees per job, removal semantics (force, prune, branch preservation).
- `scripts/e2e_opencode_real.py` — **real** end-to-end harness: drives the
  MCP stdio interface (via `scripts/run-bridge.sh`) against a disposable repo
  and the live dedicated worker server. Scenarios: success (immediate job
  id, worktree, real Qwen4 work, files changed, independent test re-run in
  the worktree, primary repo untouched), cancellation (worktree preserved),
  worker-server outage mid-job (explicit FAILED + clean dispatch failure
  during the outage + restart), and bridge SIGKILL mid-job (restart →
  explicit FAILED + orphan session reconciled). Takes several minutes per
  scenario because inference is slow; never touches the primary session or
  non-disposable repos.
- `scripts/e2e_concurrent_real.py` — **Phase 2C** real harness for primary
  agent orchestration: concurrent development (worker implements a geometry
  module + tests while the primary implements packaging/docs, then scope
  check, independent test run, explicit merge, combined tests), merge
  conflict resolution keeping both sides, worker failure while the primary
  keeps working, cancellation, MCP loss (bridge SIGKILL → fresh bridge takes
  over), and session restart (orphan reconciliation). Same preconditions
  and safety rules as the script above.