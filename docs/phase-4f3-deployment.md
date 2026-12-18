# Phase 4F.3 — Controlled Production Deployment

**Status:** Checkpoints D, E, F, and **G complete**. Checkpoint F: manager
activated and hardened (deny-all tools, isolated workspace, decision-only
system prompt); dispatcher event-window stall bug fixed and activated under
one approved runtime restart (PID 450424); the stalled acceptance workflow
recovered end-to-end (cursor 20 → 48, task COMPLETED at a record-only
integration boundary, no duplication); inference memory optimized under
operator authorization (manager 32768 ctx/1 slot, Worker A 131072 ctx/1
slot) — **MemAvailable 42 GiB with both local inference instances loaded**
(vs 3.4 GiB under the old configuration; ≥24 GiB target met). Two findings
were resolved during acceptance: unrestricted manager tool use (F.10,
contained same-day; final containment in F.15) and the dispatcher stall
(F.11, fixed + regression-tested; activated in F.16). **DD-2 resolved and
activated**: fail-closed integration verification implemented and
regression-tested (12 new tests; full suite 619 passed), then activated in
production via one operator-approved controlled runtime restart (PID
498500, 2026-12-14 ~18:08 EST; evidence in the "DD-2 activation" record
below and `docs/phase-4f4-results.md` §5). **Checkpoint G** (minimal
deployment-readiness review) passed — see §"Checkpoint G" below and
`docs/phase-4f4-results.md`. Next: real ForgeCAD/SolidCraft engineering
work via the operator handoff (`docs/forgecad-handoff.md`). This document
is updated after each approved checkpoint.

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

## Deployment decisions (operator-approved at Checkpoint B, 2026-12-14)

### DD-1 — Legacy bridge shutdown (Checkpoints D/E)

For stopping the legacy bridge, **prefer a controlled OpenCode shutdown and
restart executed from an independent operator terminal** (outside the
controlling session). **Do not assume that editing the MCP configuration
dynamically disables an already-running MCP server** — the running legacy
bridge child must be confirmed exited by process inspection, not inferred
from config state.

The deterministic sequence for Checkpoints D/E (to be executed with explicit
operator approval at each stage boundary; **not** executed during Checkpoint
B):

1. Persist the deployment handoff (this document updated; operator commands
   for outside-session execution written down).
2. Stop the primary OpenCode service (`systemctl --user stop opencode-serve`)
   from an independent operator terminal.
3. Confirm **all** associated legacy bridge processes have exited
   (`pgrep -af agent-bridge` shows no children of the stopped service;
   expected at time of writing: pids 33535, 67304, 67616 — re-verify live).
4. Confirm ownership lease release or safe expiration: the lease file is
   removed on graceful exit, or expires via TTL (60 s) otherwise. Do not
   forcibly remove a live lease without establishing its owner is gone.
5. Start the persistent runtime (`systemctl --user start agent-bridge-runtime`);
   verify health/readiness and exclusive ownership.
6. Activate the daemon-backed MCP configuration in
   `~/.config/opencode/opencode.jsonc` (Checkpoint E edit).
7. Restart OpenCode (`systemctl --user start opencode-serve`) and verify the
   new MCP connection (27 operations available, daemon authoritative).

Operator approval boundaries between deployment stages are preserved.
Unnecessary primary OpenCode restarts are avoided wherever practical (the
sequence above performs at most one, spanning D→E).

### DD-2 — Autonomous integration verification enforcement

Manual integration remains the default during initial deployment (unchanged
from Checkpoint A §A.9). **Before enabling autonomous integration in Phase
4F.4 or the ForgeCAD pilot, fail-closed verification enforcement must be
implemented and tested**: an autonomous integration request must not land
changes when required verification is missing, invalid, or unsuccessful. An
operational instruction alone is **not** sufficient enforcement — the
boundary must be enforced in code (metadata-update validation and/or executor
precheck) with test coverage. This correction is **not** implemented during
Checkpoint B.

**Resolved 2026-12-14 (Phase 4F.4):** executor precheck implemented — for
autonomous projects, a usable `verification_command` is required before
staging, and landing requires evidence bound to the exact staged merge
commit (`_verification_configured` / `_verification_gate` in
`src/agent_bridge/integration.py`); manual-integration behavior preserved.
12 targeted regression tests; full suite 619 passed. Root cause, tests, and
the activation boundary (restart required; unreachable while autonomous is
disabled) are recorded in `docs/phase-4f4-results.md` §1–§3, §5.

### DD-3 — Other approved decisions (Checkpoint B)

- Backups: created and verified (see Checkpoint B record).
- Git: a **single** local checkpoint commit authorized; **no push** to any
  remote.
- Manual integration mode retained during initial deployment.
- The existing supervised SSH tunnel (`qwen4-tunnel.service`) is **not**
  modified.
- The old lease file is a diagnostic record only; it must not be
  automatically restored during rollback (ownership is re-established by the
  runtime claiming a fresh lease).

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
| D-R2 | Lease race: OpenCode respawns the legacy bridge before the daemon claims the lease | operational | Per DD-1: controlled OpenCode shutdown from an independent terminal, confirm all legacy bridge processes exited and the lease is released/expired, **then** start the daemon; the daemon is fail-closed against any live lease |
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

Per decision DD-1 (operator-approved at Checkpoint B), the legacy bridge is
stopped via a **controlled OpenCode shutdown and restart from an independent
operator terminal** — not by assuming a config edit disables a running MCP
server. The full deterministic sequence (handoff → stop service → confirm
processes exited → confirm lease release/expiry → start runtime → activate
daemon MCP config → restart OpenCode → verify) is recorded in DD-1 and will
be re-confirmed with live pids at execution time. The handoff for this
sequence is persisted at the end of Checkpoint D, before any operation that
can terminate the controlling session.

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

## Checkpoint B — Backups and recoverable source checkpoint (2026-12-14)

**Approved scope:** create and verify production backups; create a single
local Git checkpoint commit; no push; manual integration retained; SSH tunnel
untouched. All executed as approved. **No production service was restarted
and no live database migration occurred.**

### B.1 Backup location and permissions

- Root: `/home/nmc220/.local/share/agent-bridge-backups/20261214T103852/`
  (timestamped, unique, **outside the git repository**).
- Directory tree: `0700` throughout. Sensitive files `0600`
  (`env/*.env`, `config/opencode.jsonc`, lease record); DB snapshot `0400`.
- Completeness manifest: `MANIFEST.sha256` (19 files);
  `sha256sum -c` → **all files OK**.
- Full record: `BACKUP-NOTES.md` inside the backup directory.

### B.2 Database snapshot and integrity verification

Created with the **SQLite backup API** while the legacy bridge (pid 33535)
kept running (WAL-safe). The snapshot inherited WAL mode; it was checkpointed
(`wal_checkpoint(TRUNCATE)`), converted to self-contained DELETE journal
mode, and sidecars removed — the backup is a single file.

| Check | Snapshot | Live | Result |
| --- | --- | --- | --- |
| `PRAGMA integrity_check` | ok | ok | **match** |
| `PRAGMA user_version` | 0 | 0 | **match** (pre-migration state recorded) |
| Row counts (jobs / job_logs / worktrees) | 4 / 20 / 4 | 4 / 20 / 4 | **match** |
| Job `(job_id, state)` rows | — | — | **identical** (2 COMPLETED, 2 FAILED; full history preserved) |
| Active worktree rows | 4 | 4 | **match** |

### B.3 Backup inventory

| Backup path | Source |
| --- | --- |
| `db/agent_bridge.db` | `data/agent_bridge.db` (backup-API snapshot) |
| `db/agent_bridge.db.lease` | `data/agent_bridge.db.lease` (diagnostic record; **not** for automatic restore — DD-3) |
| `config/workers.yaml` | `config/workers.yaml` (production registry) |
| `config/opencode.jsonc` | `~/.config/opencode/opencode.jsonc` |
| `config/agent-bridge-worker-opencode.json` | `~/.config/agent-bridge-worker/opencode/opencode.json` |
| `config/agent-bridge-worker2-opencode.json` | `~/.config/agent-bridge-worker2/opencode/opencode.json` |
| `env/bridge.env`, `env/worker-serve.env`, `env/worker2-serve.env` | `~/.config/agent-bridge/` (credentials — 0600, never printed) |
| `systemd/*.service` (5 units) | `~/.config/systemd/user/`: opencode-serve, agent-bridge-opencode-worker, agent-bridge-opencode-worker2, qwen4-tunnel, qwen4-worker-a-inference |
| `scripts/*.sh` (4 scripts) | `scripts/`: run-bridge, run-bridge-daemon-mode, run-runtime, runtime-health |

### B.4 Git checkpoint

- **Commit:** `74e5ae157829405b057e6d8bcef845c17cdfc901`
- **Parent:** `11876cea8a7e601ccda7703793753c7efc6416f0`
- **Subject:** `feat: checkpoint hierarchical orchestration and deployment
  readiness through Phase 4F.2`
- **Contents:** 111 files changed, +35,676 / −718 — all 23 modified tracked
  files (identical to the preflight inventory; diffstat unchanged) plus 88 new
  files (config examples, `deploy/` templates, `docs/` including this
  document at its Checkpoint-A state, scripts, `src/` modules, tests).
- **Pre-staging review performed:** full porcelain inventory re-checked
  (23 M + 62 untracked paths, unchanged since preflight except this document);
  `config/workers.yaml` diff inspected in full — contains only
  version-controlled deployment configuration (inference group, worker
  endpoints, environment-variable *names*; no credential values); secret
  scans of the tracked diff and all untracked files (private-key shapes,
  API-key shapes, credential-shaped assignments) → **0 matches**; example env
  files confirmed placeholder-only (`change-me`).
- **Deliberately excluded:** everything matched by `.gitignore` —
  `data/` (production DB, WAL sidecars, lease), `.venv/`, `__pycache__/`
  (verified via `git check-ignore`), caches, `parked/`. Files outside the
  repository (env files under `~/.config/agent-bridge/`, the production DB,
  backups) were never staged. No logs, databases, or generated artifacts are
  in the commit.
- **Remaining working-tree changes:** none — `git status --porcelain` is
  empty after the commit (this document's Checkpoint-B update postdates the
  commit and is the only subsequent working-tree change, by design; the
  operator prohibited amending the checkpoint commit).
- **Branch position:** `main` is **5 commits ahead** of `origin/main`.
- **No push performed. No existing commit amended or rewritten.**
- **Regression evidence:** the committed source is exactly the tree that
  produced `606 passed in 103.51s` (Checkpoint A §A.2); the only post-run
  addition is `docs/phase-4f3-deployment.md` (documentation-only, no test
  impact).

### B.5 Recovery instructions

- **Database restore** (only when reverting to pre-4B code or after
  corruption): stop all bridge processes → copy
  `<backup>/db/agent_bridge.db` to `data/agent_bridge.db` → remove
  `data/agent_bridge.db-wal` / `-shm` → restart. **Do not restore the lease
  file** (DD-3); ownership is re-established by the runtime claiming a fresh
  lease.
