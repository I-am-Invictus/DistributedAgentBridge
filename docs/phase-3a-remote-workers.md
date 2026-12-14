# Phase 3A — Distributed Worker Architecture & Remote Execution Design

> **Superseded for Phase 3B** by [ADR-0001](adr/0001-local-execution-independent-inference.md)
> and [docs/phase-3b-revised-plan.md](phase-3b-revised-plan.md): remote execution
> on thor128-2 is no longer the target architecture; agent execution is local
> (thor128) with independent inference. Kept as the historical design record —
> its protocol/git-sync/worker-service material is parked under
> `parked/phase-3b-remote/` for a possible future distributed phase.

Status: **design only — no code, schema, migration, MCP signature, service, or
commit changes in this phase.** This document audits the current implementation,
identifies every local-only assumption, and specifies the smallest architecture
that moves OpenCode worker execution to a second physical machine (thor128-2)
while keeping the central Agent Bridge on thor128.

Scope guard: orin-1 and orin-2 are **not** touched, inspected, configured, or
relied on anywhere in this design. They remain future fleet members only.

---

## 0. Executive summary

- The bridge core (job state machine, SQLite store, scheduler, MCP tools,
  recovery) is **already machine-agnostic** and needs no redesign. The only
  single-machine coupling lives in two places: `WorktreeManager` (local git +
  local filesystem) and the fact that `OpenCodeAdapter` hands the OpenCode
  server a **local worktree path** on the same host.
- Recommendation: keep the bridge as the sole coordinator on thor128 and add a
  **thin `RemoteWorkerAdapter`** plus a **separate remote-worker service** on
  thor128-2. The remote-worker service owns the local OpenCode server, the
  local repo checkout/worktrees, execution, monitoring, cancellation, cleanup,
  and Git push-back. It reuses a **refactored OpenCode session-driver** (the
  session/prompt/watch/collect logic extracted from `OpenCodeAdapter`), so we
  do not duplicate the empirically-hard-won completion detection.
- The hardest problem is Git synchronization across machines. Recommendation:
  a **per-repo bare "exchange" remote on thor128** as the single integration
  point; the remote worker clones/fetches from it, verifies the base SHA, works
  in a local worktree, commits, and pushes the `agent-bridge/<job_id>` branch
  back. The bridge fetches the branch into the primary checkout for review.
  **Automatic merges remain prohibited.**
- Transport: private LAN/VPN, HTTP(S) with a shared bearer token, pull-based
  (bridge → worker only). No public exposure; llama-swap/inference is never part
  of the worker protocol.
- No MCP tool signature changes and (optionally) no DB schema changes are
  required; the design prefers additive `metadata` fields over migrations.

---

## 1. Current architecture diagram

```
┌──────────────────────────── thor128 (one machine, one filesystem) ───────────────────────────┐
│                                                                                               │
│  Primary OpenCode agent (lead model)                                                          │
│        │ MCP stdio (JSON-RPC)                                                                 │
│        ▼                                                                                      │
│  ┌──────────────────────── agent_bridge process ────────────────────────┐                     │
│  │ server.py    MCP presentation: 5 tools, ToolError mapping, lifespan  │                     │
│  │ service.py   BridgeService: wiring, callbacks, startup recovery,     │                     │
│  │              recovery lease (<db>.lease, pid-based)                  │                     │
│  │ scheduler.py dispatch + cancel over adapter registry (first-fit)     │                     │
│  │ jobs.py      JobManager: ONLY state mutator; crash recovery          │                     │
│  │ storage.py   JobStore: SQLite WAL + RLock (jobs, job_logs, worktrees)│                     │
│  │ worktrees.py WorktreeManager: per-job git worktrees  ◄── LOCAL git/FS│                     │
│  │ adapters/    WorkerAdapter contract; MockWorker; OpenCodeAdapter     │                     │
│  │ config.py    YAML registry loader (only hostname entry point)        │                     ││
│  │ models.py    state machine, Job, WorktreeInfo, response schemas      │                     │
│  └───────┬───────────────────────────────────────────┬──────────────────┘                     │
│          │ submit/cancel/status (HTTP + Basic auth)   │ local git worktree add/remove          │
│          ▼                                            ▼                                        │
│  ┌───────────────────────────────┐        ┌──────────────────────────────────────┐            │
│  │ dedicated worker server (4098)│        │ ~/.local/share/agent-bridge/worktrees │            │
│  │ opencode serve, own XDG dirs, │        │   <repo>-<hash>/<job_id>  (branch     │            │
│  │ own credentials               │        │   agent-bridge/<job_id>, from clean   │            │
│  │                               │        │   HEAD of the LOCAL repo_path)        │            │
│  └───────────────┬───────────────┘        └──────────────────────────────────────┘            │
│                  │ model inference (OpenAI-compatible)                                         │
└──────────────────┼────────────────────────────────────────────────────────────────────────────┘
                   ▼
┌────────────────────────── thor128-2 (inference host ONLY) ────────────────────────────────────┐
│  Qwen4-35B-A3B via llama-swap — weights only. No OpenCode, no repo, no bridge, no worktrees.   │
│  orin-1 / orin-2: future members, added via YAML + adapter only (NOT touched in this phase).    │
└────────────────────────────────────────────────────────────────────────────────────────────────┘
```

Key point: **bridge, OpenCode worker server, target repo, and worktrees all
share one filesystem on thor128.** The remote worker would break exactly this
assumption.

---

## 2. Audit — where the implementation assumes one machine

Every local-only assumption, with the exact file/function. Nothing below is
"redesign for its own sake"; each is a concrete blocker for remote execution.

### 2.1 `WorktreeManager` — hard local git + filesystem (`src/agent_bridge/worktrees.py`)

