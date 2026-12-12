# DistributedAgentBridge — Architecture (Phase 1)

DistributedAgentBridge is a local MCP **stdio** server that lets a lead coding
agent (the *orchestrator*, e.g. OpenCode) delegate coding tasks to remote
worker agents **asynchronously**. This document describes the design, the
deployment topology rules it enforces, and what Phase 1 deliberately leaves
out.

## 1. The three concepts that must stay separate

Most confusion in agent-infra designs comes from conflating these. The bridge
treats them as distinct, independently placed components:

| Concept | What it is | Where it lives | Who talks to it |
| --- | --- | --- | --- |
| **Model inference server** | Serves a model's weights over an API (e.g. llama-swap + llama.cpp) | Any GPU host | Coding agents / adapters — **never the bridge core** |
| **Agent execution environment** | Where a coding agent process actually runs (shell, filesystem, tests, git) | The worker machine | The worker adapter |
| **Worker coordination** | Job queue, persistence, dispatch, cancellation — *this bridge* | The orchestrator host (thor128) | The MCP client (orchestrator) |

Consequences baked into the code:

1. **Inference host ≠ agent host ≠ coordination host.** A worker whose model
   is served on one machine but whose agent runs on another is a first-class
   case. `WorkerConfig.machine` names the *execution* host; the optional
   `inference_endpoint` is opaque metadata the core never dereferences.
2. **No hostname/IP in code.** All deployment details live in
   `config/workers.yaml`, the only place hostnames, model names, and endpoints
   may appear. Core modules (`models`, `storage`, `jobs`, `scheduler`,
   `service`, `server`) contain zero deployment constants.
3. **The bridge never requires OpenCode or this repo on an inference host.**
   Adding a worker means adding a YAML entry and (later) an adapter — never
   touching the model-serving infrastructure.
4. **Orchestrator ↔ workers communicate only through the bridge's MCP
   interface.** There is no shared-process assumption, no shared filesystem
   requirement, and no direct orchestrator-to-worker channel.
5. **Scaling out is additive.** Future Orin/Thor machines are new YAML entries
   (+ adapters), not code changes.

## 2. Component map

```
┌────────────────────────── thor128 (orchestrator host) ──────────────────────────┐
│                                                                                  │
│  Orchestrator (OpenCode + lead model)                                            │
│     │  MCP stdio (JSON-RPC on stdout; logs on stderr)                            │
│     ▼                                                                            │
│  ┌──────────────────────────── agent_bridge process ─────────────────────────┐   │
│  │  server.py        MCP presentation: 5 tools, ToolError mapping, lifespan  │   │
│  │  service.py       BridgeService: validation, worker callbacks, lifecycle  │   │
│  │  scheduler.py     dispatch + cancellation over the adapter registry       │   │
│  │  jobs.py          JobManager: the ONLY component that changes job state   │   │
│  │  storage.py       JobStore: SQLite (WAL, RLock), jobs + job_logs          │   │
│  │  adapters/        WorkerAdapter contract; MockWorker (phase 1)            │   │
│  │  config.py        YAML registry loader (hostnames enter ONLY here)        │   │
│  │  models.py        state machine, Job, pydantic response schemas           │   │
│  └────────────────────────────────────────────────────────────────────────────┘   │
└──────────────────────────────────────────────────────────────────────────────────┘
            │ submit/cancel (adapter interface)                ▲ result callbacks
            ▼                                                  │
┌────────────────────────── worker machines (later phases) ────────────────────────┐
│  thor128-2: coding agent (execution)  ◄──optional──  model inference server      │
│  orin-1 / orin-2 / ...: same pattern, added via YAML + adapter only              │
└──────────────────────────────────────────────────────────────────────────────────┘
```

Role distinctions, stated plainly:

- **Orchestrator** — the lead agent deciding *what* to delegate. Runs outside
  this process; talks MCP.
- **MCP server** (`server.py`) — protocol surface only. Thin handlers, no
  business logic.
- **Scheduler** (`scheduler.py`) — routes jobs to adapters, requests
  cancellation. Owns no job state.
- **Worker execution service** — the coding agent on a worker machine (phase
  1: `MockWorker` simulates it in-process). This is what executes code, runs
  tests, edits files.
- **Model inference server** — serves weights. Not part of the bridge; an
  adapter may use `inference_endpoint` to reach it, the core never does.
- **Coding-agent adapter** (`adapters/`) — the seam between the bridge and any
  execution backend. Real adapters (e.g. OpenCode on a remote host) implement
  `WorkerAdapter` without touching core logic.

## 3. Job lifecycle

States: `QUEUED → ASSIGNED → RUNNING → {COMPLETED | FAILED | CANCEL_REQUESTED}`
with `CANCEL_REQUESTED → {CANCELLED | COMPLETED | FAILED}` and
`QUEUED/ASSIGNED → {FAILED | CANCELLED}`.

Two edges deserve explanation:

- **`ASSIGNED → QUEUED`** exists solely for crash recovery (a job assigned but
  never started is requeued and re-dispatched at startup).
- **`RUNNING → CANCEL_REQUESTED`** is a *request*, not a cancellation. The
  worker must confirm (`confirm_cancel → CANCELLED`) or finish normally
  (`CANCEL_REQUESTED → COMPLETED`). Cancellation is cooperative; the bridge
  never kills work out from under a worker without its acknowledgment.

