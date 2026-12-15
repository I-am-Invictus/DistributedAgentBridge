# Phase 4F.4 — DD-2 fail-closed integration verification

**Status:** Complete — code, tests, **and production activation**. The
operator authorized one controlled runtime restart on 2026-12-14 (~18:08
EST); the corrected implementation is live (new PID 498500; activation
evidence in `docs/phase-4f3-deployment.md` §"DD-2 activation" and §5
below). Checkpoint G recorded in `docs/phase-4f3-deployment.md`
§"Checkpoint G" and summarized in §4 below.

**Date:** 2026-12-14. Scope: the bounded assignment "Final Deployment
Readiness — Checkpoint G and Phase 4F.4". No new orchestration
infrastructure; no synthetic engineering projects; no ForgeCAD changes;
no commits/pushes.

---

## 1. DD-2 root cause

The defect (documented at Checkpoint A §A.9 and carried through F):

- `IntegrationExecutor._run` (`src/agent_bridge/integration.py`) gated
  landing solely on `verification["status"] == "failed"`. When the project
  had no `verification_command`, `_run_verification` returned
  `{"status": "not_configured"}` and the executor **fell through to
  `_land`** — an autonomous integration could advance the target branch
  with zero verification.
- Nothing at the metadata boundary prevented an operator from setting
  `autonomous_integration: true` without a `verification_command`.
- Operational mitigation until now: autonomous integration disabled for
  every project (default off), record-only `merged` directives, and the
  binding rule "never enable autonomous without verification". That is a
  policy, not enforcement — DD-2 required the boundary in code.

## 2. Implemented correction (fail closed)

All changes in `src/agent_bridge/integration.py`,
`src/agent_bridge/manager/metrics.py`, `src/agent_bridge/tasks.py`
(docstring). Manual-integration behavior is byte-for-byte preserved.

### 2.1 Executor precheck — missing/invalid configuration (integration.py)

For projects with `autonomous_integration` enabled, a usable
`verification_command` (present, non-blank, parses to ≥1 argument via
`shlex`) is now required **before staging**: `_verification_configured`
precheck refuses the integration with `status=verification_failed`,
`failure_class=verification`, and an explicit note that the target branch
was not advanced. No staging worktree is even created. Unparseable
commands (e.g. unbalanced quotes) count as not configured for the
autonomous precheck; the manual path still surfaces them as infrastructure
failures exactly as before (no weakening).

### 2.2 Executor landing gate — evidence requirements (integration.py)

New pure helper `_verification_gate(verification, *, autonomous,
merge_commit)` decides whether evidence allows landing:

- **Manual** (`autonomous=False`): only an executed, failed verification
  refuses landing (Phase 4F.2 behavior unchanged; unconfigured verification
  remains the operator's responsibility).
- **Autonomous** (`autonomous=True`): fail closed — landing requires
  `status == "passed"` **and** evidence whose `merge_commit` equals the
  exact staged merge result being landed. Failed, timed-out, unrunnable,
  missing-status, missing-binding, or mismatched-binding evidence all
  refuse with `verification_failed` / `FAILURE_VERIFICATION`; the staging
  worktree is preserved as failure evidence (existing mechanism).

`_run_verification` now records the `merge_commit` the evidence corresponds
to in every executed outcome (passed/failed/timeout/OSError), binding
evidence to the staged result. A manager's textual assertion (e.g. carried
as free text on the request row) is never consulted — only actually-executed
verification counts.

### 2.3 Preserved safety mechanisms (untouched)

Explicit authorization (`IntegrationAuthPolicy` re-check at execution),
exact reviewed worker commit binding (stale-approval rejection), target
branch + baseline validation, isolated detached staging worktree, conflict
detection, fast-forward/compare-and-swap landing, durable integration
records with failure classification, idempotency (terminal rows immutable;
`request_integration` single-open-request), operator-worktree preservation,
never pushes. The recovery path (worker commit already contained in target)
is unchanged: it does not advance the branch, so it remains available
regardless of verification configuration.

