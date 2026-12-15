# ForgeCAD / SolidCraft — operator handoff to hierarchical engineering

**Date:** 2026-12-14. **Audience:** the operator (principal-engineer role).
**Purpose:** transition the validated DistributedAgentBridge deployment
(Checkpoint G passed, `docs/phase-4f3-deployment.md`) to real engineering
work on the ForgeCAD/SolidCraft repository through the engineering manager.

Everything below uses commands and interfaces that exist today. No new
infrastructure is required. No synthetic projects may be created for this
purpose — ForgeCAD is the first real workload.

---

## 1. Starting state (verified 2026-12-14, read-only)

**Bridge side (production):**

- Runtime: PID 498500 (restarted 2026-12-14 for DD-2 activation), systemd
  user service `agent-bridge-runtime`, lease `daemon`, health `ready`.
  Deterministic scheduler; one dispatcher.
- Engineering manager: OpenCode at :4100, **deny-all tool permissions**, no
  MCP servers, isolated workspace
  (`~/.local/share/agent-bridge/manager-workspace`, mode 700),
  decision-only system prompt, inference ctx 32768 / 1 slot (:5807).
- Workers: `thor128-opencode-qwen4` (Worker A, dedicated inference :8083,
  ctx 131072 / 1 slot) and `thor128-opencode-qwen4-b` (Worker B, thor128-2
  via supervised tunnel :8082→:8081). Both available. Orins offline by
  decision; mock adapter unavailable.
- Cost policy: external inference disabled, automatic external inference
  off, budget 0. **Local inference only.**
- Autonomous integration: **off** (project metadata default). Manual
  integration is the default; DD-2 fail-closed verification enforcement is
  implemented, tested, and **activated in production** (operator-approved
  restart 2026-12-14, PID 498500 — `docs/phase-4f3-deployment.md` §"DD-2
  activation"). It is **not** a prerequisite for manual-mode ForgeCAD work,
  but autonomous integration must stay off until separately authorized.
- Memory: 42 GiB available with both inference instances loaded.

**ForgeCAD side (`/home/nmc220/code/solidcraft`, inspected read-only):**

- Branch `main`, working tree clean, HEAD `3dfb1bded6` ("docs: close
  ForgeCAD worker cycle and record M1 blockers").
- M1 is **NOT_READY**. **Naming note:** two different "M1"s exist — the
  product roadmap's M1 (`docs/roadmap-detail.md`: "sketch depth", in
  progress) and the Phase 1B session's M1 (**workspace persistence and
  collision safety**, defined by the manual gates in `docs/DESIGN.md`;
  M2–M11 also NOT_READY). The recommended first milestone below uses the
  **session-doc M1** (FC-M1-* blocker family). Its dependency
  FC-M1-03 (confirmation) is complete; FC-M1-01R landed as `91cf96fdf9`
  (exclusive member-create serialization). Active blocker **FC-M1-04**
  (first-save integrity):
  on first Save, an authoritative collision must be refused — existing
  bytes kept intact, retry allowed to a fresh destination, ordinary Save to
  the current path must still work, valid workspace bytes after
  first-Save/reopen, member-before-manifest durability ordering retained
  (`docs/development/sessions/SESSION_2026-12-13_PHASE-1B.md` §blocker
  table).
- Repo hard rules (`AGENTS.md`): no `unwrap`/`expect`/`panic`/`unsafe`
  outside tests; gates are `cargo xtask ci`, `cargo xtask wasm`,
  `cargo xtask web-offline-test`, `cargo xtask licences`; clippy
  `-D warnings`; rustfmt clean.
- Verified fast test commands (session doc):
  `cargo test --locked -p solidcraft-workspace --quiet` (25 passed),
  `cargo test --locked -p solidcraft-engine --lib workspace --quiet`
  (35), `cargo test --locked -p solidcraft-io --lib workspace --quiet`
  (18, one intentional ignore), `cargo xtask wasm` (58 crates).

## 2. Workflow (existing interfaces only)

All MCP calls below go through the `agent-bridge` server from any OpenCode
session (the primary session is only a client — closing it does not affect
the runtime, manager, or workers; jobs survive restarts).

### Step 0 — preflight (read-only)

1. `bridge_metrics` — runtime counters sane.
2. `worker_list` — both workers available.
3. `cost_status` — external inference disabled, budget intact.
4. `project_list` — confirm no ForgeCAD project exists yet.
5. Fresh DB backup (operator action; no `sqlite3` CLI on this host — use
   the Python backup API, run from the repo root; the DB is
   `data/agent_bridge.db`):
   `.venv/bin/python -c "import sqlite3; s=sqlite3.connect('data/agent_bridge.db'); d=sqlite3.connect('<backup-dir>/agent_bridge.db'); s.backup(d); d.close(); s.close()"`
   then verify integrity and row counts.

