# Dashboard Runbook

## Isolated preview

From this worktree:

```bash
PYTHONPATH=src DASHBOARD_MODE=mock DASHBOARD_USERNAME=operator \
  DASHBOARD_PASSWORD=change-me DASHBOARD_PORT=4390 \
  python -m agent_bridge_dashboard.app
```

Use `http://127.0.0.1:4390`, then stop with Ctrl-C. Remote access should use
`ssh -N -L 4390:127.0.0.1:4390 user@thor128`; do not open a firewall port.

## Live read-only configuration

Copy `config/dashboard.example.env` to
`~/.config/agent-bridge/dashboard.env`, chmod 600, set a generated dashboard
password/session secret, set `DASHBOARD_MODE=live`, and provide the existing
runtime URL/token. Review the allowlist before connecting. The dashboard does
not start or own the runtime and must never be pointed at a production
database.

## User service preparation

```bash
install -m 700 -d ~/.config/agent-bridge ~/.config/systemd/user
install -m 600 config/dashboard.example.env ~/.config/agent-bridge/dashboard.env
cp deploy/agent-bridge-dashboard.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agent-bridge-dashboard.service
systemctl --user status agent-bridge-dashboard.service
```

These commands are preparation instructions only and were not executed during
development. Stop, restart, and inspect logs independently:

```bash
systemctl --user stop agent-bridge-dashboard.service
systemctl --user restart agent-bridge-dashboard.service
journalctl --user -u agent-bridge-dashboard.service -n 100 --no-pager
curl http://127.0.0.1:4390/api/health
```

## Rollback

Stop and disable only `agent-bridge-dashboard.service`, remove its unit and
private env file if desired, and use the prior dashboard build. Do not stop or
restart `agent-bridge-runtime.service`; rollback cannot affect jobs, workers,
the runtime database, or inference services.

## Live V1 installation

Use the service-preparation commands above after changing `DASHBOARD_MODE=live`
and setting `AGENT_BRIDGE_RUNTIME_TOKEN` to the existing runtime token in the
protected env file. Verify without changing the runtime:

The checked-in unit targets the current thor128 checkout at
`%h/code/DistributedAgentBridge-dashboard`. If the checkout is installed at a
different path, edit `WorkingDirectory` and `ExecStart` in the unit before
installing it.

```bash
curl -i http://127.0.0.1:4390/api/health
curl -i http://127.0.0.1:4310/health
```

The dashboard health response proves the presentation process is alive. The
runtime health response must be `200` with the token supplied only to the
dashboard process; an unauthenticated runtime response is expected to be `401`.
Then use the SSH tunnel, sign in, and confirm the header says `LIVE MODE`.
Do not enable autonomous integration or modify any runtime/worker unit as part
of dashboard installation.

## Trusted LAN access

The trusted local-network configuration uses `DASHBOARD_HOST=192.168.0.115`
and `DASHBOARD_ALLOWED_NETWORKS=192.168.0.0/24,127.0.0.0/8,::1/128` in the
mode-600 dashboard environment file. Restart only the dashboard:

```bash
systemctl --user restart agent-bridge-dashboard.service
ss -ltn '( sport = :4390 )'
curl -i http://192.168.0.115:4390/api/health
```

Use `http://thor128.local:4390` and sign in normally. The runtime remains
loopback-only on port 4310. The application rejects clients outside the listed
CIDRs before authentication. A host-firewall rule allowing TCP/4390 only from
the trusted LAN still requires privileged operator access; no public or router
rule is part of this deployment.

The currently applied firewall rules are:

```text
ACCEPT tcp -- 192.168.0.0/24 0.0.0.0/0 tcp dpt:4390
DROP   tcp -- 0.0.0.0/0     0.0.0.0/0 tcp dpt:4390
```

Persist these rules through the host's approved firewall management before a
reboot. Do not expose port 4310, worker ports, or inference endpoints.

## Runtime telemetry activation checkpoint

The checked-in runtime must be deployed to the runtime worktree, tested against
a disposable database, and restarted only after operator approval. Activation
does not change jobs, workers, OpenCode sessions, inference configuration, or
the scheduler. Verify `job_list` and `telemetry_snapshot` with an authenticated
RPC client, then verify the dashboard capability flags. Roll back by restoring
the previous runtime build and restarting only `agent-bridge-runtime.service`;
the dashboard remains compatible and marks the additive operations unavailable.

## thor128-2 collector preparation

`agent-bridge-host-telemetry.service` is a disabled template only. It binds to
loopback by default, requires `HOST_TELEMETRY_TOKEN`, reads only `/proc`,
`/sys`, disk usage, and `tegrastats`, and has no shell or inference access. Do
not install it on thor128-2 without separate approval. If approved, deploy the
wheel and unit on that host, set a mode-600 environment file, bind only to a
private management address, and allow its port from thor128 only. Configure the
runtime/dashboard remote collector URL and token through protected environment
configuration. Verify `/health`, authenticated `/v1/telemetry`, freshness, and
that unauthenticated/foreign-source requests are rejected. Roll back by
stopping/disabling only the collector unit and removing its firewall rule.

## Recovery and bounded logging

The dashboard has no durable state and can be restarted independently. A
runtime disconnect produces an incomplete/stale view or a reconnect retry; it
does not stop workers or alter jobs. `Restart=on-failure`, `TimeoutStopSec`,
`MemoryMax`, `TasksMax`, `LimitNOFILE`, and restrictive systemd sandboxing bound
failure impact. Inspect logs with `journalctl --user -u
agent-bridge-dashboard.service`; do not enable verbose request logging in a
production environment.

## Threshold guidance

The mock UI illustrates warnings. A future telemetry extension should document
measured thresholds: memory below 15%, temperature above 80C, telemetry stale
after 30s, and repeated job failures over a bounded window. Warnings must be
informational and must never cancel or restart anything.
