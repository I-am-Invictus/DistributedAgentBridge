# Runtime Daemon — Deployment and Operations (Phase 4C)

**Status:** implemented and tested; **not deployed**. Every artifact in this
phase is a template: no systemd unit is installed, no service is started, no
production MCP configuration is changed, and the production database
(`data/agent_bridge.db`) is never touched by any test or script here.

## 1. What the daemon is

The persistent orchestration runtime is a long-lived process that owns
scheduling, worker monitoring, startup recovery, and durable state
**independently of any OpenCode session, MCP client, or stdio process
lifetime**. It wraps the existing `BridgeService` — there is no second
implementation of the job/task lifecycle — and adds:

- exclusive runtime ownership (a lease with an explicit `daemon` role),
- a loopback HTTP control API (versioned JSON protocol, bearer token),
- lifecycle sequencing (ownership → transport → recovery → readiness),
- graceful shutdown that preserves remote worker sessions and worktrees.

MCP servers can run against the daemon as **thin clients**: identical tool
names, schemas, and error contracts, but no scheduler, no watchers, no
recovery, and — critically — **client termination never cancels active jobs**.

```
OpenCode / MCP client
        │  MCP stdio (JSON-RPC)
        ▼
agent-bridge MCP server  ──(legacy mode)──► in-process BridgeService
        │
        └──(daemon mode)──► DaemonClient ──HTTP──► agent-bridge-runtime daemon
                                                        │ (owns the runtime)
                                                        ▼
                                              SQLite + worker adapters
```

## 2. Runtime modes

Mode selection is **explicit and fail-closed**. There is deliberately no
automatic detection or fallback: a fallback could create a competing
scheduler.

| Mode | Selected by | Behavior |
| --- | --- | --- |
| `legacy` (default) | no flags, or `--mode legacy` | In-process orchestration exactly as Phases 1–4B. Existing users keep a supported path without deploying the daemon. |
| `daemon` | `--mode daemon` or `AGENT_BRIDGE_RUNTIME_MODE=daemon` | Thin client of the daemon. Requires `--runtime-url` (or `AGENT_BRIDGE_RUNTIME_URL`) and `AGENT_BRIDGE_RUNTIME_TOKEN`; refuses to start without them. |

When the daemon is unreachable, daemon-mode tools report an explicit
`RuntimeUnavailableError` (surfaced as a clean MCP `ToolError`) — runtime
unavailability is never silently converted into a worker failure, and the
server never falls back to in-process scheduling.

## 3. Ownership model

Ownership is a lease file next to the database (`<db>.lease`), claimed under
a cross-process `flock` (`<db>.lease.lock`):

- The daemon claims the lease with `role: "daemon"` **before** any scheduler
  or recovery activity.
- A **second daemon refuses to start** against a live owner (exit code 1,
  `OwnershipConflictError`). A daemon never shares the runtime, even
  within one process.
- A **legacy in-process service** that finds a live daemon lease becomes a
  read-only peer: it serves reads but refuses every dispatching operation
  (`OwnershipLostError`) and never sweeps.
- Ownership loss **fences** the loser: mutating operations stop, the daemon
  stops serving, and the process exits non-zero so a supervisor (systemd)
  restarts it into the correct ownership state.
- A stale owner (heartbeat older than the TTL) is taken over; its next
  ownership check fences it (decision D3, unchanged from Phases 4A/4B).

## 4. Deployment (template — not installed by this phase)

| Piece | Path (template) | Install target (operator action) |
| --- | --- | --- |
| Env file | `config/runtime.example.env` | `~/.config/agent-bridge/runtime.env` (chmod 600) |
| Launch script | `scripts/run-runtime.sh` | invoked by the unit |
| systemd user unit | `deploy/agent-bridge-runtime.service` | `~/.config/systemd/user/agent-bridge-runtime.service` |
| Health check | `scripts/runtime-health.sh` | ad hoc / monitoring |
| Daemon-mode MCP | `scripts/run-bridge-daemon-mode.sh` | MCP client config (operator action) |