### Step 1 — register the project

- `project_create(name="ForgeCAD", repo_path="/home/nmc220/code/solidcraft")`
  → returns `project_id`.

### Step 2 — enable hierarchical orchestration

- `project_set_mode(project_id=..., mode="hierarchical")`

### Step 3 — configure verification (recommended now, even in manual mode)

- `project_update_metadata(project_id=...,
  verification_command="cargo test --locked -p solidcraft-workspace --quiet")`

  Rationale: the executor's verification timeout is 600 s (service default,
  not overridden); this scoped command is verified fast and fits the
  budget. Full `cargo xtask ci` is the repo's pre-push gate but may exceed
  600 s on cold builds — use scoped commands per milestone and run the full
  gate manually before pushing (workers never push).
  **Leave `autonomous_integration` unset (off).** Enabling it requires the
  DD-2-activated runtime plus separate operator authorization.

### Step 4 — principal establishes the milestone objective and acceptance criteria

The principal-engineer packet flow (Phase 4E interface):

1. `principal_export(kind="milestone_plan", project_id=...,
   objective="M1 completion: resolve FC-M1-04 first-save integrity, ...",
   requirements=[...], alternatives=[...], permitted=[...])`
   → returns `packet_id`, `fingerprint`, and markdown context.
2. Operator (you) reviews, then submits the decision:

```json
principal_submit(packet_id=..., response={
  "packet_id": "...", "fingerprint": "...",
  "rationale": "one milestone, small tasks; keep the diff scoped",
  "milestone_plans": [{
    "milestone_title": "M1: first-save integrity (FC-M1-04)",
    "acceptance_criteria": [
      "first Save with authoritative collision refuses, keeps existing bytes intact, allows retry to a fresh destination",
      "ordinary Save to the current path still works",
      "valid workspace bytes after first Save/reopen; member-before-manifest ordering retained",
      "repo gates pass: cargo xtask ci / clippy -D warnings / rustfmt"
    ],
    "sequencing_notes": "worker tasks isolated in worktrees; integrate only after reviewing the scoped diff",
    "tasks": [
      {"key": "fix", "title": "FC-M1-04 first-save integrity fix",
       "spec": "exact scope, files, and acceptance criteria — see AGENTS.md hard rules",
       "acceptance_criteria": ["..."], "depends_on": [],
       "authorized_files": ["crates/.../..."], "max_attempts": 3,
       "submit": true, "worker_id": "thor128-opencode-qwen4"}
    ]
  }]
})
```

Semantics (implemented in `manager/principal_service.py`):

- The milestone is created with status `approved`; principal-supplied tasks
  are materialized immediately, bound to the milestone. `depends_on` may
  reference other submissions' `key` values (plan DAG resolved in
  dependency order). `submit: true` dispatches the task right after
  creation; otherwise it stays READY for a later `task_submit`.
- **Recommended for kickoff:** supply the coarse task list yourself (this
  is the tested path — 4E simulation). Omitting `tasks` leaves the
  milestone approved but with nothing to trigger the manager until a task
  event exists; the manager then decomposes on the first batch it is
  invoked on. If you prefer manager-driven decomposition, create one seed
  task (`task_create`) and let the manager expand from its review batches.
- A rejected response consumes the packet's response slot — re-export a
  fresh packet to correct a decision.

### Step 5 — execution

- Tasks dispatch to workers asynchronously; each runs in its own git
  worktree on branch `agent-bridge/<job_id>` — **the worker never touches
  your checkout** and never merges, pushes, or deletes branches.
- Monitor sparingly (no tight loops): `task_list(project_id=...)`,
  `task_get(task_id)`, `worker_status_many([...])`, `bridge_metrics`.
- The primary session can be closed; the runtime daemon and workers continue
  independently.

### Step 6 — review (operator + manager)

- On completion the task enters `AWAITING_REVIEW`; the `task.review_requested`
  event triggers a manager batch. The manager returns structured
  `review_verdicts` (approve / request-changes / reject) with findings;
  decisions are durable and visible via `task_get` / decision records.
- **A manager verdict is not evidence.** Before trusting any work:
  `git -C <worktree.path> diff <worktree.base>..<worktree.branch>`, then
  run the repo's gates **yourself** in the worktree
  (`cargo test --locked -p ... --quiet`, `cargo xtask wasm`, etc.).

### Step 7 — integration (manual mode; operator-owned)

After your review:

