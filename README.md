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
```

`machine` names where the coding agent runs; an optional `inference_endpoint`
is opaque metadata the bridge never dereferences (a worker's inference
environment may differ from its execution environment). See
[docs/architecture.md](docs/architecture.md) for the full topology rules.

## Tests

```bash
.venv/bin/pytest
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