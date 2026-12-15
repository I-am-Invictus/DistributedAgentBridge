# Gate D Acceptance Checklist

## Verified in this session

- [x] Dashboard has an isolated branch and worktree based on committed runtime
  baseline `74e5ae1`.
- [x] Mock mode runs without runtime services or production credentials.
- [x] Snapshot requires authentication; runtime tokens stay server-side.
- [x] Runtime client rejects every operation outside the explicit read-only
  allowlist.
- [x] No dashboard endpoint dispatches, cancels, integrates, approves, or
  changes runtime state.
- [x] Mock fixture shows multiple projects, active/completed/failed jobs,
  disabled workers, offline nodes, stale timestamps, approvals, escalations,
  and metrics.
- [x] Mobile CSS supports 320px-plus layouts, drawer navigation, card-based
  tables, touch-sized controls, and no hover-only information.
- [x] PWA manifest and local SVG icon are bundled; no CDN or analytics exists.
- [x] `.venv/bin/pytest -q tests/dashboard --confcutdir=tests/dashboard`
  passes: 7 tests, including Chromium browser coverage.
- [x] `.venv/bin/pytest -q` passes the complete repository regression suite.
- [x] `node --check src/agent_bridge_dashboard/static/app.js` passes.
- [x] Telemetry unit tests cover OpenCode tool parsing, Prometheus parsing,
  local worktree inspection, stall evidence, and remote collector gating.
- [x] Live thor128 collector probes read `/proc`, `/sys`, `tegrastats`, disk
  usage, llama-swap metrics, and llama.cpp metrics without inference requests.
- [x] HTTP and browser smoke tests verify health, 401 protection, login cookie,
  snapshot, logout revocation, static serving, and protected API requests.
- [x] Chromium verifies desktop/mobile navigation, refresh, invalid credentials,
  runtime disconnect handling, and root-scoped service-worker control.
- [x] No production service was restarted, no production database was opened,
  and no worker/inference configuration was changed.

## Not verified or unavailable

- [ ] Automated screenshots were not captured; browser DOM/layout checks were
  performed at desktop and 375px mobile viewports.
- [ ] Live runtime snapshot: intentionally not connected without explicit
  operator approval.
- [ ] Production runtime activation: additive `job_list` and
  `telemetry_snapshot` operations are implemented but the running daemon still
  predates them.
- [ ] thor128-2 collector deployment: implementation and unit template are
  prepared but installation requires separate approval.

## Operator review before activation

- [ ] Review the read-only allowlist and runtime URL/token environment.
- [ ] Create a private dashboard env file with mode, password, and stable
  session secret; chmod 600.
- [ ] Test via loopback or SSH tunnel only.
- [ ] Review service hardening and HTTPS/tunnel boundary before LAN access.
- [ ] Approve any future additive runtime `job_list` or `telemetry_snapshot`
  extension independently.
- [ ] Activate the dashboard service only after Gate D approval.

## V1 live acceptance status

- [x] Live adapter uses only existing read-only runtime operations.
- [x] Live mode never falls back to mock data when a source is missing.
- [x] Partial source failures are marked unavailable and stale.
- [x] Event collection is cursor-bounded to 100 records per poll.
- [x] Runtime listener was inspected read-only on loopback; unauthenticated
  health returned `401`.
- [x] Permanent-service unit is prepared but not installed or activated.
- [ ] Operator supplies the live token and verifies actual ForgeCAD records in
  the authenticated desktop preview.
- [ ] Operator approves installation and activation of the dashboard unit.
- [ ] Runtime job history and execution telemetry extension are approved and
  deployed at the consolidated M13 activation checkpoint.