- **Config restore:** copy the corresponding file from the backup's
  `config/`, `env/`, `systemd/`, or `scripts/` subdirectory back to its live
  location (mapping in B.3), preserving permissions; `systemctl --user
  daemon-reload` after unit changes.
- **Source restore:** `git reset --hard 11876ce` (pre-checkpoint) or
  `git revert 74e5ae1` (post-checkpoint) — local only; nothing was pushed.

### B.6 Confirmations

- No remote push occurred.
- No production service was restarted (verified: all unit states unchanged
  from Checkpoint A §A.3; legacy bridge pid 33535 still holds the live lease).
- No live database migration occurred (`data/agent_bridge.db` still at
  `user_version = 0`; only the backup snapshot was touched, read-only source).
- The supervised SSH tunnel was not modified.
- Credentials were never printed to terminal output, reports, or git.

## Checkpoint C — Worker inference allocation (2026-12-14)

**Approved scope:** correct worker inference mappings, fix resource grouping,
disable mock production resources, preserve Worker B and the SSH tunnel, and
verify actual inference execution on both physical backends. Executed as
approved. **No production service other than the Worker A unit was restarted;
no runtime deployed; no production database migration; no commits.**

### C.1 Pre-change verification

- Git checkpoint `74e5ae1` exists (`git cat-file -t` → commit).
- Checkpoint B backup manifest re-verified: **all files OK**.
- Production DB: **0 non-terminal jobs**, `user_version = 0` (read-only).
- :8083 healthy (`/health` → `{"status":"ok"}`, llama-server pid 28506 —
  re-confirmed live, not assumed); :8082 tunnel end-to-end `OK`;
  `qwen4-tunnel` active (MainPID 24762, `Restart=always`); Worker servers
  4098/4099 listening.

### C.2 Configuration changes

**Worker A server config** (`~/.config/agent-bridge-worker/opencode/opencode.json`):

- `provider.thor2.options.baseURL`: `http://127.0.0.1:8082/v1` →
  `http://127.0.0.1:8083/v1` — **the only change**. Model alias
  `thor2/qwen4-35b-a3b`, context limit 262144, permissions, and npm provider
  preserved. The :8083 llama-server runs `--alias qwen4-35b-a3b`, so no model
  alias change was needed.
- Cosmetic note (deliberately not changed): the provider display name still
  reads "Thor128-2 — Qwen4"; it is label-only.
- Backed up at Checkpoint B (`config/agent-bridge-worker-opencode.json`).

**Worker A unit restart:** `systemctl --user restart agent-bridge-opencode-worker`
— old pid 2297 → new pid 386343, `active (running)`; :4098 responds (401
without creds = up). **Only** the Worker A unit was restarted; the :8083
inference backend was **not** restarted (no blocker required it); Worker B
untouched (pid 2300 throughout).

**Production registry** (`config/workers.yaml`, uncommitted — commits are
prohibited at this checkpoint; rollback below):

| Field | Before | After |
| --- | --- | --- |
| Worker A `inference_endpoint` | `http://127.0.0.1:8082/v1` | `http://127.0.0.1:8083/v1` |
| Worker A `inference_group` | `qwen4-thor128-2` | `qwen4-thor128-dedicated` |
| Worker A `max_concurrent_jobs` | *(absent → no per-worker cap)* | `1` |
| Worker B `inference_endpoint` / `inference_group` | `:8082` / `qwen4-thor128-2` | **unchanged** |
| Worker B `max_concurrent_jobs` | `1` | `1` (unchanged) |
| Inference groups | `qwen4-thor128-2` cap **2** (shared) | `qwen4-thor128-dedicated` cap **1** + `qwen4-thor128-2` cap **1** (one worker each) |
| Mock `thor128-2-qwen4` | `available: true` | `available: false` |
| Orin entries | `available: false` | **unchanged** (no orin access) |

**Loaded-configuration verification (server-side, not just file state):**
`scripts/verify_worker_config.py` with credentials sourced —

- Worker A (:4098): health ok (1.18.27); model `qwen4-35b-a3b` found; the
  **server reports its own loaded provider baseURL as
  `http://127.0.0.1:8083/v1`** → registry match. The restarted worker loaded
  the new configuration.
- Worker B (:4099): health ok; baseURL reported `http://127.0.0.1:8082/v1` →
  match (unchanged).
- `load_workers` on the updated registry: 5 entries; both real workers
  `available=True, cap=1`, correct groups/endpoints; all three mock entries
  `available=False`; both inference groups declared, cap 1 each.

### C.3 Inference grouping — logical vs physical

Each implementation worker now has its own physical inference backend; each
group holds exactly one worker with cap 1, matching the per-worker
`max_concurrent_jobs: 1`. Per operator instruction, concurrency was **not**
increased because the :8083 backend supports `--parallel 2` — the scheduling
limit stays at 1 job per worker until evidence of useful throughput exists.

**Documented distinction (also in the registry comments):** an inference-group
cap is a **logical scheduling limit** only. It cannot express **physical
compute contention**: on thor128, the dedicated Worker A inference process
(:8083) and the future manager inference (:8080 via llama-swap) are separate
processes sharing one integrated GPU — real contention, not modelable by
group caps (4F.1 §8.1). thor128-2 is an independent machine (the only true
independent capacity in the topology).

### C.4 Mock exclusion

`thor128-2-qwen4` is `available: false`. Enforcement is in the scheduler:
registry-unavailable workers are excluded from eligibility and from explicit
dispatch (`scheduler.py:69-75, 117-119, 173` — jobs to them stay queued).
Hermetic enforcement tests re-run green: `pytest tests/test_scheduler.py
tests/test_config.py` → 30 passed. Orin mock entries remain registered but
unavailable; no orin machine was accessed.

### C.5 Real-inference verification (isolated harness)

Method: the repo's **production session driver** (`OpenCodeSessionDriver` —
the exact code path the bridge uses) driven directly against the real worker
servers, in disposable `/tmp` git repos. **No bridge process, no database, no
lease, no production service involved.** The stale legacy bridge (pid 33535,
still holding the old registry in memory) was deliberately not used and not
restarted; no second runtime was started against the production database.
Endpoint evidence = the inference servers' own Prometheus counters
(`llamacpp:prompt_tokens_total` / `tokens_predicted_total`), cross-checked
against per-session OpenCode telemetry. Credentials sourced from the private
env file; never printed.

Baselines before testing: :8083 **0 / 0** (idle since boot); thor128-2 :5800
696,250 / 300,934 (historical; later readings include ~20–500 tokens of
background thor2 traffic from the primary session).

| Run | Worker | Duration | Result | Model | Telemetry (in/out) | Endpoint evidence |
| --- | --- | --- | --- | --- | --- | --- |
| Sequential A | `thor128-opencode-qwen4` (:4098) | 38.6 s | DONE, marker file exact | `thor2/qwen4-35b-a3b` | 9,285 / 950 | **:8083: 0→9,285 prompt, 0→950 predicted — exact telemetry match**; thor128-2 unchanged beyond background noise |
| Sequential B | `thor128-opencode-qwen4-b` (:4099) | 28.4 s | DONE, marker file exact | `thor2/qwen4-35b-a3b` | 9,266 / 228 | **thor128-2 :5800: +9,287 prompt (≈ telemetry + ~21 background), +417 predicted; :8083 completely unchanged (9,285/950)** |
| Concurrent A+B | both, submitted together | 30.9 s total | both DONE, both marker files exact | `thor2/qwen4-35b-a3b` | A: 128/633 · B: 21/248 | At T+15 s **both sessions still running and both endpoints had processed new tokens in the same window**: :8083 +128/+633 (**exact match** to A's telemetry); thor128-2 +540/+1,041 (covers B's 21/248 plus background noise) |

Conclusions (evidence-based):

- **Worker A requests reach :8083** — its full sequential prompt volume (9,285
  tokens) appears only on :8083, exactly matching session telemetry, while
  Worker B's run left :8083 untouched.
- **Worker B requests reach thor128-2 through :8082** — its full sequential
  prompt volume appears only on thor128-2's :5800.