| Location | Assumption |
| --- | --- |
| `_toplevel()` worktrees.py:185-191 | `os.path.isdir(repo_path)` + `git -C <repo_path> rev-parse --show-toplevel` — repo must be a **local directory** on the bridge host. |
| `create()` worktrees.py:60-114 | `git worktree add -b <branch> <path> <base>` (line 96) runs **locally**; `path` is a local dir under `worktree_root`; `os.makedirs`/`os.path.exists` (lines 82, 95). |
| `_ensure_clean()` worktrees.py:193-203 | `git status --porcelain` on the **local** toplevel. |
| `_resolve_base()` worktrees.py:224-243 | `git rev-parse <base>^{commit}` **locally**; returns a local commit SHA. |
| `remove()` worktrees.py:118-155 | `git worktree remove`/`prune` + `os.path.isdir(info.path)` **locally**. |
| `_git()` worktrees.py:169-183 | `subprocess.run(["git", "-C", repo, ...])` — always the **local** git binary. |
| `_repo_dir()` worktrees.py:205-214 | Computes a local filesystem path; refuses a root inside the repo (local check). |

**Consequence:** a remote worker on thor128-2 cannot call any of these against a
thor128 path. Worktree provisioning must move to the machine that owns the
filesystem.

### 2.2 `OpenCodeAdapter.submit()` — passes a local path to the server (`src/agent_bridge/adapters/opencode.py`)

| Location | Assumption |
| --- | --- |
| `submit()` opencode.py:151-159 | `directory = job.repo_path`; if worktrees configured, `self._worktrees.create(job.repo_path, job.job_id)` and `directory = info.path`. The **worktree is created on the bridge host**. |
| `_create_session()` opencode.py:316-341 | `POST /session?directory=<path>` — the OpenCode server must be able to `chdir` into that path **on its own host**. This only works because server and worktree share a filesystem. |
| `reconcile()` opencode.py:221-279 | Talks to the server's `/api/session`; fine remotely, but assumes the adapter can reach the server URL directly. |
| `_request()`/`_auth()` opencode.py:291-314 | Direct HTTP to `self._url` with Basic auth from env. Assumes the bridge process can reach the server (true for 127.0.0.1, needs a transport decision for remote). |

**Consequence:** the adapter conflates *session driving* (transportable) with
*workspace provisioning* (must be local to the execution host). This is the seam
to split.

### 2.3 `BridgeService` wiring — local paths, local lease (`src/agent_bridge/service.py`)

| Location | Assumption |
| --- | --- |
| `_build_worktree_manager()` service.py:305-324 | Builds a `WorktreeManager` with a **local** `root` path. |
| `_build_opencode_adapter()` service.py:274-303 | Reads `metadata.opencode.url` (a localhost URL today) and a local worktree root. |
| lease `_read_lease/_write_lease/_pid_alive` service.py:79-115 | Lease is a **local file** `<db>.lease` keyed by **local pid** (`os.kill`, line 90). A hung (not dead) owner keeps it forever — no TTL/heartbeat (also noted in architecture.md §8.10). |

### 2.4 Registry & config — localhost URLs and local roots (`config/workers.yaml`, `src/agent_bridge/config.py`)

| Location | Assumption |
| --- | --- |
| workers.yaml:60 | `url: http://127.0.0.1:4098` — loopback. |
| workers.yaml:64 | `root: /home/nmc220/.local/share/agent-bridge/worktrees` — local path. |
| `SUPPORTED_ADAPTERS` config.py:31 | `("mock", "opencode")` — no remote transport exists yet. |
| `WorkerConfig` models.py:104-117 | Has `machine`, `inference_endpoint`, `adapter`, `metadata` — but **no execution endpoint, no concurrency cap, no capabilities, no health/lease fields**. |

### 2.5 Scheduler — first-fit, no concurrency budget (`src/agent_bridge/scheduler.py`)

| Location | Assumption |
| --- | --- |
| `_pick_worker()` scheduler.py:130-135 | Returns the **first** available worker in registry order; ignores load, concurrency caps, and repository availability. |
| `dispatch_job()` scheduler.py:80-114 | `await adapter.submit(job)` synchronously in the request path; fine for local, needs idempotency/timeouts for remote. |

### 2.6 Storage & models — local paths in records (`src/agent_bridge/storage.py`, `src/agent_bridge/models.py`)

| Location | Assumption |
| --- | --- |
| `worktrees` table storage.py:51-59 | Columns `repo_path`, `path` are **local filesystem paths**; no field records *which machine* owns them. |
| `WorktreeInfo.path` models.py:198 | Local path surfaced to the orchestrator for review (`git -C <path> ...`). |
| `Job.repo_path` models.py:70 | Local path. |

### 2.7 Server / entrypoint — stdio transport (`src/agent_bridge/server.py`, `src/agent_bridge/__main__.py`)

MCP **stdio** is a local-process transport; that is correct and stays (the
orchestrator talks to the bridge locally). It is *not* a blocker — the remote
boundary is bridge↔worker, not orchestrator↔bridge.

### 2.8 What is already machine-agnostic (do NOT redesign)

- `models.py` job state machine + transitions (models.py:21-61).
- `jobs.py` `JobManager` — the only state mutator; crash recovery semantics
  (jobs.py:176-212).
- `storage.py` `JobStore` — SQLite is local to the bridge by design; the bridge
  stays on thor128, so this is correct.
- `server.py` MCP tool surface (5 tools) — unchanged.
- `adapters/base.py` `WorkerAdapter` contract — already the extension seam
  (base.py:25-71), including `reconcile()`.
- `config.py` YAML loading — hostnames already enter only here.

