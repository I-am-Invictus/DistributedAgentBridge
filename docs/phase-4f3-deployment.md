# Phase 4F.3 — Controlled Production Deployment

**Status:** Checkpoint A complete — **awaiting operator approval**. No
production change has been made. This document is updated after each approved
checkpoint.

**Date started:** 2026-12-14.
**Scope:** operational deployment of the completed Phase 4A–4F.2 architecture
to the existing thor128/thor128-2 infrastructure. No architectural
development. Cost-first constraints apply throughout
(`docs/cost-first-orchestration.md`).

**Target topology (brief §2):**

| Component | Host | Port | Inference |
| --- | --- | --- | --- |
| Primary OpenCode session | thor128 | 4097 | `thor` → llama-swap :8080 (lazy) / `thor2` → :8082 |
| Persistent Agent Bridge runtime | thor128 | 4310 (loopback) | none (deterministic) |
| Engineering manager OpenCode | thor128 | 4100 (loopback) | llama-swap :8080 (lazy) |
| Worker A OpenCode | thor128 | 4098 | dedicated Qwen4 :8083 |
| Worker B OpenCode | thor128 | 4099 | thor128-2 via tunnel :8082→:8081 |
| thor128-2 | — | 8081 (llama-swap) | inference only; no daemon, no execution |

Orins: offline, out of scope. Port 5807: resolved in 4F.1 (dynamically
assigned llama-swap instance, TTL-evicted); no action required.

---

## Checkpoint A — Final preflight and deployment plan (2026-12-14)

All findings below were verified by read-only inspection today. No service,
unit, configuration, registration, tunnel, inference process, or database was
modified.

### A.1 Repository and Git state — Verified

- Repo root: `/home/nmc220/code/DistributedAgentBridge`, branch `main`,
  **4 commits ahead** of `origin/main` (last: `11876ce` primary agent
  orchestration, all 2026-12-12).
- **Staged:** none. **Unstaged:** 23 modified tracked files
  (+4,544/−718). **Untracked:** 61 paths (all Phase 3B/4A–4F.2 deliverables:
  runtime/, manager/, integration.py, tasks/taskstore, deploy templates,
  example env files, scripts, tests, phase docs). **Stash:** none.
- `data/` is gitignored (`.gitignore:20`), so the production DB and lease can
  never be committed accidentally.
- No merges, reverts, or accidental branch state.

### A.2 Regression suite — Verified

```
.venv/bin/pytest -v --tb=short  ->  606 passed in 103.51s   (exit 0)
```

Matches the expected 606-test baseline exactly (562 from 4F.1 + 44 from
4F.2). Tests use `tmp_path` databases only; the production DB was not touched.

### A.3 Service and process inventory (thor128) — Verified

| Service | Unit | State | Port | PID | Notes |
| --- | --- | --- | --- | --- | --- |
| Primary OpenCode server | `opencode-serve.service` | active | 4097 (0.0.0.0) | 33220 | Hosts the controlling session |
| Worker A OpenCode server | `agent-bridge-opencode-worker.service` | active | 4098 (loopback) | 2297 | XDG `agent-bridge-worker`; Restart=always |
| Worker B OpenCode server | `agent-bridge-opencode-worker2.service` | active | 4099 (loopback) | 2300 | XDG `agent-bridge-worker2`; Restart=always |
| Runtime daemon | — | **not installed** | 4310 free | — | Template only (`deploy/`) |
| Manager OpenCode server | — | **not installed** | 4100 free | — | Template only (`deploy/`) |
| llama-swap (thor128) | `llama.service` (system) | active | 8080 (all if) | 1991 | All models **unloaded** (lazy-load, TTL 3600 s) |
| Worker A dedicated inference | `qwen4-worker-a-inference.service` | active | 8083 (loopback) | 28506 | Qwen4-35B-A3B UD-Q4_K_M, `--parallel 2`, ctx 524288, draft-mtp; 11.9 GB RSS; `/health` ok; **zero prompt tokens** (idle) |
| SSH tunnel to thor128-2 | `qwen4-tunnel.service` | active | 8082 (loopback) | 24762 | `-L 127.0.0.1:8082:127.0.0.1:8081`; BatchMode, ExitOnForwardFailure, ServerAlive 30/3, `Restart=always` (supervised) |
| Legacy bridge (production) | — (MCP stdio child of 4097) | running | n/a | 33535 | Started 2026-12-13 13:04 → **pre-4B code**; holds the live lease |
| Dormant bridge peers | — | running | n/a | 67304, 67616 | Children of 4097; earlier MCP sessions; idle, no lease |

