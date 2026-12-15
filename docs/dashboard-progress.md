# Dashboard Progress

## Current milestone

DAB-UI-M16 V1 preparation is complete in the isolated dashboard worktree.
Production activation, runtime extension deployment, and mobile access work are
intentionally not performed.

Authentication acceptance follow-up verified. The root cause was the
`.login-shell { display: grid }` rule overriding the HTML `hidden` attribute,
so the authenticated dashboard rendered beneath a persistent login layer.
The fix adds an explicit `[hidden]` rule, explicit auth state transitions, and
logout/session revocation.

## Completed

- M0: audited the committed runtime protocol, models, stores, deployment
  templates, and tests; created `docs/dashboard-design.md`.
- M1: isolated Python dashboard process, signed session authentication,
  read-only runtime client, deterministic mock mode, static serving, themes,
  PWA manifest, and loopback defaults.
- M2: overview, team, worker cards, job history fixture view, polling,
  disconnect/stale handling, mobile navigation.
- M3: project cards, task board, progress semantics, dependencies display,
  verification/integration/acceptance distinctions.
- M4: fleet cards, unavailable live telemetry state, mock node measurements,
  bounded charts, offline/disabled status.
- M5: approvals, escalations, event feed, cost/performance metrics and policy
  honesty notes.
- M6: packaging, systemd template, config template, design/security/runbook
  material, targeted tests and isolated preview verification.
- Acceptance follow-up: Chromium coverage for login, invalid credentials,
  authenticated cookies, all routes, refresh, logout, mobile navigation,
  service-worker control, and runtime disconnect handling.
- M8-M11: deterministic telemetry schema and capability matrix, Live Operations
  cards/timelines/detail views, multi-signal warnings, intervention separation,
  mobile behavior, and future Web Push/security documentation.
- M12: live server-side adapter verified against the versioned runtime protocol;
  source failures are explicit and event polling is cursor-bounded.
- M13: existing runtime capability audit completed. Bounded `job_list` and
  `telemetry_snapshot` read operations are implemented and await approved
  runtime activation. OpenCode tool/session parsing, local worktree inspection,
  llama.cpp/llama-swap metrics, local host metrics, synchronization, and
  deterministic stall classification are now implemented; older runtimes
  remain explicitly unavailable.
- M14: hardened independent systemd unit and loopback-only live runbook
  prepared. It has not been installed or activated.
- M16: safe acceptance tests and read-only host checks completed. Operator live
  ForgeCAD verification remains approval-gated.

## Commands

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
PYTHONPATH=src DASHBOARD_MODE=mock DASHBOARD_MOCK_AUTH=0 DASHBOARD_PASSWORD=change-me DASHBOARD_PORT=4390 \
  .venv/bin/agent-bridge-dashboard
curl http://127.0.0.1:4390/api/health
```

Open `http://127.0.0.1:4390` and sign in as `operator` / `change-me` in the
development fixture. Stop with Ctrl-C. For a remote browser use:
`ssh -N -L 4390:127.0.0.1:4390 user@thor128`.

## Verification

Targeted dashboard tests are in `tests/dashboard/`. Browser tests use Playwright
Chromium and check authentication, navigation, cookies, refresh, logout,
mobile layout, service-worker scope, and disconnect behavior. The complete
repository suite runs in `.venv`.
Visual browser automation is not available in this environment; desktop and
mobile layout was reviewed from responsive CSS rules but screenshots were not
captured.

## Known limitations

- The committed runtime has no bounded job-list or host-telemetry operation.
  Live jobs and infrastructure therefore show unavailable/empty states.
- The initial release does not submit approvals, integrate code, cancel jobs,
  alter projects, or manage workers.
- The standard-library server is suitable for loopback/SSH-tunnel deployment;
  LAN exposure needs an operator-approved HTTPS/authentication boundary.
- No production runtime, database, worker, model, tunnel, or OpenCode service
  was modified. The dashboard service was separately rebound to the trusted LAN.
- Detailed telemetry remains unavailable in the old production daemon until
  activation; remote host metrics additionally require approved collector
  deployment. Unknown values remain explicit.
- Web Push is future architecture only; no notification service or background
  delivery is enabled.
- The runtime listener was active on `127.0.0.1:4310` during read-only
  inspection, but its bearer token was not used in this session. The dashboard
  service is now independently installed and active after explicit V1.0
  deployment approval. The runtime and worker services were not restarted.
