# DistributedAgentBridge

A local MCP **stdio** server that lets a lead coding agent delegate coding
tasks **asynchronously** to remote worker agents. Jobs are persisted in SQLite,
survive server restarts, and are fetched by job id — the submitting request
never blocks on execution.

The bridge is **model-agnostic**: it manages coding-agent *execution*, not
prompt submission to an inference API. Model inference endpoints, agent
execution environments, and worker coordination are three separate concepts;
only the third is this bridge.

## Quick start

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"

# run the MCP stdio server (logs go to stderr; stdout is JSON-RPC only)
.venv/bin/agent-bridge --db data/agent_bridge.db --config config/workers.yaml
```

Register the server with your MCP client (e.g. OpenCode) as a stdio server
pointing at the `agent-bridge` command above.

For the OpenCode worker, start the bridge through `scripts/run-bridge.sh`,
which sources the worker-server credentials from
`~/.config/agent-bridge/bridge.env` before exec (see
[docs/opencode-adapter.md](docs/opencode-adapter.md) §4 for the dedicated
worker server setup):

```bash
scripts/run-bridge.sh            # same flags as agent-bridge
```

## Tools

| Tool | Purpose |
| --- | --- |
| `worker_list` | Configured workers, availability, active job counts |
| `worker_start` | Submit a task (`task`, `repo_path`, optional `worker_id`, `metadata`); returns immediately with a `job_id` |
| `worker_status` | Compact status for a job (no raw logs) |
| `worker_result` | Stored result or error for a finished job |
| `worker_cancel` | Request cancellation; running work is confirmed by its worker |

Typical flow: `worker_start` → poll `worker_status` until `is_terminal` →
`worker_result`.

## Worker registry

Workers live in `config/workers.yaml` — the **only** place hostnames, model
names, and inference endpoints may appear. Core code hardcodes none of them.

```yaml
mock:
  delay_seconds: 2.0

workers:
  - worker_id: thor128-2-qwen4
    machine: thor128-2          # agent EXECUTION host
    worker_type: remote-model
    model: qwen4-35b-a3b
    adapter: mock               # "mock" or "opencode" (see docs)
    available: true

  - worker_id: thor128-opencode-qwen4
    machine: thor128            # a *dedicated* opencode serve instance
    worker_type: opencode-session
    adapter: opencode
    available: true
    metadata:
      opencode:
        url: http://127.0.0.1:4098
        username_env: OPENCODE_BRIDGE_WORKER_USERNAME
        password_env: OPENCODE_BRIDGE_WORKER_PASSWORD
      worktree:
        root: /home/nmc220/.local/share/agent-bridge/worktrees
```

`machine` names where the coding agent runs; an optional `inference_endpoint`
is opaque metadata the bridge never dereferences (a worker's inference
environment may differ from its execution environment). The OpenCode worker's
model (Qwen4 on thor128-2) is configured *inside that server's own*
`opencode.json` — the bridge only knows the server URL. See
[docs/architecture.md](docs/architecture.md) for the full topology rules.

OpenCode jobs each get their own git worktree (branch `agent-bridge/<job_id>`)
created from the target repo's clean HEAD; worktrees are preserved for review
and removed only explicitly. Setup, lifecycle, mapping, and cleanup commands
are documented in [docs/opencode-adapter.md](docs/opencode-adapter.md).

## Tests

```bash
.venv/bin/pytest                # hermetic; no real server needed

# real single-job E2E against the live dedicated worker server (needs the
# deployment from docs/opencode-adapter.md §4; several minutes per scenario
# because inference is slow):
.venv/bin/python scripts/e2e_opencode_real.py

# Phase 2C concurrency/failure E2E (same preconditions; drives the full
# delegate -> parallel work -> review -> integrate loop plus the failure
# scenarios):
.venv/bin/python scripts/e2e_concurrent_real.py
```

## Scope

**Phase 1 (foundation):**

- Dispatch happens on submit and at startup recovery; there is no background
  dispatcher loop yet.
- Crash recovery: jobs RUNNING at restart are marked FAILED (work lost); jobs
  ASSIGNED but not started are requeued and re-dispatched.
- Single SQLite database; no multi-machine scheduling or remote worker
  networking yet.

**Phase 2A (OpenCode adapter):**

- `OpenCodeAdapter` drives real OpenCode servers (`opencode serve`) over their
  HTTP API: one independent session per job, async submission,
  server-confirmed cancellation, health-based availability. Mock workers are
  unchanged and remain the default. See
  [docs/opencode-adapter.md](docs/opencode-adapter.md) for the verified API
  surface, configuration, and what remains before connecting a real worker.

**Phase 2B (one real worker, end to end):**

- A **dedicated** `opencode serve` instance (port 4098, own XDG dirs, own
  credentials, systemd-managed) runs as the first real worker, using Qwen4 on
  thor128-2 for inference. The primary OpenCode session is untouched.
- **Per-job git worktrees** (`WorktreeManager`): clean-HEAD isolation, dirty
  repos refused, worktrees preserved for review, never auto-merged or deleted.
- **Message-derived completion detection.** On OpenCode 1.18.27 the documented
  liveness signals (`/session/status`, `/api/session/{id}/wait`, SSE events,
  `/session/{id}/diff`) are unreliable or empty, so the watcher derives
  completion from the message log; see opencode-adapter.md §1–2 for the
  empirical findings this is based on.
- **Startup reconciliation.** Orphaned OpenCode sessions of non-terminal jobs
  are located (via `GET /api/session` + the `agent-bridge <job_id>` title
  convention) and aborted before job-state recovery.
- Verified end to end by `scripts/e2e_opencode_real.py` against the live
  worker: success, cancellation, server outage, and bridge-crash recovery.

**Phase 2C (primary-agent orchestration):**

- The primary OpenCode instance registers the bridge as an MCP **stdio**
  server (`mcp.servers.agent-bridge` in `~/.config/opencode/opencode.jsonc`,
  launched via `scripts/run-bridge.sh`); the primary agent calls the worker
  tools directly and the user only ever talks to one agent.
- **Orchestration instructions** for the primary agent:
  [docs/orchestration.md](docs/orchestration.md) (canonical), summarized in
  the repo `AGENTS.md` and the global `~/.config/opencode/AGENTS.md`.
- `worker_status`/`worker_result` now return a structured **`worktree`**
  block (`path`, `branch`, resolved `base` commit) so the primary agent can
  review diffs, run tests in the worktree, and integrate **explicitly** with
  git-native commands. The bridge never merges, pushes, or deletes.
- **Recovery lease** (`<db>.lease`): only one live bridge process owns
  startup recovery (reconcile/recover/dispatch) per database; a second live
  bridge serves read-only instead of aborting jobs the owner is watching. A
  lease with a dead pid is taken over automatically.
- Verified by `scripts/e2e_concurrent_real.py`: concurrent development
  (worker implements a module while the primary implements packaging/docs,
  then reviewed merge + combined tests), merge conflicts, worker failure,
  cancellation, MCP loss, and session restart — all against the live worker.