**Audit conclusion:** the limitation is narrow and real. Remote execution is
blocked by (a) local worktree provisioning, (b) the local-path handed to the
OpenCode server, (c) no remote transport/adapter, (d) no concurrency/health
metadata, and (e) a pid-only recovery lease. Everything else is reusable.

---

## 3. Proposed distributed architecture diagram

```
┌──────────────────────────── thor128 (coordination host) ─────────────────────────────────────┐
│  Primary OpenCode agent ──MCP stdio──► agent_bridge process                                   │
│                                          │  (unchanged core: JobManager, JobStore,            │
│                                          │   Scheduler, MCP tools, recovery)                  │
│            ┌─────────────────────────────┼──────────────────────────────┐                    │
│            ▼                             ▼                              ▼                     │
│     MockWorker (local)        OpenCodeAdapter (local)         RemoteWorkerAdapter (NEW)       │
│     in-process asyncio        drives 127.0.0.1:4098           HTTP client → worker service    │
│                              + LOCAL WorktreeManager          (no local worktrees)            │
│            │                             │                              │  bearer token       │
│            │                             ▼                              │  over LAN/VPN       │
│            │                  ┌──────────────────────┐                 │                      │
│            │                  │ local worker server  │                 │                      │
│            │                  │ opencode serve :4098 │                 │                      │
│            │                  └──────────┬───────────┘                 │                      │
│            │                             │ inference                   │                      │
│  ┌─────────┴─────────────────────────────┼───────────────────────────┐ │                      │
│  │ git EXCHANGE remotes (NEW, bare)      ▼                           │ │                      │
│  │ ~/.local/share/agent-bridge/exchange/<repo-slug>.git  ◄───────────┼─┼──────────┐           │
│  │   - seeded/fetched from the primary checkout           clone/fetch│ │          │           │
│  │   - receives pushed agent-bridge/<job_id> branches     push ◄─────┼─┼──────────┼───┐       │
│  │   - bridge fetches branch back for review/merge        fetch ────►│ │          │   │       │
│  └───────────────────────────────────────────────────────────────────┘ │          │   │       │
└────────────────────────────────────────────────────────────────────────┼──────────┼───┼───────┘
                                                                          │          │   │
                     private LAN / VPN (never public internet)            │          │   │
                                                                          ▼          ▼   ▼
┌────────────────────────── thor128-2 (remote execution host) ────────────────────────────────┐
│  ┌──────────────────────── REMOTE WORKER SERVICE (NEW) ────────────────────────────────┐     │
│  │  protocol server (HTTP, bearer auth)  ◄── bridge calls this (pull-based)            │     │
│  │  job runner: accept → verify base → worktree → run → commit → push → report         │     │
│  │  OpenCode session driver (REUSED, refactored from OpenCodeAdapter)                  │     │
│  │  local WorktreeManager (reused class, runs HERE)                                    │     │
│  │  local repo cache + worktrees under ~/.local/share/agent-bridge-worker/worktrees    │     │
│  └───────┬──────────────────────────────────────────────────────────────────────────────┘     │
│          │ drives local OpenCode server                                                       │
│          ▼                                                                                    │
│  ┌───────────────────────┐        model inference (OpenAI-compatible)                        │
│  │ dedicated opencode    │──────────────►  llama-swap on thor128-2  (OR a configurable       │
│  │ serve (own XDG dirs,  │                 (default; may instead point at another host —      │
│  │  own credentials)     │                  inference location is NOT fixed to this machine)  │
│  └───────────────────────┘                                                                   │
│                                                                                             │
│  orin-1 / orin-2: future members, same pattern (NOT touched in this phase).                  │
└─────────────────────────────────────────────────────────────────────────────────────────────┘
```

Role split (the boundary):

**Central bridge (thor128) continues to own:**
- Job records + lifecycle (`JobManager`, state machine).
- Worker registry + scheduling (`Scheduler`, `WorkerConfig`).
- Persistence + recovery (`JobStore`, lease — extended with heartbeat, §9).
- MCP interface (5 tools, unchanged signatures).
- Result tracking + integration metadata (`worktrees`/result records).
- The Git **exchange remotes** (the integration point) and fetch-for-review.

**Remote worker service (thor128-2) owns:**
- Its local OpenCode server / OpenCode process.
- Local repository checkout + isolated workspaces (worktrees).
- Job execution, session monitoring, cancellation.
- Local workspace cleanup.
- Committing work and **pushing the branch back** to the exchange remote.
- Reporting completion + Git result metadata (branch, head SHA, base SHA).

---

## 4. Adapter reuse vs. separate service — recommendation

**Question:** can `OpenCodeAdapter` be reused behind a transport abstraction, or
is a separate remote-worker service necessary?

**Answer: both, split at the right seam.** `OpenCodeAdapter` currently bundles
three responsibilities:

1. **Session driving** — create session, `prompt_async`, poll message log,
   detect settle/stall, collect result, abort, reconcile. *(transportable)*
2. **Workspace provisioning** — `WorktreeManager.create()` against a local
   repo. *(must be local to the execution host)*
3. **Local HTTP + Basic auth** to a same-host server. *(transport-specific)*

A pure "transport abstraction" over the whole adapter does **not** work, because
(2) cannot run on thor128 for a thor128-2 workspace. The clean split is:

- **Extract (1) into a reusable `OpenCodeSessionDriver`** (new module, e.g.
  `src/agent_bridge/adapters/session_driver.py`). It takes a base URL, auth,
  and a *directory string*, and owns session/prompt/watch/collect/abort/
  reconcile. This preserves the empirically-verified completion logic
  (opencode-adapter.md §1) without duplication.
- **Local `OpenCodeAdapter`** becomes a thin wrapper: provision local worktree
  → delegate to `OpenCodeSessionDriver`. Behavior unchanged for
  `thor128-opencode-qwen4`.