- **The workers no longer serialize through the same remote backend.**
- The concurrent run's low prompt-token counts are explained by llama-server
  prompt caching: `prompt_tokens_total` **excludes cached tokens** (per the
  metric's own HELP text), and the concurrent task prompts shared their prefix
  with the sequential runs. Generation tokens (the new work) are comparable to
  the sequential runs. This is an inference from the metric semantics + the
  observed deltas, not a separate cache measurement.
- No throughput-improvement claim is made (no comparable baseline measurement;
  the objective was correct independent allocation).

**Resource observations:** thor128 memory stable throughout — 66 GiB available
before, 65 GiB available during the concurrent run (57 GiB used); :8083
llama-server RSS ~11.9–12.4 GB (unit status). GPU utilization samples read
0–1 % — **not a reliable measurement on this integrated-GPU platform**
(`nvidia-smi` reports memory N/A; 4F.1 §5.2); the endpoint counters are the
authoritative activity evidence.

**Repo safety:** `solidcraft` (ForgeCAD) working tree clean before and after
every run (0 dirty lines, checked programmatically). All task work happened in
disposable `/tmp/opencode/cc-verify/repo-{a,b}`.

**Configuration-state distinctions (required):**

1. **Persisted to disk:** Worker A `opencode.json` (8083) + registry
   `workers.yaml` (endpoint, groups, caps, mock off) — done.
2. **Loaded by the restarted worker service:** Worker A now serves :8083 (server-reported, verified). Worker B unchanged.
3. **Actual endpoint activity:** proven by counters above (real inference on both backends).
4. **Only active after Checkpoint D:** the registry changes take effect for
   the *bridge/runtime* only when the persistent runtime starts (it loads the
   registry at boot). The stale legacy bridge keeps its old in-memory registry
   until it is stopped at Checkpoint D — it cannot dispatch under the new
   topology in the meantime (and no jobs are dispatched through it).

### C.6 Rollback commands (exact)

```bash
BK=/home/nmc220/.local/share/agent-bridge-backups/20261214T103852
# 1. Restore Worker A server config and restart ONLY the worker A unit:
cp "$BK/config/agent-bridge-worker-opencode.json" \
   ~/.config/agent-bridge-worker/opencode/opencode.json
systemctl --user restart agent-bridge-opencode-worker
# 2. Restore the registry (checkpoint commit = pre-C state; or use the backup):
git checkout -- config/workers.yaml
#    alternative: cp "$BK/config/workers.yaml" config/workers.yaml
# 3. Verify both workers against the restored expectations:
bash -c 'set -a; . ~/.config/agent-bridge/bridge.env; set +a; \
         .venv/bin/python scripts/verify_worker_config.py'
```

The stale legacy bridge is unaffected by either rollback (in-memory registry);
restored configuration takes effect on the next runtime/bridge start. The SSH
tunnel and inference backends were never modified and need no rollback.

### C.7 Production database and lease state (unchanged)

`data/agent_bridge.db`: `user_version = 0` (no migration), 0 non-terminal
jobs. Lease: still held by legacy bridge pid 33535 (heartbeat current). No
runtime deployed; no `runtime.env` created.

### C.8 Remaining limitations (carried into later checkpoints)

- Worker A provider display name is cosmetically stale ("Thor128-2").
- Prompt-cache accounting: repeated identical prompts under-count
  `prompt_tokens_total` (cached tokens excluded by the metric).
- GPU utilization is not measurably reported on this integrated platform.
- Background thor2 traffic adds small noise to thor128-2 counters.
- The concurrent run demonstrates simultaneous processing on both devices,
  not a throughput scaling factor.
- Verification sessions remain (settled) in the worker servers' session stores;
  workers preserve sessions by design.
- Registry changes are uncommitted (commits prohibited this checkpoint); they
  become operative for the runtime at Checkpoint D.

### C.9 Completion status

**Checkpoint C complete.** Worker A uses the dedicated local backend (:8083,
verified by exact counter/telemetry match); Worker B continues on thor128-2
via the unchanged supervised tunnel (verified); real inference executed and
verified on both; resource grouping reflects the corrected topology (one
worker per group, cap 1 each); mock workers excluded from production
scheduling; all unrelated services operational; rollback documented; production
database not migrated. **Stopped for operator review — Checkpoint D not begun.**

## Checkpoint D — Persistent runtime (COMPLETE — cutover executed by operator 2026-12-14)

**Status:** preparation was complete and verified (D.1–D.5 below); the
cutover itself was executed by the operator from an independent terminal per
decision DD-1 and completed successfully (D.7). The runbook followed is
`docs/phase-4f3-runtime-cutover-handoff.md`.

### D.1 Migration-path verification (disposable copy — production DB untouched)

Harness: `/tmp/opencode/mig_test.sh` + follow-up stale-lease test. The
production DB snapshot from the Checkpoint B backup was copied to
`/tmp/opencode/mig-4f3/`, and the **real** `agent-bridge-runtime` binary was
run against the copy with a mock-only registry, disposable port (4399+) and
disposable token. No second runtime was ever pointed at the production DB.

Verified (all on the disposable copy):

1. **v0 → v4 migration via the runtime daemon:** daemon #1 started on the v0
   copy, reached READY (`protocol_version 1`, `ready true`, uptime 0.78 s);
   `PRAGMA user_version` went 0 → 4; `integrity_check` ok.
2. **History preserved row-identically:** counts (jobs, job_logs, worktrees)
   = (4, 20, 4) before and after; job rows (id, state, task, repo, worker)
   identical; job_logs identical (20 rows, 1370 message bytes); worktree rows
   identical across all v0 columns (4 rows).
3. **Store stack opens the migrated DB:** JobStore reports schema_version 4;
   TaskStore, ManagerStore and MetricsStore (14 keys) all open read/write.
4. **Auth enforcement:** unauthenticated `GET /health` → HTTP 401.
5. **Competing-runtime refusal:** daemon #2 against the same DB exited 1 with
   `runtime ownership conflict: live runtime peer (pid …) owns …` (fail-closed,
   decision DD-2's enforcement verified at the ownership layer).
6. **Graceful shutdown:** daemon #1 SIGTERM → exit 0, `runtime stopping:
   ceasing to accept operations` → `runtime stopped`, lease file removed.
7. **Replay-safe restart:** daemon #3 started on the migrated DB: READY in
   0.8 s, `user_version` stays 4, integrity ok, jobs still 4, zero migration
   log lines (migration is a no-op on re-run), SIGTERM → exit 0.
8. **Stale-lease takeover (the exact cutover scenario):** a legacy-format
   lease (no `heartbeat_at`, no `role`, no `lease_id`, `ttl_seconds: 60`)
   written with a **dead** pid (999999) was taken over by daemon #4 on start;
   the lease was rewritten with the daemon's pid, `role: daemon`, a
   `lease_id` and a fresh heartbeat; SIGTERM → exit 0, lease released.
   Ownership rules confirmed in code (`service.py` `_claim_lease_unlocked`,
   decision D3): dead pid → take over; live+fresh → conflict/read-only;
   live+stale (> TTL) → take over. The production lease (pid 33535, legacy
   format) is therefore safely taken over once the legacy bridges die.

### D.2 Runtime configuration and unit installation

- `~/.config/agent-bridge/runtime.env` created (mode 600, owner nmc220):
  `AGENT_BRIDGE_RUNTIME_TOKEN` (43-char, `secrets.token_urlsafe(32)`,
  generated directly into the protected file — never printed, never
  committed), `AGENT_BRIDGE_RUNTIME_HOST=127.0.0.1`,
  `AGENT_BRIDGE_RUNTIME_PORT=4310`. Verified by sourcing (names/lengths only).
- `deploy/agent-bridge-runtime.service` installed to
  `~/.config/systemd/user/agent-bridge-runtime.service` with **one
  documented adjustment**: an additional
  `EnvironmentFile=/home/nmc220/.config/agent-bridge/bridge.env` line, so the
  worker credentials (`OPENCODE_BRIDGE_WORKER*_USERNAME/PASSWORD`) are present
  in the daemon process environment for the adapters. No secret duplication;
  `bridge.env` remains mode 600. `systemctl --user show … -p EnvironmentFiles`
  confirms both files registered.
- `systemctl --user daemon-reload` executed; unit **loaded, inactive (dead)**
  — not started. Restart policy `on-failure` / `RestartSec=5` (template
  review); `TimeoutStopSec=30`, `KillSignal=SIGTERM` for graceful shutdown.

### D.3 Persistence verification

- User lingering: `loginctl show-user nmc220 -p Linger` → `Linger=yes`
  (already enabled; user services survive SSH logout and start at boot — no
  elevated-privilege action needed, nothing to report as a blocker).
- Enablement convention: all existing infrastructure units
  (`opencode-serve`, both worker units, `qwen4-tunnel`,
  `qwen4-worker-a-inference`) are `enabled`. The runtime unit was enabled to
  match (`systemctl --user enable`, symlink into
  `default.target.wants`), satisfying "configured for the intended persistent
  operating behavior" without privileged changes.
- Boot-window analysis (documented for the operator): if a reboot occurs
  before the cutover, the runtime (enabled) starts and migrates v0 → v4
  (verified safe), while `opencode-serve`'s spawned legacy bridge finds the
  live `daemon` lease and serves read-only (4C behavior) — safe mixed state.
  After Checkpoint E the boot behavior is fully consistent (thin MCP client).
  To defer boot-start until after the cutover: `systemctl --user disable
  agent-bridge-runtime`.

### D.4 Production state at preparation time (re-verified immediately before handoff)

- Legacy bridge pid 33535 alive and holding `data/agent_bridge.db.lease`
  (legacy format: no `role`, `ttl_seconds: 60`); bridges 33535/67304/67616
  are children of `opencode-serve` (systemd stop terminates the cgroup).
- Production DB: `user_version = 0`, counts (4, 20, 4), **0 non-terminal
  jobs** (no active work to interrupt).
- Port 4310 free. Checkpoint B backup manifest still verifies OK.
- Worker infrastructure (worker A :4098, worker B :4099, tunnel :8082,
  inference :8083) active and enabled — the cutover does not touch them.
- Working tree: only `config/workers.yaml` + `docs/phase-4f3-deployment.md`
  modified (Checkpoint C changes preserved; no commit made — commits remain
  prohibited until the operator approves Checkpoint D completion).

### D.5 Cutover runbook

`docs/phase-4f3-runtime-cutover-handoff.md` contains the complete,
copy-pasteable sequence for the operator's independent SSH terminal:
pre-conditions (0a–0e) → stop `opencode-serve` → verify legacy processes
gone → verify lease released/dead → verify no DB writers → pre-migration
snapshot → start runtime → health/readiness → migration/ownership/binding/
registry verification → post-cutover invariant checks; plus failure-handling
table, two-level rollback (Level 1: stop runtime, DB stays v4; Level 2:
restore Step 6 snapshot, never restore a lease file), and agent-resume
instructions. Key invariants encoded there: do not restart OpenCode with the
legacy registration while the runtime is live; do not hand-delete the lease
file; do not start a second runtime against the production DB; worker
services, inference backends and the tunnel stay running throughout.

### D.6 Completion status (preparation)

**Checkpoint D preparation complete.** Runtime config, systemd unit
(installed, loaded, inactive, enabled), persistence (linger already on),
migration safety, ownership/fencing behavior, auth, and the operator cutover
runbook were all in place and verified on disposable state. The production
cutover sequence was ready for operator execution. *(Historical record —
superseded by D.7 below, which records the executed cutover.)*

### D.7 Cutover executed and verified (2026-12-14)

The operator executed the DD-1 sequence from an independent terminal and the
results were reviewed externally. **Operator-provided evidence** (verified by
the operator, externally reviewed):

- All preflight checks passed; **zero non-terminal jobs** before cutover.
- Primary OpenCode stopped successfully; **all legacy bridge processes
  exited**; no process held the production database or its WAL/SHM files;
  the remaining legacy lease owner was confirmed dead.
- Final pre-migration snapshot:
  `~/.local/share/agent-bridge-backups/pre-migration-20261214T130525/agent_bridge.db`
  — integrity **OK**, schema **v0**, counts **(4 jobs, 20 logs, 4 worktrees)**.
- Persistent runtime started **13:05:45 EST**; **PID 409133**; unit enabled
  and active; health **OK**, readiness **yes**.
- Production database migrated to **schema v4**; integrity **OK**; counts
  preserved **(4, 20, 4)**.
- Runtime lease: **PID 409133, role `daemon`**; listener **127.0.0.1:4310**;
  unauthenticated health request → **HTTP 401**.
- Both real workers available and ready; legacy mock worker and both Orin
  registrations unavailable; both worker OpenCode services, the dedicated
  Worker A inference service, and the Worker B SSH tunnel remained active.
- No legacy bridge processes remained after cutover.

**Independent re-verification in the Checkpoint E session** (this document's
author, 2026-12-14, read-only):

- `scripts/runtime-health.sh` → `{"status":"ok","protocol_version":1,
  "pid":409133,"ready":true}`; lease file `data/agent_bridge.db.lease`:
  `pid 409133, role daemon`.
- `data/agent_bridge.db`: `PRAGMA user_version = 4`, `integrity_check ok`,
  counts `(4, 20, 4)`, 0 non-terminal jobs; the four historical job rows
  (2 COMPLETED, 2 FAILED) intact.
- Port 4310 bound to **loopback only**; `fuser data/agent_bridge.db` shows
  **only PID 409133** — no thin client or other process holds the database.
- Process inventory: only the runtime daemon (409133) and thin MCP clients
  running `--mode daemon`; **no legacy in-process scheduler**.
- All six infrastructure units active: `agent-bridge-runtime`,
  `opencode-serve`, both worker units, `qwen4-tunnel`,
  `qwen4-worker-a-inference`.

**Checkpoint D complete.**

## Checkpoint E — Thin MCP activation and acceptance (COMPLETE — 2026-12-14)

### E.0 Manual activation (operator-provided, externally reviewed)

- The operator backed up the primary OpenCode configuration to
  `~/.config/opencode/opencode.jsonc.pre-daemon-20261214T131033` (present,
  mode 600, re-verified in this session).
- **Only** the `agent-bridge` MCP launcher command was changed. The current
  registration invokes
  `scripts/run-bridge-daemon-mode.sh --runtime-url http://127.0.0.1:4310`;
  the launcher loads the private runtime env file and explicitly selects
  daemon mode (re-verified in this session by reading the registration).
- Primary OpenCode was started successfully; `opencode-serve` active;
  `opencode mcp list` reports `agent-bridge` connected; runtime PID remained
  409133 with health OK / readiness yes; ownership remained PID 409133,
  role `daemon`; no competing legacy bridge process observed.

### E.1 Configuration and ownership (independently verified this session)

| Check | Result |
| --- | --- |
| MCP registration uses explicit daemon mode | **yes** — `run-bridge-daemon-mode.sh --runtime-url http://127.0.0.1:4310` |
| Persistent runtime healthy | **yes** — health `ok`, `ready: true`, PID 409133 |
| Exclusive ownership | **yes** — lease `pid 409133, role daemon`; only PID 409133 holds the DB (`fuser`) |
| No legacy in-process scheduler | **yes** — process inventory shows only the runtime and `--mode daemon` thin clients |
| Both real workers available | **yes** — `worker_list`: `thor128-opencode-qwen4`, `thor128-opencode-qwen4-b` available, 0 active jobs |
| Mock workers unavailable | **yes** — `thor128-2-qwen4`, `orin-1-qwen4`, `orin-2-qwen4` all `available: false` ("marked unavailable in registry") |
| Manager orchestration disabled | **yes** — no `manager:` section in `workers.yaml`; no `agent-bridge-manager` unit installed |
| Automatic external inference disabled | **yes** — cost policy `economy_hybrid`, `external_inference_enabled: false`, `automatic_external_inference: false`, zero invocation budget |
| Autonomous integration disabled | **yes** — opt-in flag default off; no projects exist, so no project carries the flag |
| Database state | **yes** — `user_version 4`, integrity ok, counts `(4, 20, 4)`, 0 non-terminal |

### E.2 MCP tool compatibility (live, this session)

- **Tool surface: 27 operations** — confirmed twice: counted on the
  production session's MCP surface, and measured by a disposable thin client
  (`list_tools` → `tool_count: 27`) against the production runtime.
- Representative read-only operations exercised through the live MCP
  interface (no production project was created for testing):
  - `worker_list` — 5 registry entries, correct availability split.
  - `project_list` / `task_list` / `escalation_list` / `integration_list` /
    `principal_pending` — empty collections, correct shape (no task-layer
    data exists yet; the stores open cleanly on the migrated v4 schema).
  - `bridge_metrics` — historical counters intact (worker tokens in/out
    707,961 / 77,399 from pre-cutover work).
  - `cost_status` — effective policy and zero external usage.
- **Origin proof:** the thin client never opens the database (`fuser` shows
  only PID 409133); every result above is served by the persistent runtime.
  Historical records remain accessible (four pre-cutover jobs readable via
  the store; 20 job_logs intact).

### E.3 Live worker execution and MCP lifecycle independence

Method: two bounded real jobs submitted through the daemon-backed MCP
interface (`worker_start`) into a disposable repository
`/tmp/opencode/4f3-e3/repo` (outside ForgeCAD and this repo), dispatched to
Worker A (`thor128-opencode-qwen4`, dedicated :8083 inference). Status
polling used deterministic RPC/SQL only — no LLM was invoked to monitor.

| Job | Outcome | Evidence |
| --- | --- | --- |
| `job-dd2d652e7da1` | COMPLETED in 21.3 s | `e3_marker.txt` = `PHASE-4F3-E3` exact, in worktree `agent-bridge/job-dd2d652e7da1`; model `thor2/qwen4-35b-a3b`; 9,319 in / 141 out tokens |
| `job-8e18c91593cc` | COMPLETED (disconnect test) | `e3_marker2.txt` = `PHASE-4F3-E3-2` and `e3_notes.txt` = `e3_marker2.txt`, both exact, in worktree `agent-bridge/job-8e18c91593cc` |

**Disconnect/reconnect sequence (job 2):**

1. Disposable thin MCP client #1 submitted the job and observed state
   `RUNNING`.
2. Client #1 was `SIGKILL`ed **while the job was active**; immediately
   afterwards the DB still showed the job `RUNNING` (not cancelled) and the
   runtime PID unchanged.
3. The job ran to `COMPLETED` under the daemon with **no MCP client
   attached** — the runtime owns the lifecycle.
4. A second, separate disposable thin client reconnected, inspected the same
   job (`worker_status` → `COMPLETED`) and collected its result
   (`worker_result`) — no duplicate execution: exactly **one** DB row per
   test task.
5. Throughout: runtime PID 409133 and lease (role `daemon`) unchanged; no
   second scheduler process appeared; 0 non-terminal jobs afterwards.

**Limitation (reported per brief):** the first job (21 s) completed before
the disconnect could be demonstrated on attempt 1; attempt 2 used corrected
status polling and a kill timed during `RUNNING`, establishing the evidence
above.

### E.4 Fail-closed behavior

A disposable thin MCP client was pointed at an **unused local port** (4399;
the production runtime was not stopped):

- The server started in daemon mode and logged `runtime daemon not
  reachable`; every tool call returned a clean, explicit error:
  `runtime unavailable at http://127.0.0.1:4399: All connection attempts
  failed`.
- **No legacy scheduler was launched** (process inventory after the test:
  only the production runtime and the primary session's thin client).
- **No production job was marked failed** — all six job rows kept their
  expected states (4 historical + 2 test, all COMPLETED except the two
  pre-cutover FAILED).
- **No fallback to in-process orchestration** — the server stayed in daemon
  mode with `runtime: None`; it never spawned a scheduler.

### E.5 Regression tests

Targeted runtime/daemon/MCP suites (this session, exit 0):

```
tests/test_mcp_daemon_mode.py tests/test_runtime_client.py
tests/test_runtime_daemon.py tests/test_runtime_protocol.py
tests/test_runtime_transport.py tests/test_ownership_runtime.py
tests/test_server.py tests/integration/test_mcp_stdio_daemon.py
tests/integration/test_daemon_process.py
→ 138 passed in 27.20s
```

### E.6 Current service topology (2026-12-14, post-Checkpoint E)

| Component | Host | Port | State |
| --- | --- | --- | --- |
| Primary OpenCode (`opencode-serve`) | thor128 | 4097 | active; MCP client = thin daemon-mode bridge |
| Persistent runtime (`agent-bridge-runtime`) | thor128 | 4310 loopback | active, PID 409133, lease role `daemon`, schema v4 |
| Worker A OpenCode | thor128 | 4098 | active; inference :8083 (dedicated, local) |
| Worker B OpenCode | thor128 | 4099 | active; inference via tunnel :8082 → thor128-2 :8081 |
| SSH tunnel (`qwen4-tunnel`) | thor128 | 8082 | active, untouched |
| thor128-2 | — | 8081 | inference only |
| Manager / Orins | — | — | not installed / offline (out of scope) |

### E.7 Rollback instructions (current state)

- **Checkpoint E rollback:** restore the legacy `agent-bridge` MCP command
  from `~/.config/opencode/opencode.jsonc.pre-daemon-20261214T131033` →
  **stop the runtime first** (`systemctl --user stop agent-bridge-runtime`)
  → restart the OpenCode session. While the daemon is live a legacy server
  becomes a read-only peer, so the daemon must be stopped before switching
  the client.
- **Checkpoint D rollback levels:** as documented in
  `docs/phase-4f3-runtime-cutover-handoff.md` §6 (Level 1: stop runtime, DB
  stays v4; Level 2: restore the pre-migration snapshot
  `pre-migration-20261214T130525/agent_bridge.db`, never restore a lease
  file). The Checkpoint B backup set remains intact for full recovery.

### E.8 Cost-first compliance (Checkpoint E)

- All acceptance inference was local (`thor2/qwen4-35b-a3b` on the dedicated
  :8083 backend); **no paid external API** was invoked or enabled
  (`external_inference_enabled: false`, `automatic_external_inference:
  false`, zero-budget policy verified live via `cost_status`).
- No LLM was used to monitor job status — deterministic RPC/SQL polling
  only (principle: verified output per dollar, no token burn on monitoring).
- No new model instances, no inference parameter changes, no concurrency
  increase (group caps unchanged), no worker restarts.
- Local-only operation remains fully supported; the thin client adds no
  inference cost.
- Test artifacts: two job rows and two preserved worktrees in the production
  store (by design — worktrees are never auto-deleted); the disposable repo
  under `/tmp/opencode/4f3-e3` can be removed at any time.

### E.9 Remaining limitations (carried into Checkpoint F)

- **DD-2 verification gap unresolved:** autonomous integration without a
  `verification_command` still lands merges (`not_configured` → allowed).
  This **must** be enforced in code (metadata validation and/or executor
  precheck, with tests) **before** autonomous integration is enabled in
  Phase 4F.4. An operational instruction alone is not sufficient protection.
- E.4 errors surface as MCP tool-result errors (closed `RuntimeUnavailable`
  taxonomy) rather than transport-level exceptions — clear and fail-closed,
  noted for completeness.
- The two acceptance jobs remain in production history (6 jobs total);
  historical counts cited in earlier checkpoints (4 jobs) predate them.

**Checkpoint E complete. Stopped — Checkpoint F not begun; awaiting explicit
operator approval.**

## Checkpoint F — Local engineering manager (CONFIGURED; activation pending
operator approval — 2026-12-14)

**Status:** all Checkpoint F configuration preparation is complete and
verified; the manager OpenCode service is installed, started, and independently
verified. **Activating manager dispatch requires a persistent runtime restart**
(the daemon loads the registry — including the `manager:` section — at startup
only; there is no hot-reload path, verified in source). Per the Checkpoint F
brief, this session **stopped at the activation boundary**; the runtime was
**not** restarted. Operator activation runbook: F.6 below.

### F.1 Preflight (2026-12-14, all read-only)

| Check | Result |
| --- | --- |
| Runtime health / ownership | healthy, PID 409133, lease role `daemon`, ready |
| Production DB | `user_version 4`, integrity ok, counts `(6, 32, 6)`, **0 non-terminal jobs** |
| Worker services | `agent-bridge-opencode-worker` (:4098) and `-worker2` (:4099) active; both respond (401 without creds = up) |
| Inference paths | :8083 healthy (200); tunnel :8082 `/health` → OK; Worker A llama-server RSS ≈ 13.2 GB |
| Port 4100 | free before install; now bound **loopback-only** by the manager unit |
| llama-swap :8080 | listening (system unit `llama.service` active); `qwen4-35b-a3b` registered (alias `default`), status **unloaded** (lazy) |
| Resources | 66 GiB RAM available; swap 102 MiB / 2 GiB; GPU memory not reportable on this platform (known limitation) |
| Templates/contracts | `deploy/agent-bridge-manager.service`, `config/manager.example.env`, `ManagerConfig` schema, `OpenCodeManagerAdapter` — all present and used as-is |
| Git state | unchanged from Checkpoint E (`config/workers.yaml`, this document modified; handoff doc untracked); no commits |

### F.2 Manager lifecycle architecture (determined from source)

- The **runtime daemon is the sole lifecycle owner**: `RuntimeDaemon.start()`
  builds the manager dispatcher from the registry's `manager:` section
  (`daemon.py:_start_manager_dispatcher`) and supervises it; a second
  dispatcher is never started. The dispatcher is **event-driven only**
  (`ManagerDispatcher` watches the durable event log; non-qualifying events
  are consumed without inference; only `hierarchical` projects engage it).
- The registry is loaded **once at daemon startup**; no reload path exists
  (verified by source inspection). Therefore **activation = one runtime
  restart**; the restart is brief (~5–10 s per the Checkpoint A plan) and
  does not touch worker services, inference backends, or the tunnel.
- The manager OpenCode **server** is independent of the daemon: it can be
  installed and started without any runtime restart (done below).
- The running daemon (PID 409133) loaded the registry **before** the
  `manager:` section was added, so it remains manager-less and healthy
  (re-verified after the edit).

### F.3 Configuration applied (2026-12-14)

1. **Isolated manager server config** —
   `~/.config/agent-bridge-manager/opencode/opencode.json` (new XDG tree:
   config/data/state/cache all under `agent-bridge-manager`): model
   `thor2/qwen4-35b-a3b`; provider `thor2` = `@ai-sdk/openai-compatible`,
   baseURL `http://127.0.0.1:8080/v1` (existing llama-swap — **no new
   inference instance**); context limit 524288 (matches the server's actual
   `--ctx-size` in `/etc/llama-swap/config.yaml`); permission `{"*": "allow"}`
   (non-interactive, mirrors the worker servers). **No `mcp` section** — the
   manager cannot recursively invoke the agent-bridge MCP tools or create its
   own orchestration runtime.
2. **Credentials** — generated with `secrets.token_urlsafe(24)`, written
   directly to protected files, never printed:
   - server-side: `~/.config/agent-bridge/manager-serve.env` (mode 600):
     `OPENCODE_SERVER_USERNAME=manager`, `OPENCODE_SERVER_PASSWORD=<generated>`;
   - bridge-side: appended to `~/.config/agent-bridge/runtime.env` (mode 600,
     already loaded by the runtime unit): `OPENCODE_MANAGER_USERNAME/PASSWORD`
     with identical values (per deployment plan A.11 — no unit edit needed).
3. **Registry** — `manager:` section appended to `config/workers.yaml`
   (url `http://127.0.0.1:4100`, `worker_id: manager`,
   `username_env`/`password_env` as above; all tuning at implementation
   defaults: packet budget 8192 B, debounce 2 s, 7 decision-relevant event
   kinds). Validated: `load_workers` parses the section, builds the
   `OpenCodeManagerAdapter`, and all five worker entries are unchanged.
4. **Unit** — `deploy/agent-bridge-manager.service` installed verbatim to
   `~/.config/systemd/user/`, `daemon-reload`, **enabled + started**
   (PID 416436; loopback :4100; `Restart=always`; hardened).

### F.4 Manager endpoint verification (independent, no daemon involvement)

- Without credentials: `GET /global/health` → **401** (auth enforced).
- With credentials (sourced from the private env file; never printed):
  `/global/health` → `{"healthy":true,"version":"1.18.27"}`.
- `/config/providers` — server reports provider `thor2` with baseURL
  `http://127.0.0.1:8080/v1` and model `qwen4-35b-a3b`
  (limit context 524288 / output 32768) — the restarted-server config is the
  intended one. No MCP servers configured.
- Runtime re-checked after all config edits: still healthy, PID 409133 — the
  running daemon is unaffected by the registry change until a restart.

### F.5 Resource and inference constraints (honored)

- No additional inference server; the manager reuses llama-swap :8080.
- No model preloaded: `qwen4-35b-a3b` is **unloaded** on :8080 (lazy); the
  first manager invocation will load it (~13 GB RSS expected, matching the
  :8083 instance's footprint; 66 GiB RAM available, swap 102 MiB used).
- Worker A backend (:8083), Worker B tunnel (:8082 → thor128-2 :8081), worker
  units, and group caps (1 per worker) untouched. No Orin activation. No
  saturation benchmarks.
- **Pre-invocation baseline (for the post-activation comparison):** RAM 56 GiB
  used / 66 GiB available; swap 102 MiB; :8080 qwen4 unloaded; :8083 RSS
  ≈ 13.2 GB. GPU utilization not measurable on this integrated platform
  (carried limitation); endpoint counters and RSS are the activity evidence.
- Shared-GPU contention note (from 4F.1 §8.1 / Checkpoint C §C.3): the :8080
  manager backend and the :8083 Worker A backend are separate processes on one
  integrated GPU; group caps cannot express this. The bounded acceptance test
  (F.6) will observe memory/swap deltas; no throughput claims are made.

### F.6 Activation runbook (operator — requires approval; NOT executed)

Preconditions already satisfied: manager service active and verified (F.4);
zero non-terminal jobs; consistent DB backup created at
`~/.local/share/agent-bridge-backups/pre-manager-activation-20261214T134228/`
(integrity ok, v4, counts (6, 32, 6), 0 non-terminal).

```bash
# 1. Re-confirm zero active jobs immediately before the restart
cd /home/nmc220/code/DistributedAgentBridge
.venv/bin/python -c "import sqlite3; c=sqlite3.connect('file:data/agent_bridge.db?mode=ro', uri=True); \
print('non-terminal:', c.execute(\"SELECT COUNT(*) FROM jobs WHERE state IN ('QUEUED','ASSIGNED','RUNNING','CANCEL_REQUESTED')\").fetchone()[0])"

# 2. Confirm the manager server is still healthy
bash -c 'set -a; . ~/.config/agent-bridge/manager-serve.env; set +a; \
AUTH=$(printf "%s:%s" "$OPENCODE_SERVER_USERNAME" "$OPENCODE_SERVER_PASSWORD" | base64 -w0); \
curl -s -H "Authorization: Basic $AUTH" http://127.0.0.1:4100/global/health'

# 3. Restart the runtime (loads the manager: section; starts the dispatcher)
systemctl --user restart agent-bridge-runtime
sleep 3
scripts/runtime-health.sh            # expect: ok, ready: yes, NEW pid

# 4. Verify exactly one runtime + one manager dispatcher
journalctl --user -u agent-bridge-runtime --since "-1 min" --no-pager | \
  grep -iE "manager|dispatcher|ownership" | head -20
#    expect: ownership claimed; "manager dispatcher started" (or equivalent);
#    NO "ownership conflict"; exactly one daemon process:
pgrep -af "bin/agent-bridge-runtime"

# 5. Verify the manager is wired but inert (no hierarchical projects exist)
bash -c 'set -a; . ~/.config/agent-bridge/runtime.env; set +a; \
curl -s -H "Authorization: Bearer $AGENT_BRIDGE_RUNTIME_TOKEN" -H "Content-Type: application/json" \
  -d "{\"protocol_version\":1,\"op\":\"project_list\",\"params\":{}}" \
  http://127.0.0.1:4310/v1/rpc'    # expect: empty project list => zero manager invocations
```

**Expected effects:** ~5–10 s of MCP unavailability for clients (thin clients
fail closed with `RuntimeUnavailableError`, no fallback); worker services,
inference backends, and the tunnel untouched; new runtime PID; lease re-claimed
by the new PID (role `daemon`).

**Rollback (also a restart-gated operation):**

```bash
# Remove the manager: section from config/workers.yaml (and optionally the
# OPENCODE_MANAGER_* lines from runtime.env), then:
systemctl --user restart agent-bridge-runtime
# The manager OpenCode server can stay running (it is inert without the
# registry section) or be stopped with:
systemctl --user disable --now agent-bridge-manager
# DB is unaffected by manager activation (schema unchanged since v4); the
# pre-activation snapshot above is the restore source only if needed (it is
# not — activation writes no schema changes).
```

**Model replacement procedure (later, config-only):** edit
`~/.config/agent-bridge-manager/opencode/opencode.json` (model id and/or
provider baseURL — e.g. a different llama-swap model or a new local backend),
then restart **only** the manager server:
`systemctl --user restart agent-bridge-manager`. The runtime daemon and
workers need no restart (the bridge never hardcodes the manager model; it only
knows the server URL via the registry). Changing the registry `manager:`
section itself (url/credentials/tuning) would require a runtime restart.

### F.7 Regression evidence (this session)

Manager/config/cost subset (manager section parse, adapter contract,
dispatcher, lifecycle, registry, cost policy): **99 passed in 14.16 s**, exit
0. Checkpoint E's runtime/MCP subset (138 passed) remains the most recent
full-surface evidence; no source code was changed in Checkpoint F.

### F.8 Not yet performed (gated on activation approval)

- Runtime restart + dispatcher verification (F.6).
- F.6 bounded live hierarchical acceptance (disposable repo, hierarchical test
  project, real manager decomposition/review, two-worker exercise).
- F.7 event-driven behavior and failure-isolation demonstrations.
- F.8 telemetry capture (invocation counts, triggers, durations, tokens) and
  post-activation resource comparison.
- **DD-2 remains open:** the verification-policy gap must be fixed and
  regression-tested in Phase 4F.4 before autonomous integration is permitted.
  The acceptance test will use record-only integration decisions only.

### F.9 Activation executed (operator-approved restart, 2026-12-14 ~13:53)

Preconditions re-confirmed immediately before the restart: 0 non-terminal
jobs; manager endpoint healthy (`{"healthy":true,"version":"1.18.27"}`);
pre-activation backup verified (integrity ok, v4); all four worker/inference
services active.

Restart performed (`systemctl --user restart agent-bridge-runtime`);
post-restart verification:

| Check | Result |
| --- | --- |
| Runtime healthy/ready | yes — **new PID 421758**, `ready: true` |
| Lease ownership | **pid 421758, role `daemon`** |
| Exactly one authoritative runtime | yes — single `agent-bridge-runtime` process |
| Exactly one manager dispatcher | yes — journal: `engineering manager dispatcher started (poll 5.0s, 7 event kinds)`; single dispatcher task |
| Manager configuration loaded | yes — dispatcher started from the `manager:` section (no "manager section not configured" line) |
| Primary OpenCode MCP connectivity | yes — session MCP tools (worker_list, bridge_metrics, cost_status, project/task tools) served by the new daemon without client changes |
| Both real workers available | yes — `worker_list`: both `available: true`, 0 active jobs |
| Manager idle when no hierarchical project | yes — journal idle; `bridge_metrics` showed no `manager.*` keys (zero invocations) while 8 startup events were consumed without LLM |
| External inference disabled | yes — `cost_status`: `external_inference_enabled: false`, `automatic_external_inference: false`, budget 0 |
| Autonomous integration disabled | yes — project created without the flag (default off); verified again at F.10 (no merge landed) |

### F.10 First live manager cycles + containment finding

Acceptance project `proj-ac8d82639215` ("f6-acceptance", hierarchical) and
skeleton task `task-6cd915f31f90` (disposable repo `/tmp/opencode/4f3-f6/repo`).
Skeleton job completed on Worker A in ~20 s; `task.review_requested` triggered
manager batch 1.

**Finding 1 — unrestricted manager tool use (contained same session):** the
first two manager invocations (batch 1 attempts) ran as **agentic sessions**:
the local model issued `bash`/`read`/`grep`/`sqlite3` tool calls, explored the
production checkout, and **opened the production database in read-write mode**
(inspection queries observed; no writes detected). Sessions never settled
within the 300 s adapter wait (two consecutive `ManagerInvokeError` failures —
the batches stayed un-acked and were redelivered, exactly as designed).
Root cause: the unit template's suggested `permission {"*": "allow"}` makes
the manager a full tool-using agent; the adapter expects a bounded
decision-only responder.

Containment (no runtime restart needed — manager-server-side config):

- Production DB audited immediately: integrity ok, v4, counts consistent,
  tasks/events/jobs unchanged apart from the acceptance flow — **no writes**.
- The first (pre-hardening) session's storage was pruned by the server; its
  exact command list is not fully recoverable — recorded honestly as an audit
  gap. The observed retry-session commands were inspection-only.
- Manager `opencode.json` hardened: `permission` set to `"*": "deny"` with
  only `read`/`glob`/`grep`/`list` allowed; `bash`, `edit`, `task`,
  `webfetch`, `websearch`, `skill`, `lsp`, `todowrite`, `question`,
  `external_directory`, `doom_loop` all denied. Server restarted
  (manager-only; runtime/worker/tunnel untouched); loaded ruleset verified
  via the server's own `/config` endpoint. Backup of the pre-hardening file:
  `~/.config/agent-bridge-manager/opencode/opencode.json.bak-pre-hardening`.
- Known residual (documented, not fixed here): the adapter passes the daemon
  process cwd as the session directory when `manager.directory` is unset
  (`opencode_adapter.py:_create_session`), so sessions still run in the
  production checkout (read-only now). Recommended follow-up at the next
  approved restart: set `manager.directory` to an isolated workspace and/or
  add a decision-only `system_prompt` via the registry.

**Successful cycles after hardening (real local model, no external API):**

- Batch 1 (redelivered): valid structured decision — `approve` verdict on the
  skeleton with grounded findings (verified the worker output against spec;
  correctly identified the uncommitted worktree and **deferred** the merge
  directive rather than asserting a merge that had not happened). Batch acked.
- Batch 2 (triggered by the resulting `task.integration_pending` event):
  `merged` integration directive recorded, `decided_by: manager` —
  **record-only**: the integration row carries no execution evidence
  (`worker_commit`/`merged_commit`/`landing` all NULL), autonomous
  integration is off, and the repo's `main` branch is untouched
  (`90c9e00`, clean tree). Task transitioned to COMPLETED at the recorded
  decision boundary.
- Event-driven behavior confirmed live: one batch per meaningful event,
  debounce batching, decisions persisted before ack, batch ids deterministic,
  idle time between batches consumed 44 events with **zero** LLM calls beyond
  the two successful invocations (`bridge_metrics`: `manager.invocations: 2`,
  `events.processed_without_llm: 44` at 15:02).

**Finding 2 — test-design note:** an abstract "meta" task spec produced a
runaway/stalled worker session (18 min, inference flatlined); the job was
cancelled cleanly (0 non-terminal jobs, backend returned to idle) and re-seeded
with a concrete micro-task. Worker execution itself was healthy throughout.

### F.11 Dispatcher event-window stall bug (found live; fixed; restart pending)

The phase2b micro-task completed on Worker A (~25 s) and emitted
`task.review_requested` (event 44) — but **no manager batch followed** for
12+ minutes. Diagnosis (code + DB evidence):

- Project cursor stuck at event 20; the qualifying event sat at id 44.
- `ManagerDispatcher._select_project` scanned only the first
  `batch_event_limit` (20 in production, from registry `max_batch_size`)
  events after the cursor. With a longer prefix of non-qualifying events
  (cancellations, job lifecycle events), selection returned `None`,
  `poll_once` returned early **before** the non-qualifying-consumption path,
  and the cursor never advanced — a **permanent stall** for that project.
- Consequence under the old code: any new hierarchical project is also
  stalled once ≥20 events precede its qualifying event (selection window is
  global from the cursor) — the manager could never engage again. The
  hermetic suite missed it because test event sequences are shorter than the
  production window.

Fix (TDD): regression test
`tests/test_manager_dispatcher.py::test_qualifying_event_beyond_event_window_is_not_stalled`
(25-event non-qualifying prefix + qualifying event; production
`batch_event_limit=20`) — **red** on the old code ("cursor stuck at 0"),
**green** after the fix. The fix is minimal and additive:

- `storage.py list_events`: optional `project_id` filter (SQL
  `AND project_id = ?`); existing callers unaffected.
- `dispatcher.py _select_project`: selection scan now filters by qualifying
  kinds **and** project in SQL, so non-qualifying or other-project noise
  cannot hide a qualifying event; the existing window-consumption path then
  advances the cursor normally.

Verification: dispatcher suite green (14 tests); **full suite: 607 passed in
102.47 s** (606 baseline + 1 regression), exit 0.

**Activation state:** the running daemon (PID 421758) still executes the old
code and its dispatcher remains stalled for `proj-ac8d82639215`. Loading the
fix and resuming acceptance requires one more runtime restart — **pending
operator approval** (hard constraint: no unapproved runtime restarts). The
restart is expected to self-heal the stall: the fixed selection finds event
44, the cursor consumes the noise prefix window-by-window, and the
decomposition batch proceeds. Fresh consistent backup taken before the
restart request:
`~/.local/share/agent-bridge-backups/pre-dispatcher-fix-20261214T150236/`
(integrity ok, v4; 9 jobs, 4 tasks, 44 events, 2 decisions).

### F.12 Telemetry and resource observations (partial — pre-restart snapshot)

Manager (local model `thor2/qwen4-35b-a3b` via llama-swap :8080):

- Invocations: 2 successful (batch 1 redelivered, batch 2); 2 failed
  pre-hardening (300 s settle timeouts; batches redelivered, no duplicate
  decisions — `manager_decisions` has exactly 2 rows).
- Triggers: `task.review_requested` (batch 1), `task.integration_pending`
  (batch 2) — each invocation attributable to one batch row
  (`manager_batches`, deterministic ids, acked).
- Duration: batch 1 redelivery settled within one poll cycle after the
  manager restart (~4 min wall including the 300 s failed in-flight invoke
  it displaced); batch 2 within ~5 min of its event. Exact per-invocation
  durations are not exported by the adapter — reported from journal/DB
  timestamps, not fabricated.
- Token usage: manager input/output tokens are **not** exported by the
  adapter/metrics (honesty policy: not reported as zero); worker tokens are
  tracked (`bridge_metrics worker.*`).
- External invocation count: **0** (`cost_status` usage empty; external
  inference disabled).
- Escalations/rejections/rework: 0 escalations, 0 changes_requested.

Resources (thor128, integrated GPU):

- Baseline (pre-manager-inference): 66 GiB RAM available, swap 102 MiB,
  :8080 qwen4 unloaded.
- Post-first-inference: :8080 model **loaded** (llama-swap backend pid 423216,
  20.0 GiB RSS, ctx 524288); Worker A :8083 instance 17.3 GiB (was 13.2);
  MemAvailable 3.4 GiB; swap 145 MiB (no thrash); no OOM; all services
  healthy.
- ~75 GiB of "used" memory is not attributable to process RSS or standard
  kernel categories — consistent with this platform's known GPU-driver
  memory accounting behavior (nvidia-smi reports N/A; carried limitation).
  Reported as an observation, not attributed beyond the evidence.
- Risk note for the operator: MemAvailable headroom is now thin while both
  inference instances are resident; the :8080 instance is TTL-evicted when
  idle (lazy), which reclaims it. No topology change made; no saturation
  tests run; no throughput claims.

### F.13 Remaining work (gated on the dispatcher-fix restart approval)

1. Approved runtime restart (loads the F.11 fix; self-heals the stall).
2. Complete F.6: manager decomposition batch → two file tasks → both workers
   execute → review batch → record-only integration recommendations →
   operator-visible completion boundary.
3. F.7 demonstrations (idle non-invocation is already evidenced; invalid-output
   and failure-isolation paths are covered hermetically —
   `test_invoke_error_leaves_batch_for_redelivery`,
   `test_adapter_unavailable_leaves_batch_unacked`, DecisionApplier
   validation tests — live evidence limited to what production-path testing
   can show safely).
4. F.8 final telemetry capture (post-restart) and resource comparison.
 5. Optional follow-ups (operator decision, next restart window): set
    `manager.directory` to an isolated workspace; consider a decision-only
    `system_prompt`; DD-2 verification enforcement (4F.4, mandatory before any
    autonomous integration).

*(Superseded by the operator's memory-optimization amendment and
dispatcher-fix activation authorization; executed as F.14–F.17 below.)*

### F.14 Inference memory optimization (operator-authorized amendment)

The operator authorized reducing local inference memory consumption to
preserve headroom for real engineering work (Rust/WASM builds, browser
tests, multiple agents). Priorities: correctness/stability > headroom >
local privacy > retaining both workers > throughput.

**Inspection findings (before changes):**

- Manager backend: llama-swap :8080 → dynamic backend (:5807),
  `qwen4-35b-a3b` at `--ctx-size 524288 --parallel 2` (macro `${base2}`),
  `globalTTL: 3600`, `on_startup.preload: qwen4-35b-a3b`.
- Worker A: dedicated `qwen4-worker-a-inference.service` on :8083, same
  model at `--ctx-size 524288 --parallel 2`.
- llama.cpp slot semantics confirmed empirically: `--ctx-size` is the
  **total** context divided across `--parallel` slots (old :8083 backend
  reported `n_ctx = 262144` = 524288/2). KV cache is allocated for the
  total context regardless of slot count.
- OpenCode declarations were stale: manager declared ctx 524288 (matched
  backend); Worker A declared 262144 while its backend ran 524288.
- Primary session inference is **not** on :8080/:8083 (provider `thor2` →
  :8082 SSH tunnel), so manager/Worker A context changes do not affect the
  primary session.
- **RSS materially underestimates unified-GPU memory on this platform:**
  the evicted manager backend showed 20.0 GiB RSS but its disappearance
  freed ~58 GiB of "used" memory (MemAvailable 3.4 → 61 GiB, measured).

**Changes applied (all backed up first to
`~/.local/share/agent-bridge-backups/config-pre-memory-opt-20261214T152632/`):**

| File | Change |
| --- | --- |
| `/etc/llama-swap/config.yaml` | `qwen4-35b-a3b`: `${base2}`→`${base}` (parallel 2→1), `--ctx-size 524288`→`32768`; quantization, KV precision (default f16), batch/ubatch, MTP spec, mmproj, TTL, preload untouched; no other model modified; `llama-swap -validate` passed (8 models, 0 peers) |
| `qwen4-worker-a-inference.service` | `--parallel 2`→`1`, `--ctx-size 524288`→`131072`; everything else untouched |
| manager `opencode.json` | model limit context 524288→**32768**, output 32768→**8192** (decision JSON needs ~1–3K tokens; 8192 output leaves ~24K for prompt+generation within the reduced ctx); permission set → `{"*": "deny"}` (F.15) |
| Worker A `opencode.json` | model limit context 262144→**131072** (matches new backend); output 32768 kept; worker tool permissions unchanged |
| `config/workers.yaml` | manager `directory` + decision-only `system_prompt` added (F.15) |

Compaction: with declared contexts now equal to real backend limits and
manager packets ~8 KB (~2–3K tokens), auto-compaction will not engage on
manager traffic; Worker A's 131072 declaration keeps compaction buffers a
small fraction of context. Backend args verified live after restart
(`--parallel 1 --ctx-size 32768` on :5807; `--parallel 1 --ctx-size 131072`
on :8083).

**Measured memory (MemAvailable, 122 GiB host):**

| State | MemAvailable |
| --- | --- |
| Old config, both instances loaded (F.12 baseline) | **3.4 GiB** |
| Manager backend TTL-evicted (measured reclaim evidence) | 61 GiB |
| New config, both instances loaded (after changes) | **42 GiB** |
| New config, during resumed Checkpoint F workflow | 42 GiB (stable) |

**Target ≥24 GiB with both instances loaded: met (42 GiB, ~18 GiB margin).**
Improvement vs old both-loaded state: +38.6 GiB. Swap unchanged in spirit
(~1 GiB, no thrash); no OOM events. `buff/cache` ~30 GiB is reclaimable
model-weight page cache counted as available.

**Residual risk (flagged, not investigated further per instructions):**
~37 GiB of "used" memory remains unattributable to process RSS or standard
kernel categories (platform GPU-driver accounting; nvidia-smi N/A). 42 GiB
headroom satisfies the operational target but ForgeCAD-scale build spikes
(Rust/WASM + browser tests concurrent with two loaded inference instances)
should be watched; the fallback ladder (consolidate manager+Worker A, or
temporarily disable Worker A) was **not needed** and was not exercised.

Service restarts performed (all authorized): `llama.service` (system;
required — llama-swap runs without `-watch-config`), `qwen4-worker-a-inference`,
`agent-bridge-manager`, `agent-bridge-opencode-worker` (both idle, 0 jobs).
Worker B, its SSH tunnel, and the primary OpenCode were **not** touched.

### F.15 Manager containment — final configuration

Addressed the residual containment concern from F.10 in the same approved
restart window (no deferral):

1. **Isolated session workspace:** `manager.directory`
   (`/home/nmc220/.local/share/agent-bridge/manager-workspace`, mode 700)
   set in the registry; the adapter creates every manager session with
   `directory=<workspace>` instead of the daemon cwd (production checkout).
   Verified live: journal shows
   `POST /session?directory=%2Fhome%2Fnmc220%2F.local%2Fshare%2Fagent-bridge%2Fmanager-workspace` → 200.
2. **Decision-only system prompt:** `manager.system_prompt` (1402 chars) in
   the registry — the adapter prepends it to every packet. It instructs the
   model to decide solely from packet content, use no tools, and reply with
   exactly one JSON object matching the template. The structured decision
   protocol (`parse_decision`, `ManagerDecision` schema) is unchanged.
3. **Tool restrictions:** manager `opencode.json` permission is now
   `{"*": "deny"}` — every tool (including read/glob/grep/list filesystem
   inspection, bash, edit, task delegation, web, skill, MCP) is denied. The
   manager server has no MCP section (no MCP tools, no recursive delegation).
   Verified via the server's own `/config` endpoint after restart:
   `permission: {"*": "deny"}`, no `mcp` key, model limit 32768/8192.
4. **Live behavioral evidence:** the resumed batch-3/batch-4 sessions
   (e.g. `ses_d89bd15c3ffe3krkzgXxMMUmcK`) contain exactly 2 messages
   (packet + reply); the assistant message parts are
   `step-start, reasoning, text, step-finish` — **zero tool invocations**.
5. **Honest scope statement:** these are **application-level** restrictions
   (OpenCode permission gate + prompt contract). The manager process runs as
   the same user; the isolated directory is **not** an OS sandbox. OS-level
   isolation (dedicated user/container) remains a possible future hardening
   step, not implemented here.

### F.16 Dispatcher fix activation and stalled-workflow recovery

Preconditions re-verified before the single authorized runtime restart:
integrity ok (v4); 0 non-terminal jobs; 0 open batches; no active manager
invocation; manager endpoint healthy; both real workers healthy; all
inference/OpenCode services active; pre-restart DB backup verified identical
to live state (`pre-dispatcher-fix-20261214T150236`: 9 jobs, 4 tasks, 44
events, 2 decisions); regression results valid for the activated code
(full suite 607 passed on the identical tree; manager-targeted suites
re-run green after activation: 50 passed).

**One runtime restart** (old PID 421758 → new **PID 450424**, 15:33:07):
new PID confirmed by systemd MainPID + lease (`450424 daemon`); exactly one
runtime process; health `ready: true`; journal shows exactly one
`engineering manager dispatcher started (poll 5.0s, 7 event kinds)`;
historical state preserved (tasks/events/decisions intact); primary MCP
connectivity intact (worker_list/bridge_metrics/cost_status served); both
real workers available (`thor128-opencode-qwen4`,
`thor128-opencode-qwen4-b`); external inference disabled (cost_status:
`external_inference_enabled: false`, automatic off, budget 0, usage {});
autonomous integration remains off (project metadata
`{"orchestration_mode": "hierarchical"}` only).

**Recovery of the stalled workflow (proj-ac8d82639215):**

- Within **7 seconds** of dispatcher start, the fixed selection found the
  previously stalled qualifying event 44 (`task.review_requested`,
  `task-c76839fab3af`) — cursor advanced **20 → 48**.
- Batch 3 (`batch-2db71ed72db5d7f07535b228`, range 44..44): valid structured
  decision — approve verdict with grounded findings ("Worker produced …";
  "The phase2b objective-recording micro-task completed as expected with a
  single note file; approve and merge") + record-only `merged` integration
  directive (`int-0f69c10be593`, `decided_by: manager`,
  `merged_commit`/`worker_commit` NULL). Task transitioned to COMPLETED
  (event 48) at the decision boundary.
- Batch 4 (`batch-2865c1b9b3dd9e8295bf05ba`, range 47..47, triggered by
  `task.integration_pending`): second valid decision (approve + merged
  directive). **Behavioral observation:** the model re-approved and
  re-merged a task that batch 3 had already completed record-only; the
  runtime applied it **idempotently** (no duplicate integration row, no task
  duplication, decision recorded once per batch). Not a defect; noted for
  prompt/model tuning during real engineering work.
- No duplication: decisions 2 → 4 (one per batch); tasks still exactly 4
  (no new tasks); repo `main` untouched (`90c9e00`, clean tree); record-only
  semantics preserved (autonomous integration off).
- Manager restrictions respected live: sessions ran in the isolated
  workspace; zero tool invocations (F.15 item 4).
- Operator-visible boundary reached: acceptance project fully processed,
  all tasks terminal (2 COMPLETED, 2 CANCELLED-by-operator), 0 non-terminal
  jobs, 0 open batches.

Telemetry (`bridge_metrics` post-recovery): `manager.invocations: 4`
(2 pre-fix + 2 resumed), `tasks.completed: 2`, `tasks.integrated: 2`
(record-only), `events.total: 50`, worker attempts 5, worker tokens
745 673 in / 78 550 out. Manager invocation durations (journal timestamps):
batch 3 ≈ 24 s, batch 4 ≈ 17 s (warm model, deny-all tools). Manager token
usage is not exported by the adapter (not reported as zero). External
invocations: 0.

### F.17 Checkpoint F — final results and readiness

**Topology (final):** unchanged from §F.1 except inference sizing —
manager: llama-swap :8080 `qwen4-35b-a3b` @ ctx 32768/1 slot (lazy, TTL
3600, preload on service start); Worker A: dedicated :8083 @ ctx
131072/1 slot; Worker B: thor128-2 via tunnel (untouched); primary session:
:8082 tunnel (untouched); runtime PID 450424; manager OpenCode :4100 with
deny-all containment.

**Acceptance results:**

| Requirement | Result |
| --- | --- |
| Dispatcher fix activated | yes — one approved restart; stall cleared (cursor 20→48 in <7 s) |
| Stalled event processed | yes — event 44 → batch 3 → valid decision |
| Manager decision quality | valid structured JSON, grounded findings, correct record-only integration handling |
| No duplication | yes — idempotent batch-4 re-directive; 4 tasks, 4 decisions, 2 integration rows |
| Containment effective | yes — deny-all verified via /config; live sessions zero tool calls; isolated workspace |
| Runtime ownership | yes — single process, lease `daemon`, single dispatcher |
| Worker availability | yes — both real workers available |
| External inference | disabled, automatic off, budget 0, usage 0 |
| Autonomous integration | off; record-only decisions only |
| Memory target ≥24 GiB both loaded | yes — 42 GiB measured |
| Regressions | full suite 607 passed (identical tree); manager-targeted 50 passed post-activation |

**Remaining limitations / risks:**

- ~37 GiB "used" memory unattributable to process RSS/kernel categories
  (platform GPU accounting; not investigated per instruction). Headroom
  adequate for the acceptance workload; watch ForgeCAD-scale builds.
- Manager redundancy (batch-4 re-merge) — idempotent, but indicates prompt
  tuning opportunity for real workloads.
- Manager token usage not exported by the adapter.
- `globalTTL: 3600` keeps the manager model resident up to 1 h after last
  use (eviction reclaim measured working: ~58 GiB freed); `llama.service`
  lacks `-watch-config` (config changes need a restart) — optional
  operational follow-up.
- DD-2 verification-enforcement gap **resolved and activated** (Phase
  4F.4): fail-closed executor precheck + evidence-bound landing gate, 12
  regression tests, full suite 619 passed; activated in production via the
  operator-approved restart of 2026-12-14 (PID 498500 — see §"DD-2
  activation" and `docs/phase-4f4-results.md` §5).
- Containment is application-level, not OS-level (F.15 item 5).

**Rollback (updated):** restore the five backed-up config files from
`config-pre-memory-opt-20261214T152632/` (llama-swap config, Worker A unit,
both opencode.json, workers.yaml), restart `llama.service`,
`qwen4-worker-a-inference`, `agent-bridge-manager`,
`agent-bridge-opencode-worker`, then `agent-bridge-runtime`. DB rollback
points: `pre-dispatcher-fix-20261214T150236`,
`pre-manager-activation-20261214T134228`.

**Checkpoint G readiness:** the deployed runtime is activated, hardened,
memory-optimized, and validated end-to-end on the production path. Ready
for the minimal deployment-readiness review at operator approval; planned
sequence: Checkpoint G review → DD-2 fail-closed integration verification
(4F.4, targeted regressions) → real ForgeCAD/SolidCraft engineering work
through the manager. No further synthetic projects.

**Update (2026-12-14):** both steps executed — Checkpoint G passed (§ below)
and DD-2 is resolved in code + tests (`docs/phase-4f4-results.md`).

## Checkpoint G — Deployment acceptance

**Result: PASSED** (2026-12-14, minimal deployment-readiness review; all
checks deterministic and read-only except the recorded restart history —
no workloads repeated beyond the recorded F.6–F.17 acceptance evidence).

### Runtime and orchestration

| Check | Result | Evidence |
| --- | --- | --- |
| Persistent runtime healthy | ✅ | PID 450424 (`agent-bridge-runtime`, systemd user); lease ownership `daemon`; health `ready: true` |
| Single runtime process; no duplicate dispatcher | ✅ | one process; journal shows exactly one `engineering manager dispatcher started` line (post-F.16 restart) |
| Primary-session MCP connectivity | ✅ | `worker_list`, `bridge_metrics`, `cost_status` served through the bridge (daemon authoritative) |
| Manager containment | ✅ | :4100 healthy; opencode permission `{"*": "deny"}` (no tool use, filesystem tools denied); no MCP servers; model limits context 32768 / output 8192; isolated workspace `~/.local/share/agent-bridge/manager-workspace` (mode 700); decision-only system prompt |
| Manager inference | ✅ | llama-swap :5807 loaded, `--parallel 1 --ctx-size 32768` (PID 449661) |
| Worker A | ✅ | `thor128-opencode-qwen4` available; dedicated :8083 `--parallel 1 --ctx-size 131072` (PID 449808) |
| Worker B | ✅ | `thor128-opencode-qwen4-b` available; supervised tunnel active (untouched); :8082/v1/models responds |
| Offline/out-of-scope workers | ✅ (as expected) | `thor128-2-qwen4`, `orin-1-qwen4`, `orin-2-qwen4`, mock adapter: unavailable |
| Cost policy | ✅ | external inference disabled; automatic external inference off; budget 0/period; usage `{}` |
| Autonomous integration | ✅ off | only project metadata `{"orchestration_mode": "hierarchical"}`; `autonomous_integration` unset (default off) everywhere |

### Persistence, history, and resources

| Check | Result | Evidence |
| --- | --- | --- |
| DB integrity / schema | ✅ | `PRAGMA integrity_check` ok; user_version 4 |
| Historical records preserved | ✅ | jobs=9, tasks=4, events=50, decisions=4, integrations=2 (Checkpoint E/F history intact); 0 non-terminal jobs; 0 open batches; 0 open escalations |
| Backups available | ✅ | 5 directories under `~/.local/share/agent-bridge-backups/` (pre-migration, pre-manager-activation, pre-dispatcher-fix, config-pre-memory-opt, 20261214T103852) |
| Memory headroom | ✅ | **MemAvailable 42 GiB** with both local inference instances loaded (≥24 GiB target met; old configuration measured 3.4 GiB) |
| Swap / OOM | ✅ | swap 93 MiB / 2.0 GiB; 0 OOM-killer events; PSI unavailable on this kernel (noted) |

### Acceptance evidence used (not repeated)

Checkpoint E (single-worker execution + review + record-only integration on
a disposable repo) and Checkpoint F (bounded live hierarchical acceptance:
real manager decomposition/review via :4100, two-worker exercise,
event-driven behavior, failure isolation, telemetry) stand as the live
acceptance record (F.6–F.17). The dispatcher stall discovered during F was
fixed with a TDD regression test and activated (F.11/F.16); the stalled
workflow was recovered without duplication (F.16–F.17).

### Carried conditions (not blockers)

- DD-2 fail-closed verification **activated** in production via the
  operator-approved restart of 2026-12-14 (record above); autonomous
  integration remains off and requires separate operator authorization.
- Manual integration remains the default; autonomous integration requires
  separate operator authorization and the activated fix.
- ~37 GiB platform-attributed memory usage unexplained (integrated GPU
  accounting); headroom adequate — watch ForgeCAD-scale builds.
- Deferred improvement candidates recorded in `docs/phase-4f4-results.md`
  §6 (evaluate during real engineering work only).

### DD-2 activation — operator-approved controlled restart (2026-12-14 ~18:08 EST)

The operator explicitly authorized one controlled restart of
`agent-bridge-runtime` to activate the Phase 4F.4 fail-closed integration
verification fix and corrected integration metrics. Executed per the
runbook in `docs/phase-4f4-results.md` §5.

**Pre-restart checks (all pass):**

- Zero non-terminal jobs (9 jobs: 6 COMPLETED, 2 FAILED, 1 CANCELLED);
  zero open batches (4/4 acked); zero open integration requests (2 rows,
  both terminal record-only `merged`); zero escalations.
- DB `PRAGMA integrity_check` ok, user_version 4.
- Manager :4100 health 200 (authenticated); Worker A :4098 health 200;
  Worker B :4099 health 200; MCP `worker_list`: both real workers
  `available/ready`, 0 active jobs.
- Deployed source matches the implementation that passed all 619 tests:
  newest src/test mtime 16:15 local (before the 17:55 test run); no source
  changes since; fix symbols present in `src/agent_bridge/integration.py`
  and `src/agent_bridge/manager/metrics.py`; runtime ExecStart resolves to
  the repo venv (editable install → repo `src/agent_bridge`).

**Backup:** fresh consistent SQLite backup via the backup API at
`~/.local/share/agent-bridge-backups/pre-dd2-activation-20261214T230741/agent_bridge.db`
(266,240 bytes; integrity ok; counts match live: jobs 9, tasks 4, events
50, integrations 2, decisions 4, batches 4).

**Restart:** `systemctl --user restart agent-bridge-runtime` — old PID
450424 stopped 18:07:54; new PID **498500** started 18:07:55.

**Post-restart verification (all pass):**

- Startup clean: transport + daemon listening on 4310; `runtime ready`
  with all-zero recovery (reconciled/recovered/dispatched/reattached/
  collected/pending/tasks_repaired = 0); **exactly one** `engineering
  manager dispatcher started (poll 5.0s, 7 event kinds)` line; integration
  loop started (poll 2.0s); zero error-level journal entries.
- Exclusive daemon ownership: lease file `role=daemon`, `pid=498500`,
  heartbeat active, TTL 60 s.
- Primary OpenCode MCP connectivity: `bridge_metrics`, `worker_list`,
  `cost_status` served through the new runtime.
- Both real workers available (`thor128-opencode-qwen4`,
  `thor128-opencode-qwen4-b`), 0 active jobs; Orins/mock unavailable as
  expected.
- Manager containment preserved: `permission: {"*": "deny"}`, no MCP
  servers, model `thor2/qwen4-35b-a3b`; manager/worker server processes
  untouched (original start times).
- Reduced inference contexts preserved: llama-swap `qwen4-35b-a3b` entry
  `${base}` (parallel 1) + `--ctx-size 32768`; Worker A :8083 live process
  `--parallel 1 --ctx-size 131072`. The manager inference instance is
  TTL-evicted (idle > 1 h, expected `globalTTL: 3600` behavior) and will
  lazy-load with the configured arguments on the next manager invocation.
- DB history preserved: jobs 9, tasks 4, events 50, integrations 2,
  decisions 4, batches 4; integrity ok; manager cursor unchanged at 48.
- Autonomous integration disabled (project metadata unchanged); external
  inference disabled, automatic external inference off, external budget 0
  (`cost_status`); usage `{}`.
- No unexpected activity: 0 non-terminal jobs, 0 open batches, 0 open
  integrations; `manager.invocations` still 4.

**Corrected implementation confirmed live in the running runtime:**
`bridge_metrics` now reports `tasks.integrated: 0` where the pre-restart
runtime reported `2` against the **same** database — the landed-only
filter (record-only decisions excluded) is executing in the new process.
Combined with the new PID importing the repo source tree (unchanged since
the 619-test run), the activated runtime is running the corrected
implementation.

**Status: DD-2 activated.** Fail-closed integration verification and
corrected integration metrics are now live in production. Autonomous
integration remains disabled; enabling it requires separate operator
authorization. Rollback point: restore code from git working tree
(pre-fix content) or DB from `pre-dd2-activation-20261214T230741/`, then
restart the runtime.

## Known limitations (carried)

- Local duration/rework metrics untracked (4F.1 §15, principle 12 partial).
- `task_integrate` is synchronous; the daemon's 2 s integration loop is the
  production path (4F.2 §7).
- llama-swap TTL behavior during long manager bursts unverified (4F.1 R3).
- `llamacpp:prompt_tokens_total` excludes cached tokens, so repeated identical
  prompts under-count (Checkpoint C §C.5).
- GPU utilization is not reliably reportable on this integrated-GPU platform
  (Checkpoint C §C.5); inference endpoint counters are the activity evidence.

## Production Database-Path Correction (2026-12-15)

The first isolated-worktree activation incorrectly relied on the runtime's
relative default `data/agent_bridge.db`. It initialized an empty schema-v4
database under the deployment worktree. The original production database was
not overwritten or migrated and remains at:

```
/home/nmc220/code/DistributedAgentBridge/data/agent_bridge.db
```

The runtime unit now passes that path explicitly, independent of its working
directory:

```
ExecStart=/home/nmc220/code/DistributedAgentBridge-deploy-e057/scripts/run-runtime.sh --db /home/nmc220/code/DistributedAgentBridge/data/agent_bridge.db
```

The deployed runtime code remains `05da0cd224510d099b13370d34af33726b78900d`.
The empty deployment database is preserved as forensic evidence.

Fresh correction backups:

- `/home/nmc220/.local/share/agent-bridge/backups/runtime-db-correction-20261215-165222/production-database.sqlite3`
- `/home/nmc220/.local/share/agent-bridge/backups/runtime-db-correction-20261215-165222/empty-deployment-database.sqlite3`
- `/home/nmc220/.local/share/agent-bridge/backups/runtime-db-correction-20261215-165222/runtime.service.before`

Before restart, the production database passed `PRAGMA integrity_check`, was
schema v4, and contained 2 projects, 6 tasks, 17 jobs, 266 events, 2
integrations, 4 manager batches, and 4 manager decisions. Runtime startup
reported `reconciled=0`, `recovered=0`, `dispatched=0`, and
`tasks_repaired=0`. The manager dispatcher and integration loop initialized
without retrying preserved ForgeCAD assignments or dispatching READY tasks.

The deployment validation command is:

```
.venv/bin/python scripts/verify_production_deployment.py --db /home/nmc220/code/DistributedAgentBridge/data/agent_bridge.db --unit /home/nmc220/.config/systemd/user/agent-bridge-runtime.service --runtime-repo /home/nmc220/code/DistributedAgentBridge-deploy-e057 --dashboard-repo /home/nmc220/code/DistributedAgentBridge-dashboard --runtime-revision 05da0cd224510d099b13370d34af33726b78900d --dashboard-revision e0574105880f5627eb1435ec7d3e41cd42ab146a --asset-fingerprint m20c-m20d-m24a-2
```

It fails closed on a missing explicit database path, missing or empty
historical records, integrity or schema mismatch, revision mismatch, and
stale dashboard asset fingerprints.
- Full crash recovery and autonomous integration validation remain ahead
  (Phase 4F.4+); DD-2 fail-closed verification enforcement is implemented,
  regression-tested, and **activated in production** (2026-12-14, PID
  498500 — `docs/phase-4f4-results.md`). Real-model hierarchical execution
  is validated for the manager path (F.6–F.17); the ForgeCAD pilot is the
  first real workload (`docs/forgecad-handoff.md`).