### 2.4 Record-only vs. landed — operator-visible honesty

- **Metric correction** (`manager/metrics.py`): `tasks.integrated` now
  counts only integrations the executor actually landed
  (`status='merged' AND merged_commit IS NOT NULL`). Record-only `merged`
  decisions (manual integration mode) are deliberately excluded: a
  record-only directive is not evidence that code was landed. Before this
  fix the metric counted record-only decisions, producing a false claim of
  integration (Checkpoint F reported `tasks.integrated: 2` with zero code
  landed).
- **Documented distinction** (`tasks.py record_integration` docstring):
  record-only rows carry `merged_commit=None` (no landing evidence, no
  verification, no rollback ref); executor-finalized rows carry all three.
  A task reaching COMPLETED via a record-only directive marks the
  *decision boundary*, not a Git landing.
- The daemon autonomous-loop simulation now configures a real
  `verification_command` and asserts the landing carries passing evidence
  bound to the landed merge commit.

## 3. Regression tests

`tests/test_integration_executor.py` — 12 new DD-2 cases (32 total in the
file, all passing), disposable repos, deterministic:

| Requirement (assignment §5) | Test |
| --- | --- |
| Missing verification prevents autonomous landing | `test_autonomous_missing_verification_refuses_landing` |
| Invalid verification prevents landing | `test_autonomous_invalid_verification_refuses_landing` (empty / blank / unparseable, parametrized) |
| Failed verification prevents landing | `test_autonomous_failing_verification_refuses_landing` |
| Timeout prevents landing | `test_autonomous_timeout_verification_refuses_landing` |
| Unrunnable command prevents landing | `test_autonomous_unrunnable_verification_refuses_landing` |
| Successful verification permits landing when all other requirements hold | `test_autonomous_verified_merge_lands` |
| Target branch unchanged after rejection | asserted in every refusal test (`_main_tip` unchanged, worker file absent from repo) |
| Failure evidence preserved | output_tail/exit_code on the row; staging worktree preserved (post-merge paths) |
| Repeated attempts do not bypass verification | `test_repeated_autonomous_attempts_do_not_bypass_verification` (re-integrate refused by the gate; `process_pending` no-op; terminal row immutable) |
| Evidence corresponds to the exact staged result | `test_verification_gate_evidence_binding` (unit: mismatched/missing binding refuses; matching passes; manual semantics preserved) |
| Manager textual assertion is not evidence | `test_manager_textual_assertion_is_not_verification_evidence` |
| Record-only ≠ landed (metric honesty) | `test_record_only_decision_not_counted_as_integrated` |
| Manual integration behavior remains functional | existing `test_authorized_merge_lands_and_preserves_state`, `test_verification_command_passing/failing` (unchanged, passing) |

Updated existing tests (intentional semantics changes, documented in-place):

- `tests/test_phase4e_simulation.py`: `tasks.integrated` assertion 1 → 0
  (the simulation's integration is record-only; the decision remains
  durable in integrations/events).
- `tests/integration/test_daemon_hierarchical_sim.py`: autonomous project
  now sets `verification_command: "sh -c 'test -f feature.txt'"` (a real
  check of the worker deliverable) and asserts the landing's verification
  evidence is passed and bound to `merged_commit`.

**Full suite: 619 passed** (607 prior baseline + 12 new; the two updated
tests still pass), 104.9 s, exit 0.

## 4. Checkpoint G — deployment acceptance (summary)

Full check table in `docs/phase-4f3-deployment.md` §Checkpoint G. All
deterministic checks pass on the production configuration (runtime PID
450424, manager :4100 deny-all containment, Worker A :8083 ctx 131072/1
slot, Worker B tunnel, manager inference ctx 32768/1 slot loaded, external
inference disabled/budget 0, autonomous integration off, DB integrity ok
v4, historical records preserved, 0 non-terminal jobs, 0 open batches,
0 open escalations, 5 backup directories available). Memory: **MemAvailable
42 GiB** with both local inference instances loaded; swap 93 MiB / 2.0 GiB;
0 OOM events; PSI unavailable on this kernel. Checkpoint E/F live
acceptance evidence is used as-is; no workloads repeated.