- **Remote worker service (thor128-2)** runs its own copy of the same package
  (or a small service that imports it): protocol server + local
  `WorktreeManager` + `OpenCodeSessionDriver` + Git sync. It is a **separate
  process/service**, not just a transport swap, because it must own the local
  filesystem and the OpenCode server lifecycle.
- **Bridge side** gets a new **`RemoteWorkerAdapter`** implementing
  `WorkerAdapter`. It does **no** worktree provisioning; it dispatches over
  HTTP, polls for status/result, forwards cancellation, and records the
  returned Git metadata.

This is the smallest architecture that cleanly separates coordination from
execution and reuses the hard-won OpenCode logic. It introduces **no distributed
database and no consensus** — SQLite stays local to the bridge; the worker
service keeps only a small local job ledger for its own reconciliation.

**Files affected by this recommendation:**
- New `src/agent_bridge/adapters/session_driver.py` (extracted from
  `adapters/opencode.py:316-587`).
- `src/agent_bridge/adapters/opencode.py` — slimmed to provision + delegate.
- New `src/agent_bridge/adapters/remote.py` — `RemoteWorkerAdapter`.
- New `src/agent_bridge/worker_service/` (or `src/agent_bridge_remote/`) — the
  thor128-2 service: protocol server, job runner, Git sync.
- `src/agent_bridge/config.py:31` — add `"remote"` to `SUPPORTED_ADAPTERS`.
- `src/agent_bridge/service.py:260-303` — `_build_adapter` branch for
  `remote`; new `_build_remote_adapter`.
- `src/agent_bridge/models.py:104-117` — extend `WorkerConfig` (§8).

---

## 5. Remote communication protocol

**Shape:** HTTP/1.1 + JSON, **pull-based** (the bridge initiates every call to
the worker; the worker never needs to reach back to the bridge). This matches
the existing OpenCode adapter's poll model and minimizes firewall surface.

**Transport & auth:**
- Bind the worker service to a **private** interface (LAN IP or localhost behind
  an SSH tunnel). Never bind `0.0.0.0` on a public interface; never expose to
  the internet.
- Auth: **shared bearer token** (`Authorization: Bearer <token>`), read from an
  env file on both sides (mirroring the existing `bridge.env` pattern,
  run-bridge.sh:13-19). Token is long-random, chmod 600, rotatable (§10).
- TLS: optional. On a trusted LAN/VPN, plain HTTP + bearer is acceptable for
  this fleet; if traffic crosses anything untrusted, terminate TLS (self-signed
  or internal CA) or force an SSH tunnel. **Decision required (§14).**
- **Inference is never proxied.** The worker protocol carries only job/task/
  Git metadata. llama-swap/model endpoints stay inside the worker's own
  `opencode.json` and are not part of this protocol (preserves the
  inference≠execution≠coordination separation, architecture.md §1).

**Endpoints (bridge → worker):**

| Method | Path | Purpose | Idempotency |
| --- | --- | --- | --- |
| `GET` | `/health` | liveness, `worker_id`, version, active/concurrent jobs, repo availability | n/a |
| `POST` | `/jobs` | submit `{job_id, task, repo_slug, remote_url, base_sha, branch, metadata}` | **keyed by `job_id`**; resubmit returns the existing job, never duplicates work |
| `GET` | `/jobs/{job_id}` | compact status `{state, status_message, started_at}` | read-only |
| `GET` | `/jobs/{job_id}/result` | `{state, summary, files_changed, branch, head_sha, base_sha, error, duration_seconds}` | read-only; stable once terminal |
| `POST` | `/jobs/{job_id}/cancel` | request cooperative cancel | idempotent; repeated cancels are no-ops |
| `POST` | `/jobs/{job_id}/ack` *(optional)* | worker-side "I own this job" lease renewal | idempotent |

**Worker-side job states** (mirrored into the bridge state machine):
`ACCEPTED → PREPARING (clone/verify/worktree) → RUNNING (session) → {COMPLETED |
FAILED | CANCEL_REQUESTED → CANCELLED}`. The bridge maps these onto the existing
`JobState` transitions (models.py:38-56); `JobManager` remains the only bridge
side mutator.

**Timeouts & retries:**
- Every bridge→worker call has a bounded timeout (reuse `_DEFAULT_TIMEOUT_SECONDS`
  pattern, opencode.py:65).
- `POST /jobs` is idempotent, so the bridge can retry on transient network
  errors without double-dispatch.
- Status/result polling is read-only and safe to retry.
- Cancellation while disconnected: the bridge persists `CANCEL_REQUESTED` and
  re-sends the cancel on reconnect (the worker applies it when reachable); if
  the worker is gone, the job is failed explicitly on reconciliation (§9).

**Reconnection:** the bridge's `RemoteWorkerAdapter` keeps a cached
availability flag (like `OpenCodeAdapter._available`, opencode.py:120-126)
updated by `/health` probes and request failures. On worker restart, the bridge
re-probes and resumes polling; the worker reconciles its own ledger (§9).

---

## 6. Git synchronization design (the critical problem)

The current flow creates worktrees **locally** from `repo_path` and reviews them
in place. A remote worker cannot see a thor128 path, so we introduce a Git
**exchange** as the integration point.

### 6.1 Recommended model: per-repo bare exchange remote on thor128

- The bridge maintains one **bare** repository per target repo:
  `~/.local/share/agent-bridge/exchange/<repo-slug>.git`.
- It is the **single integration point**: the remote worker pushes branches
  here; the bridge fetches them back for review. The primary checkout is never
  pushed to directly by a worker.
