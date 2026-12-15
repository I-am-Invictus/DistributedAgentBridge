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

## Threshold guidance

The mock UI illustrates warnings. A future telemetry extension should document
measured thresholds: memory below 15%, temperature above 80C, telemetry stale
after 30s, and repeated job failures over a bounded window. Warnings must be
informational and must never cancel or restart anything.