## 5. Activation status (restart boundary) — EXECUTED 2026-12-14

The operator explicitly authorized one controlled restart of
`agent-bridge-runtime`. The runbook below was executed as written; full
evidence in `docs/phase-4f3-deployment.md` §"DD-2 activation".

- **Was a runtime restart required to activate the fix?** Yes — the
  previous daemon (PID 450424) executed the pre-fix
  `integration.py`/`metrics.py`.
- **Was the defect reachable?** No — autonomous integration was disabled
  for every project (verified pre-restart); there were no open integration
  requests; manual `task_integrate` on non-autonomous projects is
  behaviorally unchanged by this fix.
- **Executed:** pre-restart checks (0 non-terminal jobs, 0 open batches /
  integration requests / escalations, DB integrity ok v4, manager + both
  workers healthy, source unchanged since the 619-test run) → fresh
  consistent backup `pre-dd2-activation-20261214T230741/` (integrity ok,
  counts match) → `systemctl --user restart agent-bridge-runtime` → new
  PID **498500**, clean startup, exclusive `daemon` lease, exactly one
  dispatcher, integration loop running, MCP connectivity, both workers
  ready, containment and reduced inference contexts preserved, DB history
  intact (cursor 48), autonomous integration off, external inference
  disabled / budget 0.
- **Corrected implementation confirmed live:** `bridge_metrics`
  `tasks.integrated` flipped 2 → 0 against the same database (landed-only
  filter executing in the new process); new PID imports the repo source
  tree unchanged since the 619-test run.
- **Autonomous integration remains disabled** after activation; enabling
  it requires separate operator authorization (and the now-active
  fail-closed verification boundary).
- **Rollback:** revert the three source files to pre-fix content (or
  restore the DB from `pre-dd2-activation-20261214T230741/`) and restart
  the runtime. Existing backups remain available.

## 6. Deferred improvement candidates (evaluate during real engineering work)

Recorded per assignment §8; **not implemented** — address only when actual
engineering evidence justifies:

1. Manager decision redundancy (Checkpoint F batch-4 re-merge of an
   already-completed task; idempotent, but a prompt/model tuning signal).
2. Manager token telemetry (adapter does not export invocation token usage).
3. Build-time memory pressure (ForgeCAD-scale Rust/WASM builds concurrent
   with two loaded inference instances; 42 GiB headroom measured).
4. Shared GPU contention (integrated platform; ~37 GiB used memory
   unattributable to process RSS/kernel categories).
5. Context sizing and compaction efficiency (manager 32768 / Worker A
   131072 are initial operational values).
6. Engineering throughput (no benchmarks run by design).
7. Escalation quality (dedup/severity tuning under real workloads).
8. Model replacement experiments (manager/worker model swaps via the
   adapter contract; procedure in the deployment doc §F.6).
9. Additional worker capacity (both current workers healthy; Orins
   offline by decision).
10. Stronger OS-level manager isolation (current containment is
    application-level: deny-all tools + isolated workspace directory +
    decision-only prompt; a dedicated user/container would be OS-level).

## 7. Files changed (this assignment; uncommitted)

- `src/agent_bridge/integration.py` — DD-2 fail-closed verification.
- `src/agent_bridge/manager/metrics.py` — `tasks.integrated` landed-only.
- `src/agent_bridge/tasks.py` — `record_integration` docstring (record-only
  vs landed).
- `tests/test_integration_executor.py` — 12 DD-2 regression tests.
- `tests/test_phase4e_simulation.py` — metrics-semantics assertion update.
- `tests/integration/test_daemon_hierarchical_sim.py` — real verification
  command + evidence-binding assertions.
- `docs/phase-4f4-results.md` (this document),
  `docs/phase-4f3-deployment.md` (Checkpoint G + DD-2 resolution),
  `docs/forgecad-handoff.md` (operator handoff).