- The exchange is seeded/kept fresh from the primary checkout by the bridge
  (`git fetch <primary> '+refs/heads/*:refs/heads/*'` into the bare repo) so the
  base commit is always present.

**Why a bare exchange rather than pushing straight into the working checkout:**
- Workers never write refs into a repo the user is actively editing (safer; no
  `denyCurrentBranch`/hook surprises).
- The bridge owns one place to list, prune, and GC worker branches.
- It keeps "central coordination owns integration metadata" clean.

**Alternative considered (rejected as primary):** SSH push directly into the
working checkout. Simpler (no exchange), but couples worker writes to the user's
live repo and complicates pruning. Documented as a fallback; **decision
required (§14).**

### 6.2 End-to-end Git workflow

```
(1) BRIDGE   resolve repo → repo_slug; ensure exchange/<slug>.git exists;
             fetch latest refs from the primary checkout into the exchange;
             resolve base_sha = configured base or primary HEAD (immutable SHA).
(2) BRIDGE   dispatch job with {repo_slug, remote_url=exchange/<slug>.git,
             base_sha, branch=agent-bridge/<job_id>}.
(3) WORKER   obtain repo: first time `git clone <remote_url> <cache>`;
             afterwards `git -C <cache> fetch <remote_url>` (cache reuse).
(4) WORKER   VERIFY base: `git cat-file -e <base_sha>^{commit}`.
             If missing/moved → FAIL explicitly ("stale base commit"); never
             silently rebase onto a different base.
(5) WORKER   create isolated worktree + branch:
             `git -C <cache> worktree add -b agent-bridge/<job_id> <ws> <base_sha>`
             (reuses WorktreeManager semantics: clean, never overwrite branch).
(6) WORKER   run OpenCode session in <ws> (session driver, §4).
(7) WORKER   commit the work on the branch (`git add -A && git commit`).
(8) WORKER   push branch back: `git -C <cache> push <remote_url>
             agent-bridge/<job_id>` (atomic per ref; retry on transient loss).
(9) WORKER   report {branch, head_sha, base_sha, files_changed, summary} to the
             bridge; keep <ws> for inspection until explicitly cleaned.
(10) BRIDGE  fetch the branch into the primary checkout:
             `git -C <primary> fetch <remote_url>
              'refs/heads/agent-bridge/<job_id>:refs/heads/agent-bridge/<job_id>'`
             and record branch + head_sha + base_sha (worktrees/result metadata).
(11) PRIMARY review: `git -C <primary> diff <base_sha>..<branch>`, run tests.
(12) PRIMARY explicitly merge/cherry-pick approved work.  ← NEVER automatic.
```

Steps (11)-(12) are unchanged from today's orchestration contract
(orchestration.md §5-6): **the bridge never merges, pushes user branches, or
deletes branches; integration is explicit primary-agent control.**

### 6.3 Failure modes addressed

| Failure | Handling |
| --- | --- |
| **Interrupted transfer** (push/fetch drops) | Git push is atomic per ref; retry with backoff. A half-pushed ref never exists. If the worker committed but died before push, the commit lives only in the worker's cache → job is marked FAILED with the local SHA recorded; operator/bridge can re-push or re-dispatch (§9). |
| **Stale base commit** | Step (4) verifies `base_sha` exists and is the intended base. Mismatch → explicit FAILED, no silent rebase. The bridge also re-checks the base is still reachable before dispatch. |
| **Conflicting changes** | Out of scope for the worker (it works on its own branch from `base_sha`). Conflicts surface only at the primary's explicit merge (orchestration.md §8) — resolved by the primary, never by the bridge. |
| **Failed job** | Branch/worktree preserved on the worker; explicit `error` on the job; nothing silently discarded (matches architecture.md §8 posture). |
| **Cleanup** | Worker removes its local worktree only after a successful push (or on explicit request); branches are **never** deleted by the worker or bridge. Exchange-side branch pruning is an explicit operator/primary action. |
| **Repo not present on worker** | Worker reports repo-unavailable in `/health`; scheduler skips it (§8) rather than failing the job. |

### 6.4 Repository synchronization & caching

- The worker keeps a **per-repo bare cache** (`<cache>/<repo-slug>.git`) and
  creates worktrees from it, so repeated jobs `fetch` instead of re-`clone`.
- The bridge keeps the exchange fresh from the primary checkout at dispatch time
  (step 1), guaranteeing the base SHA is available to the worker.
- No distributed cache invalidation: the exchange is the source of truth for
  worker branches; the primary checkout is the source of truth for mainline
  history; the bridge reconciles the two with ordinary `git fetch`.

**Files affected:** new Git-sync module in the worker service;
`worktrees.py` reused on the worker side; `service.py`/`scheduler.py` to resolve
`repo_slug`/`remote_url`/`base_sha` at dispatch; `storage.py` worktree rows to
record remote branch metadata (§11).

---

## 7. Security design

- **Network:** private LAN or VPN only. The worker service binds a private
  interface; no public listeners; no port forwarding to the internet. SSH tunnel
  is an acceptable transport if LAN/VPN is unavailable (§14 decision).
- **Service authentication:** shared bearer token over the wire; validated on
  every worker endpoint. Tokens live in chmod-600 env files
  (`~/.config/agent-bridge/...`), never in `workers.yaml`, never logged.
- **Worker identity:** each worker has a stable `worker_id`; the worker service
  is configured to accept exactly its own `worker_id` and rejects requests
  claiming another identity. The bridge validates `worker_id` against the
  registry before dispatch (already done in `start_job`, service.py:195-199).
- **Git transport auth:** the worker reaches the exchange over SSH (deploy key)
  or LAN git; credentials are the worker host's, scoped to the exchange repo.
