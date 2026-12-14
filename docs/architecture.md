# DistributedAgentBridge — Architecture (Phases 1–2C)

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
┌────────────────────────── thor128 (orchestrator + bridge host) ───────────────────┐
│                                                                                    │
│  Orchestrator (OpenCode + lead model)                                              │
│     │  MCP stdio (JSON-RPC on stdout; logs on stderr)                              │
│     ▼                                                                              │
│  ┌──────────────────────────── agent_bridge process ─────────────────────────┐     │
│  │  server.py        MCP presentation: 5 tools, ToolError mapping, lifespan  │     │
│  │  service.py       BridgeService: validation, worker callbacks, lifecycle  │     │
│  │  scheduler.py     dispatch + cancellation over the adapter registry       │     │
│  │  jobs.py          JobManager: the ONLY component that changes job state   │     │
│  │  storage.py       JobStore: SQLite (WAL, RLock), jobs + job_logs +        │     │
│  │                   worktrees                                               │     │
│  │  worktrees.py     WorktreeManager: per-job git worktree isolation         │     │
│  │  adapters/        WorkerAdapter contract; MockWorker; OpenCodeAdapter     │     │
│  │  config.py        YAML registry loader (hostnames enter ONLY here)        │     │
│  │  models.py        state machine, Job, pydantic response schemas           │     │
│  └────────────────────────────────────────────────────────────────────────────┘     │
│                                          │ submit/cancel/status (HTTP + Basic auth)│
│                                          ▼                                         │
│  ┌─────────────── dedicated worker server (systemd user unit) ────────────────┐    │
│  │  opencode serve --hostname 127.0.0.1 --port 4098                           │    │
│  │  own XDG config/data/state/cache dirs; own credentials; isolated from the  │    │
│  │  primary OpenCode session (port 4097)                                      │    │
│  │  each job: its own session in its own git worktree under                  │    │
│  │  ~/.local/share/agent-bridge/worktrees/<repo>-<hash>/<job_id>             │    │
│  └──────────────────────────────────────┬─────────────────────────────────────┘    │
│                                         │ model inference (OpenAI-compatible API)  │
└─────────────────────────────────────────┼──────────────────────────────────────────┘
                                          ▼