`systemctl --user is-active agent-bridge-runtime / agent-bridge-manager`
report inactive because **the unit files are not installed** (confirmed by
directory listing of `~/.config/systemd/user/`).

### A.4 Lease and job state — Verified

- Lease file `data/agent_bridge.db.lease`: **live**, pid 33535, heartbeat
  current, TTL 60 s. The lease JSON carries **no `role` field** — consistent
  with pre-4B/4C code (4F.1 §5.4).
- Production database `data/agent_bridge.db`: **schema v0**
  (`PRAGMA user_version = 0`), 4 tables (`jobs`, `job_logs`, `worktrees`,
  `sqlite_sequence`), **4 jobs — 2 COMPLETED, 2 FAILED — 0 non-terminal**,
  4 worktree rows, 20 job_logs. WAL sidecars present (main 32 KiB + WAL
  390 KiB + SHM 32 KiB).
- **No active engineering job would be interrupted** by any deployment step.
- Migration path v0→v4: additive and replay-safe; the v0→v3 leg was exercised
  on a disposable copy of the live DB in 4F.1 §10.2; the v3→v4 leg adds seven
  `integrations` columns + one index (4F.2 §2.3). Migration runs
  automatically on first daemon start.

### A.5 Worker registry and inference mappings — Verified

`config/workers.yaml` (production, unmodified since Phase 3B):

| Entry | Adapter | available | inference_endpoint | Group |
| --- | --- | --- | --- | --- |
| `thor128-2-qwen4` | mock | **true** | — | — |
| `orin-1-qwen4` / `orin-2-qwen4` | mock | false | — | — |
| `thor128-opencode-qwen4` (A) | opencode | true | `http://127.0.0.1:8082/v1` | `qwen4-thor128-2` (cap 2) |
| `thor128-opencode-qwen4-b` (B) | opencode | true (max 1) | `http://127.0.0.1:8082/v1` | `qwen4-thor128-2` |

- Both real workers' own `opencode.json` (XDG `agent-bridge-worker` /
  `agent-bridge-worker2`) declare provider `thor2` → baseURL
  `http://127.0.0.1:8082/v1`, model alias `qwen4-35b-a3b`, ctx 262144.
  **Worker A is therefore still serialized through the thor128-2 parallel-1
  backend**; the dedicated `:8083` instance is running but referenced by
  nothing (4F.1 R4). Checkpoint C corrects this.
- The dedicated :8083 llama-server runs `--alias qwen4-35b-a3b`, so the
  worker-A model alias needs **no change** — only the baseURL.
- Mock entry `thor128-2-qwen4` is `available: true` (4F.1 B7): Checkpoint C
  sets it `available: false` so no mock can be scheduled.
- Tunnel health (end-to-end, read-only): `GET :8082/health` → `OK`;
  `GET :8082/models` → `qwen4-35b-a3b loaded`. The supervised tunnel is
  healthy; **no tunnel replacement is proposed**.

### A.6 Primary session configuration — Verified

- `~/.config/opencode/opencode.jsonc` registers `agent-bridge` as
  `{"type": "local", "command": [".../scripts/run-bridge.sh"], "enabled":
  true, "timeout": 30000}` — **legacy mode** (4F.1 §11.2 item 5).
- Default model `thor/qwen4-35b-a3b`; provider `thor` →
  `http://thor128.local:8080/v1` (llama-swap), provider `thor2` →
  `http://127.0.0.1:8082/v1`. These are preserved unchanged.
- `~/.config/agent-bridge/` contains only `bridge.env`, `worker-serve.env`,
  `worker2-serve.env` (all 600). **No `runtime.env`, no manager env files**
  (4F.1 §11.2 items 1–2).

### A.7 Resources and ports — Verified

- RAM: 122 GiB total, **66 GiB available**; swap 2 GiB (1.9 GiB free).
- Disk (/): 936 GiB, **453 GiB available** (50%).
- Ports 4100 and 4310: **free** (no listener, connection refused).
- GPU: NVIDIA Thor integrated (unified memory); co-located inference
  processes share compute — capacity fact from 4F.1 §8.1, unchanged.

### A.8 ForgeCAD repository — Verified (read-only)