- Preferred: `task_integrate(task_id=..., decided_by="operator")` — the
  executor verifies repo identity, the exact reviewed worker commit, and
  the authorization policy, merges in an isolated detached staging
  worktree, runs the project `verification_command` when configured, and
  lands by fast-forward only. Never pushes. Failures are recorded and the
  task escalates — nothing is silently resolved.
- Alternative: merge manually per the repo's process (cherry-pick the
  worker commits onto `main` after review). Either way: **never auto-merge,
  never push, never delete a worktree before review.**
- Integration outcomes and evidence: `integration_list(project_id=...)`.
  Note the record-only vs. landed distinction: a record-only `merged`
  directive (manual mode) carries no landing evidence; only executor-landed
  integrations carry `merged_commit` + verification + rollback ref
  (`docs/phase-4f4-results.md` §2.4).

### Step 8 — milestone acceptance

1. Operator performs manual app-level acceptance per the session-doc
   checklist (build, browser checks, `python regression/run.py` if
   applicable) — outside the bridge.
2. `principal_export(kind="milestone_acceptance", project_id=...,
   milestone_id=...)` → review the rendered evidence context.
3. `principal_submit(packet_id=..., response={..., "milestone_acceptances":
   [{"milestone_id": "...", "verdict": "accept"|"reject", "findings": "..."}]})`
   — `accept` sets the milestone `done`; `reject` returns it to `active`.

### Step 9 — escalations and questions (no frontier polling)

- Failures (verification failures, conflicts, exhausted attempts, blocked
  tasks) escalate automatically and create durable escalation records.
  `escalation_list(project_id=..., status="open")` is read-only and never
  blocks dispatch.
- The manager records `principal_questions` for high-value decisions;
  answer them through fresh `principal_export` packets when needed.
- There is **no continuous external/frontier-model polling** in the loop
  (cost-first: deterministic runtime + local manager + local workers).
  External inference stays disabled unless the operator explicitly changes
  the cost policy.

## 3. Constraints carried into ForgeCAD work

1. **No ForgeCAD modifications from this handoff** — the bridge repo is
   untouched by the pilot; ForgeCAD changes happen only through reviewed
   worker diffs integrated by the operator.
2. **Autonomous integration stays off** until the operator separately
   authorizes it (the DD-2-activated runtime with fail-closed verification
   is now live, so the runtime-side precondition is satisfied).
3. **Local inference only**; no paid API invocation; Orins stay offline.
4. **No new synthetic engineering projects** — ForgeCAD is the workload.
5. **No unnecessary restarts**; the DD-2-activating restart was executed
   and approved 2026-12-14 (record: `docs/phase-4f3-deployment.md` §"DD-2
   activation"). No further restarts are needed for ForgeCAD work.
6. **Never print credentials**; backups before risky operations; no commits
   or pushes from the bridge side without explicit approval.
7. Worker task specs must state exact scope, files, and acceptance
   criteria; use `authorized_files` to bound writable files and
   `depends_on`/`key` for ordering. Tasks with overlapping writable files
   must not run in parallel.

## 4. Recommended first milestone

**FC-M1-04 — first-save integrity** (from the M1 blocker table):

- Well-specified, self-contained, and testable — a good tracer bullet for
  the worker cycle.
- Suggested acceptance criteria: collision refusal keeps existing bytes
  intact; retry to a fresh destination; ordinary Save still works; valid
  workspace bytes after first Save/reopen; member-before-manifest
  durability ordering retained; repo gates pass.
- Suggested verification command for the project metadata (already fast
  and scoped): `cargo test --locked -p solidcraft-workspace --quiet`;
  extend per-milestone as the fix touches other crates
  (`solidcraft-engine`, `solidcraft-io`).
- The session doc's blocker table and the `91cf96fdf9` exclusive-create
  serialization work are the natural context for the worker spec.

## 5. Quick reference

| Action | Command / tool |
| --- | --- |
| Register project | `project_create` |
| Hierarchical mode | `project_set_mode(mode="hierarchical")` |
| Verification command | `project_update_metadata(verification_command=...)` |
| Milestone plan | `principal_export(kind="milestone_plan")` → `principal_submit(milestone_plans=[...])` |
| Dispatch | `task_submit(task_id, worker_id)` (or `submit: true` in the plan) |
| Progress | `task_list` / `task_get` / `worker_status_many` / `bridge_metrics` |
| Integration | `task_integrate(task_id, decided_by="operator")` or manual merge |
| Integration evidence | `integration_list` |
| Escalations | `escalation_list` |
| Milestone acceptance | `principal_export(kind="milestone_acceptance")` → `principal_submit(milestone_acceptances=[...])` |
| Cost posture | `cost_status` (external disabled) |
| DB backup | Python `sqlite3` backup API (no CLI on host) — see Step 0.5 |