┌────────────────────────── thor128-2 (inference host) ──────────────────────────────┐
│  Qwen4-35B-A3B via llama-swap — weights only; no OpenCode, no repo, no bridge      │
│  orin-1 / orin-2 / ...: same pattern, added via YAML + adapter only                 │
└─────────────────────────────────────────────────────────────────────────────────────┘
```

Role distinctions, stated plainly:

- **Orchestrator** — the lead agent deciding *what* to delegate. Runs outside
  this process; talks MCP. In Phase 2C the primary OpenCode instance
  registers the bridge as an MCP stdio server
  (`mcp.servers.agent-bridge` in `~/.config/opencode/opencode.jsonc`,
  launched via `scripts/run-bridge.sh`), so the orchestrator calls the five
  worker tools directly; delegation rules live in
  [orchestration.md](orchestration.md).
- **MCP server** (`server.py`) — protocol surface only. Thin handlers, no
  business logic.
- **Scheduler** (`scheduler.py`) — routes jobs to adapters, requests
  cancellation. Owns no job state.
- **Worker execution service** — the coding agent on a worker machine (Phase
  1: `MockWorker` simulates it in-process; Phase 2B: a dedicated
  `opencode serve` instance on thor128). This is what executes code, runs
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
- Three tables: `jobs` (state, result JSON, timestamps, status message),
  `job_logs` (append-only raw log lines), and `worktrees` (Phase 2B: one row
  per provisioned job worktree — `job_id`, `repo_path`, `branch`, `path`,
  `base`, `created_at`, `removed_at`). **Raw logs never appear in status
  responses** — token efficiency is a design requirement; logs are fetched
  separately from the store.
- On startup (`BridgeService.startup`), in order:
  1. **Reconcile** — for each adapter, abort orphaned remote sessions of jobs
     that are not terminal (OpenCode adapter: locate sessions via
     `GET /api/session` matched by the `agent-bridge <job_id>` title
     convention, then check message-log liveness; see
     [opencode-adapter.md](opencode-adapter.md)). Best effort — the session
     list can lag behind session creation.
  2. **Recover** — `RUNNING` jobs → `FAILED` ("interrupted by server restart;
     work lost; re-submit the task"). Workers cannot resume mid-job;
     re-submitting is the contract. `ASSIGNED` jobs → `QUEUED`.
  3. **Dispatch** — re-dispatch all queued jobs if a worker is available.
- **Recovery lease.** Steps 1–3 are guarded by a lease file next to the
  database (`<db>.lease`). The lease carries a `lease_id` ownership token,
  the owning pid, and a `heartbeat_at` timestamp refreshed every 10 s; a
  heartbeat older than the 60 s TTL marks the owner stale. When another
  *live* bridge process owns the lease with a fresh heartbeat, this process
  skips recovery entirely and serves read-only — otherwise a second
  session's bridge would abort jobs the first is actively watching. A lease
  whose pid is dead — or whose heartbeat has gone stale — is taken over at
  the next startup; a clean shutdown releases it, but only while the
  releasing process still owns it. Ownership is re-checked before every
  recovery phase and every dispatch sweep, so a bridge taken over by a live
  peer stops dispatching even while still alive. Two services in one process
  share one `lease_id`. Legacy payloads without `heartbeat_at` are honored
  conservatively (only dead-pid takeover).
- Timestamps are ISO 8601 UTC everywhere.

## 5. Async execution contract

`worker_start` returns as soon as the job is persisted and dispatched
(`ASSIGNED`/`RUNNING`). The job's lifetime is independent of the MCP request:

- Workers run as asyncio tasks (mock) or remote processes (future adapters);
  `submit` returns immediately after kickoff.
- Results arrive via worker callbacks into `JobManager`, then are read by
  `worker_status`/`worker_result`.
- The orchestrator polls; there is no streaming and no auto-notification.
- `worker_status` and `worker_result` carry a structured **`worktree`** block
  (`path`, `branch`, resolved `base` commit, `repo_path`) for jobs that use
  worktree isolation, so the orchestrator can review the diff
  (`git -C <path> diff <base>..<branch>`), run tests in the worktree, and
  integrate explicitly — review and integration are the orchestrator's job;
  the bridge never merges, pushes, or deletes (§10 of
  [orchestration.md](orchestration.md)).

## 6. Module layout

| Module | Responsibility |
| --- | --- |
| `models.py` | `JobState` machine, `Job`, `WorkerConfig`, `WorktreeInfo`, pydantic response models |
| `storage.py` | `JobStore`: SQLite persistence + transition validation + logs + worktree rows |
| `jobs.py` | `JobManager`: creation, transitions, recovery, logs |
| `scheduler.py` | `Scheduler`: adapter registry, dispatch, cancellation |
| `service.py` | `BridgeService`: wiring, validation, worker callbacks, lifecycle |
| `server.py` | MCP server: 5 tools, `ToolError` mapping, lifespan |
| `__main__.py` | CLI: `--db`, `--config`; stdio run; stderr logging |
| `config.py` | YAML registry loader (the only hostname entry point) |
| `worker.py` | `MockWorker`: local stand-in for a real coding agent |
| `worktrees.py` | `WorktreeManager`: per-job git worktrees (Phase 2B) |
| `adapters/base.py` | `WorkerAdapter` contract + `WorkerUnavailableError` + default `reconcile` |
| `adapters/opencode.py` | `OpenCodeAdapter`: drives real OpenCode servers (Phase 2A/2B) |

Support scripts (`scripts/`): `run-bridge.sh` (credential-sourcing launcher
for the bridge process), `e2e_opencode_real.py` (real single-job end-to-end
harness), and `e2e_concurrent_real.py` (Phase 2C concurrency/failure harness:
delegate → parallel primary work → review → integrate, plus conflict,
failure, cancellation, MCP-loss, and session-restart scenarios).

Deviation from the original plan: `config.py` and `service.py` were added as
separate modules to keep MCP presentation (`server.py`) cleanly separated from
job logic. Everything else matches the planned layout.

## 7. Tool error handling

Anticipated failures raise `ToolError` (clean message to the MCP client);
anything unexpected becomes `UnexpectedToolError` with the message withheld.
`worker_start` validates `task`/`repo_path` non-emptiness and checks
`worker_id` against the registry *before* creating the job, so bad requests
never leave orphan QUEUED jobs behind.

## 8. Limitations (known, deliberate)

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
6. **Git safety.** *Implemented in Phase 2B* for the OpenCode adapter:
   per-job worktrees from clean HEAD, dirty repos refused, worktrees
   preserved for review, never auto-merged, never auto-deleted, user branches
   never touched. See [opencode-adapter.md](opencode-adapter.md) §5.
7. **Reconciliation is best effort.** OpenCode 1.18.27's session list can lag
   behind session creation by minutes, so an orphaned session whose job was
   RUNNING at bridge restart might occasionally be missed by startup
   reconciliation; the job-state recovery (RUNNING → FAILED) is the
   authoritative part and always runs.
8. **Orphaned loops keep running until reconciled.** If the bridge crashes
   while a job is RUNNING, the worker-side OpenCode loop continues until
   startup reconciliation aborts it (or it finishes on its own). There is no
   worker-side TTL/kill switch.
9. **Worktrees accumulate.** Nothing deletes a job's worktree automatically;
   cleanup is an explicit operator action (commands in
   [opencode-adapter.md](opencode-adapter.md) §5).
10. **Single recovery owner per database** *(Phase 2C; lease v2 in Phase 3B)*.
    The lease guard lets only one live bridge process run
    reconcile/recover/dispatch for a given DB; additional live processes
    serve read-only. The lease carries a heartbeat (10 s default) and TTL
    (60 s default): a hung (not dead) owner is taken over automatically at
    the next startup, and the stale owner's next ownership check fences it
    from dispatching. Multiple processes may share one DB concurrently
    (WAL + busy timeout), but only the owner mutates job state from startup
    recovery. Residual gaps: the heartbeat write is not an atomic CAS (a
    takeover landing in that window is reasserted by the new owner's next
    heartbeat), and a read-only (never-owned) process can still dispatch
    jobs it accepted via `worker_start` — single-writer discipline for
    non-owners is operational, not enforced.
11. **Integration is orchestrator-side by design.** The bridge exposes
    worktree/branch/base information and nothing more; merging, cherry-pick,
    conflict resolution, and test verification after integration are
    performed by the primary agent with git-native commands
    ([orchestration.md](orchestration.md) §5–6). The bridge never merges,
    pushes, or deletes branches.

## 9. Extending: adding a real worker

1. Add an entry to `config/workers.yaml` (`worker_id`, `machine`, optional
   `model`/`inference_endpoint` as opaque metadata).
2. Implement `WorkerAdapter` (`submit`/`status`/`get_result`/`cancel`/
   `shutdown`/`is_available`) in `adapters/`.
3. Register it in `BridgeService._build_adapter` and add the adapter name to
   `SUPPORTED_ADAPTERS` in `config.py`.

No core logic changes. The orchestrator sees the same five tools either way.

This exact process produced the **OpenCode adapter** (Phases 2A/2B:
`adapters/opencode.py`, `SUPPORTED_ADAPTERS = ("mock", "opencode")`,
`_build_opencode_adapter` reading `metadata.opencode`, `_build_worktree_manager`
reading `metadata.worktree`): a worked reference for any future backend. See
[opencode-adapter.md](opencode-adapter.md).

## 10. Phase 2B: job ↔ session ↔ worktree mapping

One bridge job maps to exactly one OpenCode session and (for the OpenCode
adapter) at most one git worktree. The linkage is recorded in three places so
any side can be inspected from any other:

| Link | Where |
| --- | --- |
| job → session | bridge `job_logs` line `opencode session <sid> created`; session `metadata.bridge_job_id` / `metadata.bridge_worker_id`; session title `agent-bridge <job_id>` |
| job → worktree | bridge `worktrees` table (path, branch, base commit); job log `worktree ready at <path> (branch <branch>)` |
| session → worktree | session `directory` (the worktree path, passed as `?directory=` at creation); session `metadata` |

Lifecycle of a job's worktree:

- **created** at submit time, from the target repo's clean HEAD (dirty repos,
  untracked files included, are refused before any session is created), on
  branch `agent-bridge/<job_id>` under `<root>/<repo-name>-<sha1[:8]>/`.
- **reused** on re-dispatch of the same job (idempotent — never a second
  worktree or branch for one job).
- **preserved** after COMPLETED, FAILED, and CANCELLED jobs, for review.
- **removed only explicitly** (`WorktreeManager.remove`, `--force` for dirty
  trees); branches are never deleted by the bridge.
## 11. Phase 2C: primary-agent orchestration

Phase 2C wires the bridge into the **primary OpenCode agent** so one coding
agent can coordinate real parallel development behind the scenes:

```
User ──conversation──► Primary OpenCode agent (thor128)
                          │  MCP stdio (mcp.servers.agent-bridge)
                          ▼
                       agent_bridge process ──► dedicated worker server (4098)
                          │                         │ one session per job,
                          │                         │ in its own git worktree,
                          │                         │ Qwen4 inference (thor128-2)
                          ▼
      worker_start → job_id (immediate) … primary keeps working …
      worker_status (sparse) → worker_result (once, terminal)
      review: git diff in worktree + own test run
      integrate: explicit git merge of agent-bridge/<job_id> (never automatic)
