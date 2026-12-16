# DistributedAgentBridge — agent instructions

Local MCP **stdio** server that delegates coding tasks asynchronously to
worker agents (SQLite persistence; five MCP tools; adapter-based execution).
Model-agnostic core — deployment details live only in `config/workers.yaml`.

## Running and verifying

```bash
.venv/bin/pytest                                  # hermetic suite; no real servers
scripts/run-bridge.sh                             # MCP stdio server (sources credentials)
.venv/bin/python scripts/e2e_opencode_real.py     # real E2E vs. dedicated worker server
.venv/bin/python scripts/e2e_concurrent_real.py   # Phase 2C concurrency/failure E2E
```

Both E2E scripts need the dedicated worker server
(`systemctl --user status agent-bridge-opencode-worker`) and credentials at
`~/.config/agent-bridge/bridge.env`; see `docs/opencode-adapter.md` §4. They
run only in disposable repos under `/tmp` and never touch the primary
OpenCode session or important repositories.

## Delegation (this repo is also a bridge *client*)

When working in this repository you may delegate independently-implementable
tasks to OpenCode workers through the `agent-bridge` MCP tools. Rules of
thumb:

- Delegate: a self-contained module plus its tests, research, or parallel
  test runs — anything that isolates into its own worktree.
- Do not delegate: tiny edits, work depending on unfinished changes here,
  overlapping writable files, or tasks you cannot specify precisely.
- Always review before integrating: inspect `worktree.branch` /
  `worktree.path` / `worktree.base` from `worker_result`, diff in the
  worktree, run the tests yourself, then merge explicitly. Never auto-merge,
  never push, never delete a worktree before review.

Full orchestration rules: `docs/orchestration.md`.

## Conventions

- Core modules (`models`, `storage`, `jobs`, `scheduler`, `service`,
  `server`, adapters' shared code) must not hardcode hostnames, model names,
  or endpoints — those enter only via `config/workers.yaml`
  (`docs/architecture.md` §1).
- Keep MCP responses compact; raw logs stay in the store and are never
  inlined into status responses.
- Job state transitions happen only in `JobManager`; the state machine in
  `models.py` is the single source of truth.
- Workers never merge, push, or delete branches; integration is explicit
  and git-native, performed by the reviewing agent.
- Do not commit changes without explicit user approval.

## Cost-first orchestration (binding requirement)

Cost minimization is a primary system design requirement: optimize for
**verified engineering output per dollar**, not model utilization, token
throughput, or development speed.

The 15 canonical cost-first principles are authoritative and preserved in
`docs/cost-first-orchestration.md`. **Every implementation phase must consult
that document and report per-principle compliance with supporting evidence —
never claim compliance without evidence.** The default operating profile is
**Economy Hybrid**: a deterministic runtime for all monitoring/scheduling,
local models for routine management/implementation, external frontier models
only for high-value decisions, automatic paid API invocation disabled by
default, and local-only operation fully supported. Phase 4C compliance is
mapped in `docs/phase-4c-results.md` §3.

## Milestone synchronization

For every completed implementation milestone, keep these states distinct:

1. Implement the scoped change and its regression coverage.
2. Run the applicable automated verification and record failures or limitations.
3. Commit only the independently verified, completed work to its development branch.
4. Push that branch to its configured remote branch; do not wait for deployment.
5. Deploy only after the separately required deployment authorization and checks.
6. Obtain manual operator acceptance against the deployed revision and record the evidence.

An implementation is complete after verification and commit; it is not deployed until the
approved deployment has landed, and it is not accepted until the operator has completed the
manual acceptance checks. Keep active or incomplete work uncommitted, preserve deployment-only
checkouts, and never use deployment status as a substitute for keeping the development branch
current.