Terminal states (`COMPLETED`, `FAILED`, `CANCELLED`) have no outgoing edges;
`JobStore.set_state` validates every transition and raises
`InvalidTransitionError` otherwise. Only `JobManager` mutates state.

## 4. Persistence and recovery

- SQLite (`data/agent_bridge.db` by default), WAL mode, one connection behind
  an `RLock` — safe from MCP request handlers and worker callbacks alike.
- Two tables: `jobs` (state, result JSON, timestamps, status message) and
  `job_logs` (append-only raw log lines). **Raw logs never appear in status
  responses** — token efficiency is a design requirement; logs are fetched
  separately from the store.
- On startup (`BridgeService.startup`):
  - `RUNNING` jobs → `FAILED` ("interrupted by server restart; work lost").
    Phase 1 workers cannot resume mid-job; re-submitting the task is the
    contract.
  - `ASSIGNED` jobs → `QUEUED`, then re-dispatched if a worker is available.
- Timestamps are ISO 8601 UTC everywhere.

## 5. Async execution contract

`worker_start` returns as soon as the job is persisted and dispatched
(`ASSIGNED`/`RUNNING`). The job's lifetime is independent of the MCP request:

- Workers run as asyncio tasks (mock) or remote processes (future adapters);
  `submit` returns immediately after kickoff.
- Results arrive via worker callbacks into `JobManager`, then are read by
  `worker_status`/`worker_result`.
- The orchestrator polls; there is no streaming and no auto-notification.

## 6. Module layout

| Module | Responsibility |
| --- | --- |
| `models.py` | `JobState` machine, `Job`, `WorkerConfig`, pydantic response models |
| `storage.py` | `JobStore`: SQLite persistence + transition validation + logs |
| `jobs.py` | `JobManager`: creation, transitions, recovery, logs |
| `scheduler.py` | `Scheduler`: adapter registry, dispatch, cancellation |
| `service.py` | `BridgeService`: wiring, validation, worker callbacks, lifecycle |
| `server.py` | MCP server: 5 tools, `ToolError` mapping, lifespan |
| `__main__.py` | CLI: `--db`, `--config`; stdio run; stderr logging |
| `config.py` | YAML registry loader (the only hostname entry point) |
| `worker.py` | `MockWorker`: local stand-in for a real coding agent |
| `adapters/base.py` | `WorkerAdapter` contract + `WorkerUnavailableError` |
| `adapters/opencode.py` | `OpenCodeAdapter`: drives real OpenCode servers (Phase 2A) |

Deviation from the original plan: `config.py` and `service.py` were added as
separate modules to keep MCP presentation (`server.py`) cleanly separated from
job logic. Everything else matches the planned layout.

## 7. Tool error handling

Anticipated failures raise `ToolError` (clean message to the MCP client);
anything unexpected becomes `UnexpectedToolError` with the message withheld.
`worker_start` validates `task`/`repo_path` non-emptiness and checks
`worker_id` against the registry *before* creating the job, so bad requests
never leave orphan QUEUED jobs behind.

## 8. Phase 1 limitations (known, deliberate)

1. **Mock adapter only** *(at Phase 1; since superseded in part)*. Real
   coding-agent adapters were planned as phase 2+. The `WorkerAdapter`
   contract is the extension seam — and Phase 2A added the first real one:
   `OpenCodeAdapter` (see [opencode-adapter.md](opencode-adapter.md)).
2. **No background dispatcher loop.** Dispatch happens on submit and at
   startup recovery. A job queued while all workers are unavailable stays
   QUEUED until the next submit/restart triggers a dispatch attempt.
3. **No work resumption.** RUNNING jobs at restart are failed, not resumed.
4. **Single machine, single process.** No multi-bridge coordination, no remote
   worker networking, no authentication/transport security yet.
5. **Cooperative cancellation.** The bridge requests; the worker confirms. A
   non-cooperating worker would need an external kill mechanism (future
   adapters must define one). The OpenCode adapter uses the server's abort
   endpoint, which is cooperative.
6. **Git safety is out of scope for phase 1.** The planned model — worktrees
   per job, never auto-merge, never overwrite user changes — belongs to the
   real-adapter phase. (OpenCode worktree support exists server-side but is
   intentionally not wired up yet; see opencode-adapter.md §4.)

## 9. Extending: adding a real worker

1. Add an entry to `config/workers.yaml` (`worker_id`, `machine`, optional
   `model`/`inference_endpoint` as opaque metadata).
2. Implement `WorkerAdapter` (`submit`/`status`/`get_result`/`cancel`/
   `shutdown`/`is_available`) in `adapters/`.
3. Register it in `BridgeService._build_adapter` and add the adapter name to
   `SUPPORTED_ADAPTERS` in `config.py`.

No core logic changes. The orchestrator sees the same five tools either way.

This exact process produced the Phase 2A **OpenCode adapter**
(`adapters/opencode.py`, `SUPPORTED_ADAPTERS = ("mock", "opencode")`,
`_build_opencode_adapter` reading `metadata.opencode.url`): a worked reference
for any future backend. See [opencode-adapter.md](opencode-adapter.md).