- **Credential storage & rotation:** tokens in env files; rotation = replace the
  file + restart both sides. No secrets in the DB, YAML, or logs (matches the
  existing `OPENCODE_BRIDGE_WORKER_*` pattern, workers.yaml:44-48).
- **Inference isolation:** llama-swap/model endpoints are never referenced by the
  worker protocol or the bridge; they remain configured inside the worker's own
  `opencode.json`. The bridge has no route to inference.
- **Network interruption:** bounded timeouts + idempotent dispatch (§5); no
  credential is transmitted except the bearer token per request.

---

## 8. Worker registration & scheduling

Extend `WorkerConfig` (models.py:104-117) **additively** — existing mock and
local-opencode entries keep working unchanged (all new fields optional with
defaults):

| New field | Purpose |
| --- | --- |
| `endpoint` | Execution endpoint URL of the remote worker service (e.g. `http://10.0.0.5:4100`). `None` for mock/local. |
| `max_concurrent_jobs` | Concurrency cap; default e.g. 1-2. |
| `capabilities` | e.g. `["opencode", "git", "worktree"]`; used for filtering. |
| `repo_slugs` / `repos` | Repositories available on this worker (optional; for repo-affinity scheduling). |
| `health` / `lease` fields | Last-seen health, registration lease (runtime, §9). |

**Registry extension without breaking existing workers:**
- `SUPPORTED_ADAPTERS` (config.py:31) gains `"remote"`.
- `_build_adapter` (service.py:260-272) gains a `remote` branch reading
  `metadata.remote` (endpoint, token_env, concurrency).
- Existing `mock`/`opencode` entries are untouched; new fields default safely.
- **Existing worker IDs are preserved.** The future thor128-2 remote worker is a
  **new** entry (proposed id `thor128-2-opencode-qwen4`); the existing mock
  `thor128-2-qwen4` (workers.yaml:17-22) is left as-is (or repurposed later —
  **decision required, §14**). No compatibility issue forces a rename.

**Scheduling changes** (`scheduler.py`):
- `_pick_worker()` (scheduler.py:130-135) becomes **budget-aware**: skip workers
  at `max_concurrent_jobs`, skip workers whose `/health` says a needed repo is
  unavailable, and prefer capable workers. Still first-fit among eligible
  workers (no complex scoring needed for a small fleet).
- `_active_job_counts()` (scheduler.py:71-76) already tracks active jobs per
  worker — reused as the concurrency budget input.
- Dispatch remains async and idempotent (§5); `dispatch_job` (scheduler.py:80-114)
  gains retry-on-transient-failure for remote adapters.

**Health:** `RemoteWorkerAdapter.is_available()` returns a cached flag updated by
a background `/health` probe (mirrors `OpenCodeAdapter._health_loop`,
opencode.py:355-367). `/health` reports `active_jobs`, `max_concurrent_jobs`,
`opencode_version`, and repo availability.

---

## 9. Job lifecycle & recovery design

Current gaps (confirmed in code): the recovery lease is **pid-only with no TTL
or heartbeat** (service.py:79-115; architecture.md §8.10) — a hung bridge keeps
ownership forever. Session reconciliation is best-effort (opencode.py:221-279).
Remote networks add new failure modes. Design:

### 9.1 Bridge lease heartbeat & expiration
- Extend the lease file payload (service.py:99-107) from `{pid, started_at}` to
  `{pid, started_at, lease_id, heartbeat}`. The owner rewrites `heartbeat`
  periodically (a background task). A new bridge takes over if the lease pid is
  dead **or** `heartbeat` is older than a TTL (e.g. 3× the heartbeat interval).
  This is a **file** change, not a DB schema change.
- On takeover, the new owner runs the existing reconcile→recover→dispatch
  (service.py:150-170) and additionally reconciles remote workers (§9.4).

### 9.2 Worker registration lease
- Each remote worker holds a lightweight registration lease the bridge renews by
  probing `/health`. If a worker misses N consecutive probes, the bridge marks it
  **stale/unavailable** (via `is_available()`) and stops dispatching to it —
  without failing in-flight jobs immediately.

### 9.3 Job execution lease
- The bridge records which worker owns a RUNNING job (already in `jobs.worker_id`,
  models.py:71). For remote jobs, the worker also renews an execution lease via
  `/jobs/{id}/ack` so a worker that dies mid-job is detectable.
- **Idempotent dispatch:** `POST /jobs` keyed by `job_id`; re-dispatch after a
  bridge restart reuses the same `job_id` and the worker dedupes (§5).

### 9.4 Stale worker detection & reconnection/reconciliation
- Bridge restart: for each remote worker, query `/jobs` for jobs the bridge
  believes are non-terminal; sync states. Jobs the worker completed are pulled
  (result + branch metadata); jobs the worker lost are failed explicitly.
- Worker restart: the worker keeps a **small local ledger** (its own SQLite/JSON)
  of jobs it accepted. On restart it reconciles: resume if the session is
  recoverable, else fail explicitly and report. It never silently drops work.

### 9.5 Cancellation while disconnected
- `CANCEL_REQUESTED` is persisted (jobs.py:131-163). The bridge re-sends the
  cancel when the worker is reachable again. If the worker is permanently gone,
  reconciliation fails the job explicitly (no silent cancellation).

### 9.6 Orphaned OpenCode session cleanup
- The worker service, on startup and periodically, aborts OpenCode sessions
  whose jobs are no longer active in its ledger (reuses the reconcile logic
  extracted into the session driver, opencode.py:221-279). This bounds orphaned
  loops on the worker host even if the bridge is down.

### 9.7 Worker restart recovery
- Because dispatch is idempotent and the worker keeps a ledger, a worker restart
  does not lose committed work: pushed branches persist in the exchange; the
  worker re-reports or the bridge re-fetches on reconciliation.

