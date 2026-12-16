# V2 R3 Independent Verification

## Scope

Verification started from `origin/feature/milestone-v2` at `5a60f53` in the
dedicated worktree `/tmp/opencode/dab-r3-verification` on branch
`feature/v2-r3-verification`. No live inference, production service, ForgeCAD,
shared model configuration, or EngineeringSandbox was changed.

The existing repository environment was reused through a worktree-local
`.venv` symlink. This repaired the process fixture's hard-coded interpreter
path without installing dependencies.

## Regression Results

The initial collection contained 740 tests: 728 non-process tests passed; the
12 process tests could not start because `.venv/bin/python` was absent in the
isolated worktree. After restoring the environment, all 12 process tests passed.

After this verification added four deterministic tests, the final full suite
contained 744 tests. The final command was:

```text
PYTHONPATH=src .venv/bin/python -m pytest -o addopts='' -q
```

Final result: 744 passed, 0 failed, 0 skipped, 0 deselected. The focused R3,
R1, R2, protocol, and process command passed 84 tests. No real inference probe
was run.

## Findings And Fixes

1. A `mark_sending` fence failure after session creation propagated while the
   activation remained `claimed`. That unarmed claim blocked its canonical
   origin and consumed capacity indefinitely. The coordinator now retires the
   still-claimed activation when the runtime still owns the lease; it never
   delivers or retries the session.
2. Startup recovery skipped `claimed` activations without a session. Such a
   process crash occurs before the send-intention write, so no prompt could have
   been issued. Startup now retires these unarmed claims when it owns the
   runtime, allowing scheduling to make progress.
3. Coalesced wakeups arriving during an active responsibility scan were dropped.
   A pending-wakeup flag now schedules one follow-up scan, and terminal result
   processing requests a wakeup after capacity release.
4. Activation listing without a project filter could return rows from projects
   outside a principal's grants. The protocol now filters unscoped listings to
   the principal's granted projects; runtime service remains the explicitly
   privileged unscoped reader.
5. R3 outcome serialization sliced the complete JSON string at 12,000
   characters, which could persist invalid JSON. Result, diagnostic, and
   evidence fields are now bounded before serialization, preserving a valid
   durable JSON outcome for deterministic R4 consumption.

## Invariant Verification

| Invariant | Evidence | Result |
|---|---|---|
| Chief activation requires Chief Engineer | `tests/test_v2_live_dispatch.py::test_product_owner_cannot_start_chief_turn` | Verified |
| Product Owner impersonation rejected | Same test and runtime identity authorization | Verified |
| Project isolation | Protocol grant filtering test added in `test_v2_live_dispatch.py` | Verified |
| Disabled by default and explicit authorized enablement | R1 claim gates and protocol control tests | Verified |
| Canonical origins and replay idempotency | R1 duplicate-origin tests; coordinator idempotency test | Verified |
| Duplicate wakeup prevention | Coordinator lock, pending wakeup, and origin uniqueness | Verified |
| Finite capacity and independent workers | R1 capacity tests and process runtime tests | Verified |
| Post-commit scheduling and startup discovery | Coordinator event hook, startup scan, wakeup tests | Verified |
| Exact session identity before delivery | R2 adapter tests and R1 session durability tests | Verified |
| Durable send intention and physical lease fence | R1 dispatch gates plus coordinator lease re-read | Verified |
| Project/ownership/revision/stop eligibility at dispatch | `mark_sending` gates and new unarmed-fence test | Verified |
| Stop racing with dispatch | Coordinator dispatch lock and ledger terminal gates | Verified |
| Generation fencing and ambiguous no-resend | R1 stale-generation and R2 ambiguous-delivery tests | Verified |
| Observation timeout is not false failure | R2 observation timeout test | Verified |
| Uncertain cancellation retains capacity | R2 cancellation uncertainty test and coordinator stop path | Verified |
| Restart observes existing sessions | 12 process tests, including crash/restart reattachment | Verified |
| Durable bounded result for R4 | New valid-JSON outcome test; activation restart durability tests | Verified |
| Read-only operations do not invoke inference | Protocol/read tests and adapter observation contract | Verified |
| No paid fallback | R2/R3 configuration and cost policy tests; no external route | Verified |

No R4 action processing was implemented. Results remain activation-bound JSON;
R4 must validate the exact activation identity, principal, role, project,
responsibility, and revision before applying any typed action.

## Added Coverage

- Fence failure retires an unarmed claim without delivery and releases capacity.
- Startup retires a claimed activation with no persisted session.
- Large execution observations remain bounded and valid JSON.
- Unscoped activation listing respects project grants.
- Existing R1/R2 process coverage was rerun after environment restoration.

## Cost-First Compliance

| Principle | Status and evidence |
|---|---|
| 1 | Implemented and verified: SQLite gates, scheduling, recovery, and tests are deterministic; no inference is used by reads or recovery. |
| 2 | Implemented and verified by binding: R3 accepts configured local endpoint/model bindings only; R2 local adapter tests pass. |
| 3 | Architecturally supported but not implemented: external invocation remains outside R3 and is not accepted by its adapter. |
| 4 | Implemented and verified: hermetic and process suites run without external credentials or live model services. |
| 5 | Implemented and verified: no paid fallback or automatic external invocation exists. |
| 6 | Implemented and verified: responsibility mutations and explicit controls coalesce wakeups; startup scan is bounded recovery, not model polling. |
| 7 | Deferred to R4/R5: R3 preserves finite slots but does not batch model decisions. |
| 8 | Implemented and verified: exact instructions and outcomes are bounded and digest-bound. |
| 9 | Implemented and verified: canonical origins, single delivery, ambiguous retention, lease fencing, and no automatic resend are tested. |
| 10 | Implemented and verified: endpoint/model are server-owned binding data, separate from workflow state. |
| 11 | Deferred to future routing: R3 performs no model selection or fallback. |
| 12 | Partially implemented: supplied usage and duration/outcome linkage persist; verified-output accounting is later work. |
| 13 | Implemented and verified: project/principal capacity and existing cost-policy disablement are finite and tested. |
| 14 | Implemented and verified: slow execution, observation timeout, and ambiguity never trigger escalation or model switching. |
| 15 | Implemented and verified: 743-test full regression, 12 process tests, focused new race/fence/durability coverage, and documented limitations. |

## R4 Readiness

R3 is ready for R4 from the verification scope: all critical invariants listed
above pass, process integration passes, and no unresolved R3 blocker remains.
R4 must still enforce typed action validation and exact durable identity checks;
this verification intentionally does not implement those actions.