```

- **Configuration**: `~/.config/opencode/opencode.jsonc` gains
  `mcp.servers.agent-bridge` (`type: local`,
  `command: [scripts/run-bridge.sh]`, 30 s tool timeout). Credentials stay in
  `~/.config/agent-bridge/bridge.env` (sourced by the launcher), never in
  config or source. The primary model configuration is untouched. New
  OpenCode sessions pick the server up at start; a running `opencode serve`
  instance needs a restart (`systemctl --user restart opencode-serve`).
- **Instructions**: the canonical delegation/review/integration guide is
  [orchestration.md](orchestration.md); the repo `AGENTS.md` and the global
  `~/.config/opencode/AGENTS.md` carry the operative rules and are loaded
  automatically by OpenCode (the global file hot-reloads into running
  sessions).
- **Concurrency**: `worker_start` returns in well under a second (persistence
  + kickoff); the worker's inference runs independently on its own schedule;
  the primary polls `worker_status` sparsely and pulls one compact result.
  No worker conversation ever enters the primary context; progress is not
  streamed.
- **Failure posture**: every failure path (worker error, server outage,
  cancellation, bridge crash, session restart) leaves an explicit job error
  and preserves the worktree/branch — nothing is silently discarded. The
  recovery lease (§4) keeps multiple bridge processes from interfering.
- **Verification**: `scripts/e2e_concurrent_real.py` proves the loop against
  the live worker — concurrent development with reviewed integration,
  merge-conflict resolution, worker failure during primary work,
  cancellation, MCP loss, and session restart.
