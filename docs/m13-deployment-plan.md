# M13 Consolidated Deployment Plan

## Current boundary

The dashboard implementation is committed in `14dd704` plus the uncommitted
collector milestone being prepared on this branch. Production runtime code is
served from `/home/nmc220/code/DistributedAgentBridge`, not this dashboard
checkout. The running runtime, OpenCode services, and inference services have
not been restarted.

## Activation

1. Review the collector/runtime diff and run the complete test suite in both
   the dashboard checkout and the runtime checkout.
2. Back up the runtime database and registry while the runtime remains stopped
   only at the approved checkpoint:

```bash
install -m 600 /path/to/data/agent_bridge.db /path/to/backup/agent_bridge.db.$(date -u +%Y%m%dT%H%M%SZ)
install -m 600 /path/to/data/agent_bridge.db-wal /path/to/backup/agent_bridge.db-wal.$(date -u +%Y%m%dT%H%M%SZ) 2>/dev/null || true
```

3. Apply the reviewed runtime changes to `/home/nmc220/code/DistributedAgentBridge`
   using a git-native cherry-pick or equivalent reviewed copy. Do not copy the
   dashboard environment or production credentials.
4. Run the isolated runtime protocol/integration tests against a disposable DB.
5. At a safe ForgeCAD milestone, stop and restart only the runtime:

```bash
systemctl --user stop agent-bridge-runtime.service
systemctl --user start agent-bridge-runtime.service
systemctl --user status agent-bridge-runtime.service --no-pager
```

6. Verify authenticated `/health`, `job_list`, and `telemetry_snapshot`; then
   verify the dashboard capability flags and active job/session correlations.

## Interruption and recovery

`RuntimeDaemon.stop()` stops accepting RPCs, releases the lease, and shuts down
local watchers without aborting remote OpenCode sessions. Startup recovery uses
collect-or-reattach for OpenCode jobs, bounded retries for sessions temporarily
missing from `/api/session`, and legacy failure recovery only for adapters that
cannot classify a job. Therefore active OpenCode jobs are designed to survive a
restart, but the safe activation checkpoint is still after active ForgeCAD jobs
reach a review boundary because session discovery can lag and a failed recovery
can require operator review. Mock jobs do not survive a runtime restart and are
classified by the existing recovery rules.

## Rollback

```bash
systemctl --user stop agent-bridge-runtime.service
git -C /home/nmc220/code/DistributedAgentBridge revert <m13-runtime-commit>
systemctl --user start agent-bridge-runtime.service
```

Restore the database backup only if verification proves a persistence problem;
do not restore it as a routine rollback while jobs are active. The dashboard is
backward compatible and will mark the additive operations unavailable when an
older runtime is restored.

## Remote host collector

`deploy/agent-bridge-host-telemetry.service` is a disabled template. It must be
installed on thor128-2 only after separate approval, with a mode-600 token file,
private bind address, and a firewall rule allowing only thor128. No service was
installed by this milestone.

## Firewall persistence

The active iptables-nft rules accept TCP/4390 only from `192.168.0.0/24` and
drop all other sources. The host has no enabled persistence unit (`nftables`,
`iptables`, and `netfilter-persistent` are not active/installed as a managed
mechanism), so reboot persistence is an operator infrastructure blocker. Do
not enable `nftables.service` blindly because the current rules include
Docker/Tailscale-managed chains. Persist these two rules through the host's
approved firewall manager before reboot, then verify with `iptables -C` and
`iptables -L`.
