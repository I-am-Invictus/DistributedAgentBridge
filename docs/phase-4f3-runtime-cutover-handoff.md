# Phase 4F.3 — Runtime Cutover Handoff (Checkpoint D)

**Status:** COMPLETE. The cutover was executed by the operator on
2026-12-14 per this runbook (runtime PID 409133, schema v4, daemon lease).
Results are recorded in `docs/phase-4f3-deployment.md` §D.7. The runbook
below is preserved as the historical, executed procedure.

**Date prepared:** 2026-12-14
**Git checkpoint:** `74e5ae157829405b057e6d8bcef845c17cdfc901` (branch `main`)
**Working tree at preparation time:** only `config/workers.yaml` and
`docs/phase-4f3-deployment.md` modified (Checkpoint C changes + this record).

> ⚠️ **This cutover disconnects the primary OpenCode session.** That is
> expected and intentional: the persistent runtime takes over orchestration
> so engineering work no longer depends on an OpenCode session lifetime.
> Run every command below from an **independent SSH terminal** (not inside
> the primary OpenCode session). That terminal is the deployment-control
> session for the duration of Checkpoint D.

---

## 1. Current deployment state (verified 2026-12-14)

| Item | State |
|---|---|
| Primary OpenCode | `opencode-serve` user service, listening :4097 (pid was 33220) |
| Legacy MCP bridges | pids 33535 / 67304 / 67616, all children of `opencode-serve` (PPID 33220); 33535 holds the production lease |
| Production DB | `data/agent_bridge.db`, schema `user_version = 0` (pre-migration), WAL mode; 4 jobs (2 COMPLETED, 2 FAILED), 20 job_logs, 4 worktrees, **0 non-terminal jobs** |
| Lease | `data/agent_bridge.db.lease` — pid 33535, no `role` field (legacy format), `ttl_seconds: 60` |
| Port 4310 | free |
| Runtime unit | `~/.config/systemd/user/agent-bridge-runtime.service` — **loaded, inactive, enabled**; `Restart=on-failure`, `RestartSec=5`, `TimeoutStopSec=30`, `KillSignal=SIGTERM` |
| Runtime env | `~/.config/agent-bridge/runtime.env` (mode 600): `AGENT_BRIDGE_RUNTIME_TOKEN` (43-char, generated 2026-12-14, never printed or committed), `AGENT_BRIDGE_RUNTIME_HOST=127.0.0.1`, `AGENT_BRIDGE_RUNTIME_PORT=4310` |
| Unit env files | `runtime.env` **and** `bridge.env` (worker credentials; the registry's `username_env`/`password_env` names resolve from the daemon process environment) — confirmed via `systemctl --user show agent-bridge-runtime -p EnvironmentFiles` |
| User lingering | `Linger=yes` (already enabled; user services survive SSH logout and start at boot) |
| Worker infra (must stay running) | `agent-bridge-opencode-worker` (:4098), `agent-bridge-opencode-worker2` (:4099), `qwen4-tunnel` (:8082 → thor128-2), `qwen4-worker-a-inference` (:8083) — all enabled, all healthy as of Checkpoint C |
| Backup (Checkpoint B) | `/home/nmc220/.local/share/agent-bridge-backups/20261214T103852/` — 19 files, `MANIFEST.sha256` verified OK; DB snapshot mode 0400; env mode 0600 |
| Registry | `config/workers.yaml`: Worker A `thor128-opencode-qwen4` (opencode adapter, :4098, group `qwen4-thor128-dedicated`, cap 1); Worker B `thor128-opencode-qwen4-b` (opencode adapter, :4099, group `qwen4-thor128-2`, cap 1); mock workers disabled; **no manager section** (manager stays off through Checkpoint D) |

## 2. What was already verified (evidence behind this runbook)

All runtime behavior below was tested on a **disposable copy** of the
production database (never the production DB itself), using the real
`agent-bridge-runtime` binary:

1. **Migration v0 → v4** via the runtime daemon: `PRAGMA integrity_check` ok;
   all history preserved row-identical (4 jobs incl. id/state/task/repo/worker,
   20 job_logs / 1370 message bytes, 4 worktrees across all v0 columns).
2. **Replay-safe:** restarting the daemon on the migrated DB is a no-op
   (version stays 4, zero migration log lines, clean start).
3. **Store stack opens the migrated DB:** JobStore (schema_version 4),
   TaskStore, ManagerStore, MetricsStore (14 metric keys).
4. **Auth enforced:** unauthenticated `GET /health` → HTTP 401.
5. **Competing runtime refused:** a second daemon against a DB owned by a live
   peer exits 1 with `runtime ownership conflict: live runtime peer (pid …)`.
6. **Graceful shutdown:** SIGTERM → exit 0, `runtime stopping: ceasing to
   accept operations`, lease file released.
7. **Stale-lease takeover (the cutover scenario):** a legacy-format lease
   (no `heartbeat_at`, no `role`, no `lease_id`) held by a **dead** pid is
   taken over on daemon start; the lease is rewritten with the new pid,
   `role: daemon`, a `lease_id`, and a heartbeat.

Ownership rules (decision D3, `src/agent_bridge/service.py`): dead owner pid →
take over; live owner with fresh heartbeat → conflict/read-only; live owner
with stale heartbeat (> TTL) → take over. The legacy lease (pid 33535, no
heartbeat field) is only ever taken over via the dead-pid rule — which is
exactly what happens after step 2 below kills the legacy bridges.

## 3. Invariants during the cutover

- **Do NOT touch** the worker OpenCode services, the inference backends
  (:8083, tunnel :8082), or `qwen4-tunnel`. They keep running throughout.
- **Do NOT restart the primary OpenCode** with the current (legacy) MCP
  registration while the runtime is live. After this cutover OpenCode stays
  **stopped** until Checkpoint E replaces the registration with daemon mode
  (separate approval). If it is started early, its spawned bridge sees the
  live `daemon` lease and serves read-only — safe but pointless.
- **Do NOT delete the lease file by hand** while its owner may be alive.
  Either it is released gracefully (file removed) or the runtime takes it
  over via the dead-pid rule. Never restore a lease file on rollback.
- **Do NOT run a second runtime against the production DB.** The ownership
  conflict refusal (verified above) is the protection; treat any
  `runtime ownership conflict` message as a hard stop.
- No git commits, no pushes, no `git stash` during the cutover.
- No credentials are printed by any command below. The runtime token lives
  only in `~/.config/agent-bridge/runtime.env` (mode 600).

## 4. Cutover procedure (independent SSH terminal)

Run from the repository root:

```bash
cd /home/nmc220/code/DistributedAgentBridge
```

### Step 0 — Final pre-conditions (all must pass before proceeding)

```bash
# 0a. No active engineering jobs (expect: non-terminal: 0)
.venv/bin/python -c "import sqlite3; c=sqlite3.connect('file:data/agent_bridge.db?mode=ro', uri=True); print('non-terminal:', c.execute(\"SELECT COUNT(*) FROM jobs WHERE state IN ('QUEUED','ASSIGNED','RUNNING','CANCEL_REQUESTED')\").fetchone()[0])"

# 0b. Runtime port free (expect: 'port 4310 free')
ss -tln | grep ':4310 ' || echo "port 4310 free"

# 0c. Runtime unit loaded but NOT started (expect: 'inactive')
systemctl --user is-active agent-bridge-runtime

# 0d. Checkpoint B backup intact (expect: 'backup-manifest-ok')
(cd /home/nmc220/.local/share/agent-bridge-backups/20261214T103852 && sha256sum -c MANIFEST.sha256 --quiet && echo backup-manifest-ok)

# 0e. Worker infrastructure still healthy (each expect: 'active')
for u in agent-bridge-opencode-worker agent-bridge-opencode-worker2 qwen4-tunnel qwen4-worker-a-inference; do printf "%-36s " "$u"; systemctl --user is-active "$u"; done
```

**If 0a is nonzero:** stop. Wait for active jobs to finish, then re-run.
**If 0b/0c/0d/0e fail:** stop and diagnose before proceeding; do not improvise.

### Step 1 — Re-confirm zero active jobs immediately before the stop

Repeat command 0a. Abort if nonzero (the stop is irreversible for the
OpenCode session; it is not destructive to jobs, but confirm anyway).

### Step 2 — Stop the primary OpenCode service

```bash
systemctl --user stop opencode-serve
sleep 3
```

Expected: no output on success. The primary OpenCode session (the one you
were talking to the deployment agent through) disconnects. **This is
expected.** Continue in this independent terminal.

### Step 3 — Confirm every legacy bridge process exited

```bash
pgrep -af "bin/agent-bridge" || echo "no bridge processes"
```

Expected: `no bridge processes`. The systemd user service stop terminates
the whole `opencode-serve` cgroup, which includes the MCP-spawned bridges.

**If any `agent-bridge` process remains** (legacy MCP children that survived
the parent): terminate them gracefully and re-check — this removes a process
that should already be gone, it does not fight a live owner:

```bash
pkill -TERM -f "bin/agent-bridge"; sleep 5
pgrep -af "bin/agent-bridge" || echo "no bridge processes"
```

Only if SIGTERM fails after 10 seconds, escalate to `pkill -KILL` for those
specific pids and note it in the cutover log. Do NOT proceed past this step
with any bridge process alive.

### Step 4 — Confirm the lease is released or safely stale

```bash
ls -la data/agent_bridge.db.lease 2>/dev/null || echo "lease file absent (released)"
.venv/bin/python - <<'EOF'
import json, os, datetime
p = "data/agent_bridge.db.lease"
if not os.path.exists(p):
    print("lease released")
else:
    d = json.load(open(p))
    alive = True
    try: os.kill(int(d["pid"]), 0)
    except ProcessLookupError: alive = False
    hb = d.get("heartbeat_at")
    age = None
    if hb:
        stamp = datetime.datetime.fromisoformat(hb)
        if stamp.tzinfo is None: stamp = stamp.replace(tzinfo=datetime.timezone.utc)
        age = (datetime.datetime.now(datetime.timezone.utc) - stamp).total_seconds()
    print(f"lease pid={d.get('pid')} owner_alive={alive} heartbeat_age={age}")
    print("runtime will take over when: owner dead, OR heartbeat older than ttl_seconds =", d.get("ttl_seconds"))
EOF
```

Expected outcomes (either is fine):
- `lease file absent (released)` — graceful shutdown removed it; or
- a lease whose `owner_alive=False` — the runtime takes it over on start
  (verified: dead-pid takeover rewrites the lease with `role: daemon`).

**Never `rm` the lease file yourself** while `owner_alive=True`. If the owner
is alive and the heartbeat is fresh, go back to Step 3 and find the process.

### Step 5 — Confirm no process writes the production DB

```bash
fuser data/agent_bridge.db 2>&1 || echo "no process holds the database"
```

Expected: `no process holds the database` (fuser exits nonzero with no
output when nothing holds the file). If a pid appears, identify it
(`ps -o pid,ppid,cmd -p <pid>`) and return to Step 3.

### Step 6 — Take a final consistent pre-migration snapshot

The Checkpoint B backup is preserved untouched. This snapshot captures the
exact pre-cutover state (it should be identical to the B backup's DB unless
jobs changed since — the counts below confirm).

```bash
TS2=$(date +%Y%m%dT%H%M%S)
BK2="/home/nmc220/.local/share/agent-bridge-backups/pre-migration-$TS2"
install -m 700 -d "$BK2"
.venv/bin/python - "$BK2" <<'EOF'
import sqlite3, sys
bk = sys.argv[1]
src = sqlite3.connect("file:data/agent_bridge.db?mode=ro", uri=True)
dst = sqlite3.connect(f"{bk}/agent_bridge.db")
src.backup(dst); dst.close(); src.close()
print("pre-migration snapshot written to:", bk)
EOF
chmod 400 "$BK2/agent_bridge.db"
.venv/bin/python - "$BK2" <<'EOF'
import sqlite3, sys
c = sqlite3.connect(f"file:{sys.argv[1]}/agent_bridge.db?mode=ro", uri=True)
print("integrity:", c.execute("PRAGMA integrity_check").fetchone()[0])
print("user_version:", c.execute("PRAGMA user_version").fetchone()[0], "(expect 0)")
print("counts (jobs,logs,worktrees):", c.execute("SELECT (SELECT COUNT(*) FROM jobs),(SELECT COUNT(*) FROM job_logs),(SELECT COUNT(*) FROM worktrees)").fetchone(), "(expect (4, 20, 4))")
c.close()
EOF
echo "SNAPSHOT_DIR=$BK2"   # note this path; the rollback below uses it
```

Expected: `integrity: ok`, `user_version: 0`, `counts ... (4, 20, 4)`.
**Write down `SNAPSHOT_DIR`** — it is the rollback source if the migration
must be reverted.

### Step 7 — Start the persistent runtime

```bash
systemctl --user start agent-bridge-runtime
sleep 3
systemctl --user status agent-bridge-runtime --no-pager | head -8
```

Expected: `Active: active (running)`, main pid shown, no error lines.
If it shows `failed`, jump to §5 (Failure handling) — do not retry blindly.

### Step 8 — Health and readiness

```bash
scripts/runtime-health.sh
```

Expected:

```
health:  {"status":"ok","protocol_version":1,"runtime":"agent-bridge-runtime","version":"0.1.0","pid":<pid>,"ready":true,"uptime_seconds":<n>}
ready:   yes
```

### Step 9 — Migration, ownership, binding, and registry verification

```bash
# 9a. Database migrated and history intact (expect: 4, ok, (4, 20, 4))
.venv/bin/python - <<'EOF'
import sqlite3
c = sqlite3.connect("file:data/agent_bridge.db?mode=ro", uri=True)
print("user_version:", c.execute("PRAGMA user_version").fetchone()[0], "(expect 4)")
print("integrity:", c.execute("PRAGMA integrity_check").fetchone()[0])
print("counts (jobs,logs,worktrees):", c.execute("SELECT (SELECT COUNT(*) FROM jobs),(SELECT COUNT(*) FROM job_logs),(SELECT COUNT(*) FROM worktrees)").fetchone(), "(expect (4, 20, 4))")
c.close()
EOF

# 9b. Ownership lease now held by the runtime daemon (expect: role daemon)
.venv/bin/python - <<'EOF'
import json
d = json.load(open("data/agent_bridge.db.lease"))
print("lease: pid =", d.get("pid"), "| role =", d.get("role"), "(expect role = daemon)")
EOF

# 9c. Runtime listens on loopback only (expect: 127.0.0.1:4310 only)
ss -tln | grep ':4310 '

# 9d. Auth enforced (expect: 401)
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:4310/health

# 9e. Registry loaded: worker_list RPC returns both configured workers
bash -c 'set -a; . ~/.config/agent-bridge/runtime.env; set +a;
curl -s -H "Authorization: Bearer $AGENT_BRIDGE_RUNTIME_TOKEN" -H "Content-Type: application/json" \
  -d "{\"protocol_version\":1,\"op\":\"worker_list\",\"params\":{}}" \
  http://127.0.0.1:4310/v1/rpc' | .venv/bin/python -m json.tool | head -50
```

Expected for 9e: `"ok": true` and a result listing the two configured
workers `thor128-opencode-qwen4` and `thor128-opencode-qwen4-b` (mock
workers excluded/disabled).

### Step 10 — Confirm invariants after the cutover

```bash
# Worker infrastructure untouched (each expect: 'active')
for u in agent-bridge-opencode-worker agent-bridge-opencode-worker2 qwen4-tunnel qwen4-worker-a-inference; do printf "%-36s " "$u"; systemctl --user is-active "$u"; done

# Primary OpenCode still stopped (expect: 'inactive') — it must stay stopped
# until Checkpoint E replaces its MCP registration with daemon mode.
systemctl --user is-active opencode-serve

# No legacy bridge processes respawned (expect: 'no bridge processes')
pgrep -af "bin/agent-bridge" || echo "no bridge processes"
```

**Checkpoint D is complete when Steps 8–10 all show the expected values.**
Record the results (and the `SNAPSHOT_DIR` path) in
`docs/phase-4f3-deployment.md`, then STOP. Do not proceed to Checkpoint E
without separate approval.

---

## 5. Failure handling

| Symptom | Diagnosis | Action |
|---|---|---|
| Step 7 unit `failed` | `journalctl --user -u agent-bridge-runtime -n 30` | Common causes: (a) `runtime ownership conflict` → a live process still owns the lease; return to Steps 3–5. (b) missing token → `runtime.env` unreadable/absent; check mode 600 and the variable name. (c) schema error → DB newer than code (should not happen); restore snapshot per §6. |
| Step 8 `ready: no` | Startup recovery still running | Wait up to 60s and re-run `scripts/runtime-health.sh`. If still not ready after 2 minutes, collect `journalctl --user -u agent-bridge-runtime -n 50` and stop. |
| Migration error in journal | DB corrupted mid-migration | Stop the runtime (`systemctl --user stop agent-bridge-runtime`), then roll back per §6. |
| `worker_list` shows workers unhealthy | Worker services or inference endpoints down | Check §4 Step 0e services and `curl` the worker endpoints directly. The runtime stays up; only dispatch would be affected. |
| Any `runtime ownership conflict` | Two runtimes against one DB | **Hard stop.** Identify the live lease owner (`ps`), do not start anything else, report. |

General rules: never retry a failed startup in a loop; never delete the
lease file while its owner may be alive; never start a second runtime
against the production DB; collect journal output before doing anything else.

## 6. Rollback

Rollback has two levels. **Level 1** (runtime problem, DB fine) does not
touch the database. **Level 2** (migration must be reverted) restores the
Step 6 snapshot.

### Level 1 — stop the runtime, leave the DB migrated

```bash
systemctl --user stop agent-bridge-runtime     # graceful; releases the lease
```

The DB stays at v4. Current code reads v4 fine (the legacy bridge and the
runtime both use the same store stack). To return to legacy-mode operation,
restart OpenCode **only after** the runtime is stopped and its lease is
released (the spawned bridge then claims the lease in legacy mode).

### Level 2 — revert the database to the pre-migration snapshot

Only if the migration failed or the DB is corrupted. Use `SNAPSHOT_DIR`
from Step 6 (or the Checkpoint B backup as a last resort).

```bash
# R1. Stop the runtime (graceful; releases the lease)
systemctl --user stop agent-bridge-runtime

# R2. Confirm nothing holds the DB (expect: no output / 'no process')
fuser data/agent_bridge.db 2>&1 || echo "no process holds the database"

# R3. Preserve the failed DB, restore the snapshot
mv data/agent_bridge.db "data/agent_bridge.db.failed-$(date +%s)"
rm -f data/agent_bridge.db-wal data/agent_bridge.db-shm
cp "$SNAPSHOT_DIR/agent_bridge.db" data/agent_bridge.db
chmod 600 data/agent_bridge.db

# R4. Verify the restored DB
.venv/bin/python - <<'EOF'
import sqlite3
c = sqlite3.connect("file:data/agent_bridge.db?mode=ro", uri=True)
print("integrity:", c.execute("PRAGMA integrity_check").fetchone()[0], "(expect ok)")
print("user_version:", c.execute("PRAGMA user_version").fetchone()[0], "(expect 0)")
print("counts:", c.execute("SELECT (SELECT COUNT(*) FROM jobs),(SELECT COUNT(*) FROM job_logs),(SELECT COUNT(*) FROM worktrees)").fetchone(), "(expect (4, 20, 4))")
c.close()
EOF

# R5. Do NOT restore any lease file. The lease is created fresh by whoever
#     claims ownership next (runtime or legacy bridge).

# R6. Disable the runtime unit so it cannot auto-start:
systemctl --user disable agent-bridge-runtime
```

Then, to return to legacy-mode operation: start OpenCode
(`systemctl --user start opencode-serve`) — its bridge claims the lease in
legacy mode. Note: if the **source code** is also being reverted to pre-4B
(a full deployment rollback), the v0 snapshot restore is mandatory; current
code tolerates v4, pre-4B code does not.

## 7. Resuming the deployment agent

- The deployment agent session ends when `opencode-serve` is stopped in
  Step 2. Its full state is in `docs/phase-4f3-deployment.md` and this
  handoff; nothing is lost.
- **Checkpoint D verification is terminal-based** (Steps 8–10 above). The
  operator can run and inspect them without any agent session.
- **Checkpoint E** (separate approval) replaces the OpenCode MCP registration
  with daemon mode and restarts `opencode-serve`. Resume the deployment agent
  *after* that restart; the agent then verifies Checkpoint E (MCP tools
  talking to the runtime) and continues.
- Until Checkpoint E, the runtime is the only orchestration path. The
  operator can inspect it at any time with:
  `scripts/runtime-health.sh`, `systemctl --user status agent-bridge-runtime`,
  and `journalctl --user -u agent-bridge-runtime -f`.

## 8. Security notes

- The runtime bearer token is generated and stored in
  `~/.config/agent-bridge/runtime.env` (mode 600). It is never printed,
  logged, committed, or included in this document. `scripts/runtime-health.sh`
  and the Step 9e RPC command read it from that file at runtime.
- Worker credentials stay in `~/.config/agent-bridge/bridge.env` (mode 600),
  loaded into the unit via `EnvironmentFile=`. No secret duplication was
  introduced.
- The runtime binds `127.0.0.1` only (verified in Step 9c); it is not
  reachable from the network.
- This document contains no credentials, tokens, or private endpoints beyond
  the loopback/localhost values already in the repository config.