`/home/nmc220/code/solidcraft` remains the ForgeCAD-lineage working
repository: `origin` = `git@github.com:I-am-Invictus/ForgeCAD.git`,
`upstream` = `git@github.com:tangency-labs/solidcraft.git`, working tree
clean, `docs/DESIGN.md` and project `AGENTS.md` present, HEAD `3dfb1bded6`.
Not modified by this preflight. The pilot is **not** part of this deployment.

### A.9 Integration executor verification policy — reviewed (required item)

Finding (code-verified):

- Autonomous integration is **opt-in per project** via the
  `autonomous_integration` metadata flag (`service.py:106-112`, closed
  allow-list; default **off**). Without it, every `merged` directive keeps
  record-only semantics (manual integration).
- **Gap:** `IntegrationExecutor._run_verification`
  (`integration.py:539-547`) returns `{"status": "not_configured"}` when the
  project has no `verification_command`, and the executor **proceeds to land
  the merge anyway** (4F.2 §2.1 step 3: "allowed"). Nothing prevents an
  operator from setting `autonomous_integration: true` without a
  `verification_command`, which would integrate unverified code.

Disposition for this deployment (per brief §3: "fail closed for autonomous
integration **or** retain manual integration mode"):

- **The initial deployment retains manual integration mode.** No project will
  be created with `autonomous_integration` enabled; the production DB has no
  task layer at all yet (v0). All integrations remain operator-executed and
  recorded (`task_integrate` / principal directive). This satisfies the
  fail-closed requirement without code changes.
- **Binding operational rule for 4F.3 and onward:** never set
  `autonomous_integration` on a project without first setting a
  `verification_command`; treat any autonomous project lacking verification as
  misconfigured and revert the flag.
- Recommended (deferred to 4F.4, not implemented here): enforce the pairing in
  `project_update_metadata` / executor precheck so an autonomous project
  without verification fails closed at the boundary.

### A.10 Proposed Git checkpoint strategy (NOT executed — operator decision)

The working tree interleaves Phases 3B and 4B–4F.2 inside the same core
files; a per-phase split would require `git add -p` surgery with no functional
benefit (4F.1 §3.4). Recommended organization (6 commits, no push):

1. `docs: phase records (3A–4F.2), ADR-0001, 4A design, cost-first, runtime-ops`
   — `docs/` (all phase docs incl. this one, `docs/adr/`).
2. `config+deploy: runtime/manager unit templates, example env files, worker registry`
   — `deploy/`, `config/*.example.*`, `config/workers.yaml`.
3. `scripts: runtime launch/health, daemon-mode launcher, principal CLI, verify_worker_config, e2e scripts`
   — `scripts/`.
4. `src: Phases 3B + 4B–4F.2 core implementation` — all of `src/agent_bridge/`
   (one commit; phases are interleaved in these files).
5. `tests: Phases 3B + 4B–4F.2 suites` — all new/modified tests.
6. `chore: gitignore (parked/), AGENTS.md, pyproject console script`
   — `.gitignore`, `AGENTS.md`, `pyproject.toml`.

Alternative: a single checkpoint commit
`feat: Phases 3B–4F.2 — durable tasks, runtime daemon, manager, integration
executor` is also defensible. **No push** in either case (branch is already
4 commits ahead of origin; pushing remains a separate explicit decision).
Commits are created only at Checkpoint B **if separately authorized**.

### A.11 Proposed configuration changes (per checkpoint)

| Checkpoint | Change | File(s) | Reversal |
| --- | --- | --- | --- |
| B | Backups only; optional Git checkpoint commits | `data/backup-2026-12-14/`; git | n/a (additive) |
| C | Worker A baseURL 8082→8083; registry `inference_endpoint` for A → `http://127.0.0.1:8083/v1`; mock `thor128-2-qwen4` → `available: false` | `~/.config/agent-bridge-worker/opencode/opencode.json`; `config/workers.yaml` | restore backups; restart worker A unit |
| D | Create `~/.config/agent-bridge/runtime.env` (generated token, 600); install `agent-bridge-runtime.service`; stop legacy bridge processes; daemon starts → DB migrates v0→v4 | new env file; new unit; processes 33535/67304/67616 | stop daemon; restore lease handling; DB restore only if reverting to pre-4B code |
| E | Primary MCP registration → `run-bridge-daemon-mode.sh --runtime-url http://127.0.0.1:4310` | `~/.config/opencode/opencode.jsonc` | restore legacy command; restart session |
| F | Manager server config + creds; `manager:` registry section; install `agent-bridge-manager.service`; daemon restart loads dispatcher | `~/.config/agent-bridge-manager/`, `~/.config/agent-bridge/manager-serve.env`, `manager.env`, `config/workers.yaml`, new unit | stop/disable unit; remove `manager:` section; restart daemon |

Notes:

- **Inference group naming:** after the Checkpoint C repoint the two workers
  no longer share a physical backend; the group id `qwen4-thor128-2` (cap 2)
  becomes misleading but remains a valid global job cap. Proposal: keep the
  cap, rename the group to something topology-neutral (e.g. `qwen4-pair`) in
  the same registry edit, or leave as-is and document. Operator decides; no
  capacity change (principle: no concurrency increase without evidence).
- **Manager credentials in the daemon environment:** the daemon builds the
  manager adapter from the `manager:` registry section and reads
  `OPENCODE_MANAGER_USERNAME/PASSWORD` from its own process environment. The
  minimum change is to add those two variables to `~/.config/agent-bridge/
  runtime.env` (already read by the unit, chmod 600). No unit edit required.
- **No inference parameter changes** anywhere in this plan (ctx, parallel,
  sampling untouched). No new model instances. No llama-swap changes.

### A.12 Required backups (Checkpoint B)

All under `data/backup-2026-12-14/` (gitignored; `chmod 700`, credential
files `chmod 600`):

1. Production SQLite DB — **consistent snapshot via the sqlite backup API**
   (WAL-safe while the legacy bridge keeps running; a plain `cp` of the three
   files is only acceptable with the bridge stopped).
2. `data/agent_bridge.db.lease` (state record).
3. `config/workers.yaml` (production registry).
4. `~/.config/opencode/opencode.jsonc` (primary config — protect; may embed
   provider settings).
5. Worker A/B `opencode.json` (XDG dirs).
6. `~/.config/agent-bridge/{bridge.env,worker-serve.env,worker2-serve.env}`
   (credentials — protected).
7. systemd user units: `opencode-serve`, `agent-bridge-opencode-worker`,
   `agent-bridge-opencode-worker2`, `qwen4-tunnel`,
   `qwen4-worker-a-inference`.
8. Integrity verification of the snapshot (`PRAGMA integrity_check`,
   `user_version`, row counts) before proceeding.

### A.13 Service interruption expectations

| Checkpoint | Interruption | Duration | Controlling session |
| --- | --- | --- | --- |
| B | none | — | unaffected |
| C | Worker A unit restart | ~10–20 s (no active jobs) | unaffected |
| D | Legacy bridge processes stopped; MCP tools unavailable to the primary session until E | minutes | **unaffected** with the recommended procedure (disable registration + kill children); session restart only if the operator chooses that route |
| E | OpenCode service restart (MCP re-registration) | ~1 min | **terminated** — handoff required (§A.16) |
| F | Manager unit start; daemon restart (loads `manager:` section) | daemon restart ~5–10 s; workers unaffected | unaffected |
| G | none (smoke tests only) | — | unaffected |

### A.14 Deployment risks

| ID | Risk | Class | Mitigation |
| --- | --- | --- | --- |
| D-R1 | Checkpoint E restarts the service hosting this agent session | operational | Handoff document persisted before the restart; operator executes the restart and verification outside the session (§A.16) |
| D-R2 | Lease race: OpenCode respawns the legacy bridge before the daemon claims the lease | operational | Disable the MCP registration first, then kill 33535/67304/67616, confirm the lease is stale/absent before starting the daemon; the daemon is fail-closed against any live lease |
| D-R3 | Live-DB migration v0→v4 failure | low | Additive, replay-safe, exercised on a copy (4F.1 §10.2); backup taken first; rollback = restore backup |
| D-R4 | Worker A repoint breaks if :8083 changes | low | `verify_worker_config.py` + isolated inference task before proceeding; rollback = restore baseURL + restart unit |
| D-R5 | Mock worker accidental dispatch | low | `available: false` in Checkpoint C |
| D-R6 | llama-swap TTL eviction interrupts a long manager burst on :8080 | unverified (4F.1 R3) | Manager bursts are short/batched; load-test in 4F.4; active requests presumably reset the idle TTL |
| D-R7 | Daemon down → MCP tools fail | by design | Fail-closed `RuntimeUnavailableError`, no unsafe legacy fallback; systemd `Restart=on-failure` |
| D-R8 | Pre-4B dormant peers (67304/67616) interfere | low | Stopped in Checkpoint D along with 33535; any respawned peer with current code becomes a read-only peer of the daemon by design |

### A.15 Rollback sequences (prepared, per checkpoint)

**Checkpoint C rollback:** restore `worker-a-opencode.json` and
`workers.yaml` from the Checkpoint B backup →
`systemctl --user restart agent-bridge-opencode-worker` → re-run
`scripts/verify_worker_config.py`.

**Checkpoint D rollback:**

```bash
systemctl --user stop agent-bridge-runtime
# If the DB was migrated and a revert to pre-4B code is required:
#   stop all bridge processes -> replace data/agent_bridge.db with the
#   backup -> remove -wal/-shm sidecars -> restart. (4F.1 §10.3)
# Otherwise (staying on 4B+ code): no DB action needed; re-enable the legacy
# MCP registration and restart the OpenCode session.
rm ~/.config/systemd/user/agent-bridge-runtime.service   # optional
systemctl --user daemon-reload
```

**Checkpoint E rollback:** restore the legacy `agent-bridge` MCP command
(`scripts/run-bridge.sh`) in `opencode.jsonc` → stop the daemon first →
restart the OpenCode session. (While the daemon is live, a legacy server
becomes a read-only peer; stop the daemon before switching the client.)

**Checkpoint F rollback:** `systemctl --user stop agent-bridge-manager` →
remove the `manager:` section from `workers.yaml` →
`systemctl --user restart agent-bridge-runtime`. Direct-mode operation is
unaffected at every step.

### A.16 Controlling-session protection (brief §10)

Checkpoints D (optional route) and E can terminate the OpenCode service
(pid 33220) that hosts this agent session. Before any such operation:

1. This document is updated with the completed checkpoint, executed commands,
   verification results, and the next required action.
2. A handoff block naming the exact operator commands to run **outside** the
   session is provided (written into this document at that checkpoint).
3. No background changes are scheduled to work around session termination.

The recommended Checkpoint D procedure avoids session termination entirely
(disable MCP registration → kill legacy children → start daemon); only
Checkpoint E strictly requires the restart, and its handoff will be persisted
at the end of Checkpoint D.

### A.17 Unresolved blockers

**None.** All 4F.1 blockers are closed: B1 (integration executor, 4F.2),
B2 (daemon-owned dispatcher, 4F.2), B3 (ForgeCAD identity, verified again
today), B4 (`runtime.env` + legacy lease — handled by Checkpoints D steps),
B5/B6 (example config + operator surfaces, 4F.2), B7 (mock entry — Checkpoint
C), B8 (stale bridge/DB v0 — Checkpoints D). The verification-policy gap
(§A.9) is dispositioned by retaining manual integration mode.

### A.18 Cost-first compliance (deployment plan)

- Local inference only; no paid external API is invoked or enabled
  (`economy_hybrid` default profile; `authorize_external` remains the single
  gate — 4E §2.3).
- No new model instances; :8083 is already running; llama-swap stays
  lazy-loaded (zero resident cost for the manager when idle).
- No periodic LLM polling: the runtime is deterministic; the manager is
  event-triggered with debounced batches (4D §2.1).
- No worker-concurrency increase (group cap stays 2).
- No inference parameters changed; no additional inference nodes.
- Local-only operation remains fully supported at every checkpoint.

---

## Checkpoint B — Backups and recoverable source checkpoint

*(pending operator approval — to be recorded here)*

## Checkpoint C — Worker inference allocation

*(pending)*

## Checkpoint D — Persistent runtime

*(pending)*

## Checkpoint E — Thin MCP transport

*(pending)*

## Checkpoint F — Local engineering manager

*(pending)*

## Checkpoint G — Deployment acceptance

*(pending)*

## Known limitations (carried)

- Local duration/rework metrics untracked (4F.1 §15, principle 12 partial).
- `task_integrate` is synchronous; the daemon's 2 s integration loop is the
  production path (4F.2 §7).
- llama-swap TTL behavior during long manager bursts unverified (4F.1 R3).
- Full crash recovery, autonomous integration, and real-model hierarchical
  execution validation belong to Phase 4F.4.