**No unnecessary infrastructure:** this is a small self-hosted fleet — leases are
files/simple probes, not a consensus protocol. SQLite stays local to each side.

**Files affected:** `service.py` (lease heartbeat, remote reconciliation in
`startup`), `scheduler.py` (stale worker handling), new worker-service ledger +
reconcile, `adapters/remote.py` (health/ack polling).

---

## 10. Required database changes (if any)

**Recommendation: no schema migration is required for Phase 3B.** Reuse existing
structures additively:

- Remote Git metadata (branch, head_sha, base_sha, remote_url, repo_slug) fits in
  the existing `jobs.metadata` JSON (models.py:72) and the job `result` JSON
  (models.py:76). The `worktrees` table (storage.py:51-59) can carry the remote
  branch/base without new columns (`branch`, `base` already exist; `path` can
  hold the worker-side path or be left null for remote jobs).
- Worker concurrency/health/capabilities are **runtime** state held in memory +
  the YAML registry, not the DB.

**Optional (only if a migration is ever approved — NOT in this phase):**
- Add nullable columns to `worktrees` (`worker_id`, `remote_url`, `head_sha`) to
  make remote ownership first-class instead of metadata-encoded. Flagged as a
  future, user-approved change; out of scope now (constraint: no schema changes /
  no migrations).

The bridge lease change (§9.1) is a **file** format change, not a DB change.

---

## 11. Required MCP changes (if any)

**None required.** The five tool signatures (server.py:59-110) are unchanged:

- `worker_start(task, repo_path, worker_id?, metadata?)` already accepts a
  `worker_id` — a remote worker is just another id in the registry.
- `worker_status`/`worker_result` already return a structured `worktree` block
  (models.py:154-167). For remote jobs this block carries the **branch/base**
  (and can carry head_sha additively) so the primary reviews with
  `git diff <base>..<branch>` exactly as today.
- `worker_cancel` already routes to the adapter, which forwards to the worker.

**Optional additive (backward-compatible, no signature change):** extend
`WorktreeInfo`/responses with an optional `remote` sub-block (head_sha,
remote_url) — purely additive fields, existing clients unaffected. Flagged as
optional; not required to implement a remote worker.

---

## 12. Test plan (runs entirely on thor128; no orin-1/orin-2)

Reuse the existing hermetic harness patterns (`tests/fake_opencode.py`,
`tests/test_opencode_adapter.py`) and add:

1. **Simulated remote worker service** — a scriptable stdlib fake HTTP server
   (like `fake_opencode.py`) implementing the §5 protocol with switches for
   completion, error, cancel, connection drop, health flip, and restart. This
   lets `RemoteWorkerAdapter` be tested without a real second machine.
2. **Registration & discovery** — `RemoteWorkerAdapter` health probe, availability
   caching, `/health` reporting; scheduler skips stale/full workers.
3. **Remote job dispatch** — idempotent `POST /jobs` (duplicate `job_id` → no
   double work), retry on transient failure.
4. **Git synchronization** — use **local temp git repos as the remote** (git
   supports local-path remotes; no SSH needed in tests): clone/fetch cache, base
   verification, worktree+branch creation, commit, push-back, bridge
   fetch-for-review. Mirrors `tests/test_worktrees.py` style.
5. **Concurrent jobs** — two jobs on the simulated worker respecting
   `max_concurrent_jobs`.
6. **Network loss** — fake drops connections mid-job → explicit FAILED, no silent
   completion; reconnect resumes polling.
7. **Worker restart** — fake restarts; worker ledger reconciliation; committed
   work recoverable.
8. **Cancellation** — cancel while running → worker confirms → CANCELLED; cancel
   while "disconnected" → persisted and applied on reconnect.
9. **Duplicate requests** — repeated `POST /jobs` and repeated cancel are no-ops.
10. **Failed Git transfer** — push fails → explicit error, branch/cache preserved.
11. **Stale base commit** — base_sha missing/moved → explicit FAILED, no rebase.
12. **Bridge restart** — lease takeover (heartbeat expiry), remote reconciliation,
    orphan session cleanup.
13. **Remote workspace cleanup** — worker removes worktree after push; branches
    never deleted.

**Real remote E2E (Phase 3B only, on thor128-2):** a `scripts/e2e_remote_real.py`
analogous to `e2e_opencode_real.py`/`e2e_concurrent_real.py`, run in disposable
`/tmp` repos against the live thor128-2 worker service. Never touches the primary
OpenCode session or important repos.

Existing suites (`.venv/bin/pytest`, 119 tests) must keep passing unchanged —
the refactor of `OpenCodeAdapter` (§4) is behavior-preserving for the local
worker.

---

## 13. Ordered implementation milestones (Phase 3B)

1. **M1 — Extract `OpenCodeSessionDriver`** from `adapters/opencode.py`
   (session/prompt/watch/collect/abort/reconcile). Behavior-preserving; local
   `OpenCodeAdapter` delegates to it. All 119 tests still pass.
2. **M2 — Define the bridge↔worker protocol** (§5): request/response schemas,
   states, idempotency, auth. Add a protocol module shared by bridge and service.
3. **M3 — `RemoteWorkerAdapter`** (bridge side) + `WorkerConfig` extension (§8)
   + `SUPPORTED_ADAPTERS`/`_build_adapter` wiring. Test against the simulated
   worker fake.
4. **M4 — Remote worker service skeleton** on thor128-2: protocol server +
   local job ledger + health. No OpenCode yet.
5. **M5 — Git sync** (§6): exchange remote management on the bridge, clone/
   verify/worktree/commit/push on the worker, fetch-for-review. Test with local
   repos.
