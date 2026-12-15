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
- [x] `PYTHONPATH=src pytest -q tests/dashboard --confcutdir=tests/dashboard`
  passes: 3 tests.
- [x] `node --check src/agent_bridge_dashboard/static/app.js` passes.
- [x] HTTP smoke test verified health, 401 protection, login cookie, snapshot,
  and static application serving.
- [x] No production service was restarted, no production database was opened,
  and no worker/inference configuration was changed.

## Not verified or unavailable

- [ ] Full repository regression suite: blocked by missing system `pydantic`;
  no virtual environment was present and host package installation was not
  performed.
- [ ] Automated browser screenshots: browser automation tooling is not
  available in this environment.
- [ ] Live runtime snapshot: intentionally not connected without explicit
  operator approval.
- [ ] Live job history and host telemetry: current runtime protocol does not
  expose bounded read operations for either capability.

## Operator review before activation

- [ ] Review the read-only allowlist and runtime URL/token environment.
- [ ] Create a private dashboard env file with mode, password, and stable
  session secret; chmod 600.
- [ ] Test via loopback or SSH tunnel only.
- [ ] Review service hardening and HTTPS/tunnel boundary before LAN access.
- [ ] Approve any future additive runtime `job_list` or `telemetry_snapshot`
  extension independently.
- [ ] Activate the dashboard service only after Gate D approval.