### 4.1 One-time setup

```bash
# 1. Private env file with a generated token.
install -m 700 -d ~/.config/agent-bridge
$EDITOR config/runtime.example.env   # set AGENT_BRIDGE_RUNTIME_TOKEN
cp config/runtime.example.env ~/.config/agent-bridge/runtime.env
chmod 600 ~/.config/agent-bridge/runtime.env

# 2. Install the unit template (after review) and start it.
cp deploy/agent-bridge-runtime.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user start agent-bridge-runtime
```

### 4.2 Verify

```bash
scripts/runtime-health.sh
# health:  {"status":"ok","protocol_version":1,...,"ready":true,...}
# ready:   yes

# Daemon-mode MCP server against the running daemon:
scripts/run-bridge-daemon-mode.sh --runtime-url http://127.0.0.1:4310
```

### 4.3 Lifecycle

```bash
systemctl --user status  agent-bridge-runtime
systemctl --user restart agent-bridge-runtime
systemctl --user stop    agent-bridge-runtime
```

`SIGTERM` triggers graceful shutdown: stop accepting, stop scheduling,
persist state, release the lease, exit 0. **Active remote worker sessions
and worktrees are preserved** — adapter shutdown cancels local watchers only,
and the next startup reattaches or collects them (Phase 4B recovery). Routine
shutdown never aborts worker sessions; explicit job cancellation is the only
path that does.

### 4.4 Rollback

Rollback is a configuration change, not a code change: point MCP clients
back at the legacy in-process server (`scripts/run-bridge.sh`, no
`--mode daemon`) and stop the daemon unit. The database schema is unchanged
by Phase 4C, so either mode reads the same store. While the daemon is live,
a legacy MCP server automatically becomes a read-only peer (it will refuse
dispatch) — stop the daemon first, then switch the client.

## 5. Control API

Loopback HTTP, JSON, bearer token on every endpoint (including `/health`):

| Endpoint | Method | Purpose |
| --- | --- | --- |
| `/health` | GET | Liveness + readiness + protocol version + pid + uptime |
| `/ready` | GET | Readiness only (200 when startup recovery finished) |
| `/v1/rpc` | POST | The 14 orchestration operations (mirrors the MCP tool surface 1:1) |

Every RPC envelope carries `protocol_version`; a mismatch is rejected
explicitly. Errors use a closed taxonomy with a stable HTTP status mapping
(`docs/phase-4a-hierarchical-orchestration.md` §6; implemented in
`src/agent_bridge/runtime/protocol.py`). Stack traces are logged
server-side, never sent to clients.

## 6. What this phase deliberately did NOT do

- **No deployment.** No unit installed, no service started, no port opened
  in production, no MCP client configuration changed.
- **No live E2E against real inference.** `scripts/e2e_daemon_real.py` is
  prepared but was **not executed** (it requires the dedicated worker server
  and credentials; see its docstring).
- **No Phase 4D/4E functionality.** The manager/orchestration layer above
  the runtime is out of scope; the runtime exposes orchestration operations
  only (no inference proxying, no shell execution endpoint).
- **No production database migration.** The Phase 4C changes are additive
  code paths; the existing schema and data are untouched.
# Read-only telemetry extensions

Protocol v1 now includes two additive operations for authenticated monitoring:

- `job_list`: bounded records from the authoritative job store. It supports
  `project_id`, `task_id`, `worker_id`, `state`, `cursor`, and `limit` filters.
- `telemetry_snapshot`: bounded job-correlated activity and event records. It
  exposes only compact metadata and explicit unknown attribution; it does not
  expose prompts, transcripts, credentials, shell output, or inference calls.

Both operations are read-only and preserve the existing job state machine. A
runtime restart is required to activate them in an already-running daemon.