6. **M6 — Wire the worker service to `OpenCodeSessionDriver`** + local
   `WorktreeManager` (real execution on thor128-2).
7. **M7 — Reliability** (§9): lease heartbeat/TTL, worker registration/execution
   leases, idempotent dispatch, stale detection, reconnection/reconciliation,
   cancel-while-disconnected, orphan cleanup, worker restart recovery.
8. **M8 — Tests** (§12) hermetic on thor128.
9. **M9 — Real deployment + E2E** on thor128-2 (only after M1-M8 pass), using
   `scripts/e2e_remote_real.py`.

Each milestone is independently reviewable and does not disrupt the existing
working worker service or the primary OpenCode session.

---

## 14. Risks & unresolved decisions

**Risks:**
- **OpenCode API drift** — the completion logic depends on empirically-verified
  1.18.27 behavior (opencode-adapter.md §1); extracting it must not regress.
  Mitigation: M1 is behavior-preserving with the full existing test suite as the
  gate.
- **Git exchange lifecycle** — seeding/keeping the exchange fresh and pruning
  stale branches needs care to avoid stale-base failures. Mitigated by §6.3.
- **Network flakiness** — remote dispatch/push introduces transient failures the
  local path never sees. Mitigated by idempotency + retries + explicit failure
  semantics (§5, §9).
- **Worker host resource limits** — concurrent jobs on thor128-2 share CPU/inference;
  `max_concurrent_jobs` bounds this (§8).
- **Credential sprawl** — more secrets (worker token, git deploy key). Mitigated
  by env-file pattern + rotation (§7).

**Decisions requiring user approval:**
1. **Git transport:** bare exchange remote (recommended, §6.1) vs. direct SSH
   push into the working checkout.
2. **Wire security:** plain HTTP + bearer on trusted LAN/VPN (recommended for a
   private fleet) vs. enforced TLS vs. SSH tunnel.
3. **Network path:** LAN vs. VPN vs. SSH tunnel for bridge↔worker.
4. **New worker id** for the thor128-2 remote worker (proposed
   `thor128-2-opencode-qwen4`) and whether the existing mock `thor128-2-qwen4`
   stays, is repurposed, or is removed.
5. **Inference location** for the thor128-2 worker: local llama-swap (default) vs.
   a different configurable host (must NOT require moving the existing service).
6. **Repo URL derivation:** how the bridge maps `repo_path` → the exchange/remote
   URL the worker uses (config mapping vs. convention).
7. **Worker service packaging:** systemd user unit on thor128-2 (mirroring the
   existing worker server unit, opencode-adapter.md §4) — confirm.
8. **Lease TTL/heartbeat values** (§9.1) — propose heartbeat 15s, TTL 45s.
9. **DB metadata encoding:** keep remote Git fields in `metadata`/`result` JSON
   (recommended, no migration) vs. approve future nullable `worktrees` columns.
10. **Optional MCP additive fields** (§11) — include the `remote` sub-block now
    or defer.

---

## 15. Completion criteria answers

### 15.1 Recommended architecture
Central Agent Bridge on thor128 (unchanged core: `JobManager`, `JobStore`,
`Scheduler`, MCP tools, recovery) + a new **`RemoteWorkerAdapter`** + a separate
**remote-worker service on thor128-2** that owns its local OpenCode server,
local repo checkout/worktrees, execution, monitoring, cancellation, cleanup, and
Git push-back. The OpenCode session-driving logic is **extracted into a reusable
`OpenCodeSessionDriver`** shared by the local adapter and the remote service. Git
synchronization uses a **per-repo bare exchange remote on thor128** as the single
integration point; the primary agent reviews and merges explicitly (never
automatic). Transport is private LAN/VPN with bearer-token auth, pull-based, and
never proxies inference.

### 15.2 Exact scope of Phase 3B
Milestones M1-M9 (§13): extract the session driver; define the protocol; add
`RemoteWorkerAdapter` + registry extension; build the worker service skeleton;
implement Git sync; wire real execution; add reliability/recovery; add hermetic
tests; deploy + real E2E on thor128-2. **No** distributed DB, **no** consensus,
**no** MCP signature changes, **no** schema migration, **no** dashboard, **no**
Codex integration, **no** orin-1/orin-2 work.

### 15.3 Exact changes required on thor128
- Code: extract `OpenCodeSessionDriver` (§4); add `RemoteWorkerAdapter`
  (`adapters/remote.py`); extend `WorkerConfig`/`SUPPORTED_ADAPTERS`/
  `_build_adapter` (§8); add exchange-remote management + fetch-for-review (§6);
  add lease heartbeat/TTL + remote reconciliation (§9).
- Config: new `remote` worker entry in `config/workers.yaml`; repo→exchange URL
  mapping; worker token in `~/.config/agent-bridge/`.
- No change to the existing local worker server (4098), the primary OpenCode
  session, or the existing mock/local workers' behavior.

### 15.4 Exact changes required on thor128-2
- Run the new **remote-worker service** (protocol server + job runner + local
  `WorktreeManager` + `OpenCodeSessionDriver`), managed as a systemd user unit.
- Run a **dedicated `opencode serve`** on thor128-2 (own XDG dirs, own
  credentials), configured with an inference endpoint (local llama-swap by
  default; may point elsewhere — existing inference service need not move).
- Local repo cache + worktree root under the worker's data dir.
- Git deploy key / credentials to reach the thor128 exchange remote.
- Worker token env file (chmod 600).
- **No** change to the existing inference service; **no** orin-1/orin-2 involvement.

### 15.5 Decisions still requiring user approval
The ten decisions listed in §14 (Git transport, wire security, network path,
worker id + mock reuse, inference location, repo URL derivation, service
packaging, lease TTL values, DB metadata encoding, optional MCP fields).