# V2 T2 recovery: production cutover blocked

**NOT DEPLOYED — READINESS GATE FAILED.** The EngineeringSandbox trial was not initiated. No production instruction, credential provisioning, migration, service restart, or database write was performed. No real model was invoked. The original checkout, unrelated branches and worktrees, historical records, ForgeCAD, interactive OpenCode, and shared inference configuration were left alone.

## Revisions and scope

Fetched branch tips matched runtime `066189ca26be962ee0854a5476da757f87be390a` and dashboard `8305a9a189bf375e5c4a6c7bd0074a2852305a13`. The prior T2 report was reviewed from the separate T2 worktree; current service metadata, mount namespace IDs, credential file mode, Git topology, and fixture behavior were checked independently. Recovery changes are on separate development branches, not released successors:

| Branch | Verified code revision | Scope |
| --- | --- | --- |
| `fix/t2-recovery-runtime` | `3e4f4e6` | Live Worker actions must use the recorded assignment base and repository. VerifiedGit rejects newly introduced nonregular entry modes using raw Git diff metadata. Acceptance projections join decisions to exact evidence revisions. |
| `fix/t2-recovery-dashboard` | `8bb75ca` | Exact evidence verdict displayed in the collapsed summary, explicit revision-scoped Chromium assertions, versioned service-worker assets, and private server-side V2 credential-file loading. |

No integration into `feature/milestone-v2` or `feature/engineering-control-center` was performed. The partial changes do not constitute a production release candidate.

## Blocking boundaries

| Original blocker | Disposition and exact remaining work |
| --- | --- |
| A: Production role registration | Blocked. Normal runtime startup loads principals but does not build the live execution bindings. Add validated server-side registration with explicit project and endpoint ownership, and prove that restarts cannot retarget existing activations. Do not register the existing shared-UID endpoints as isolated roles. |
| B: Chief invocation | Partial. Dashboard server accepts separate owner and Chief token files and checks file ownership/mode, exact configured project selection, and credential separation. No production credential has been provisioned; file permissions alone cannot defend against a same-UID process. Provision only under a separate dashboard identity and retain runtime authorization as the source of truth. |
| C: Role isolation | Failed on the current service layout. Runtime and engineering services use the same account, and the runtime, both Workers, Manager, and interactive OpenCode shared a mount namespace on inspection. A mode-0600 file owned by that account is not an OS boundary. No four-role confined topology or role-denial matrix was established. |
| D: Delivery Git isolation | Failed on the current execution path. The assignment implementation still creates linked worktrees sharing the authoritative Git metadata. Exact base and entry-mode validation are defense in depth, not independent candidate repositories or a bounded transfer protocol. |
| E: Verification | Failed on the current path. Both V2 verification entry points still call the legacy subprocess runner under the runtime UID, with non-Git environment variables inherited. An independent identity, disposable checkout, authenticated executor boundary, and runtime-bound completion evidence are missing. |
| F: Browser acceptance | Passed in isolation. The original broad locator passed on one fresh baseline run; the exact-record regression demonstrated an actual collapsed-panel visibility failure on baseline after a successful response. Fixed by surfacing the recorded verdict in the summary and preserving detailed notes below. The test requires a visible verdict, removal of the exact form, and the exact accepted evidence and feedback from the projection. No timeout increase. |
| G: Live model validation | Blocked behind C, D, and E. No sessions started; no action, cancellation, token, concurrency, or cold-load observations. Earlier listener and SSH-route evidence does not establish Worker B inference independence. |

The boundary for resumption is: runtime owns credentials, activation fencing, delivery Git, verification orchestration, and evidence; dashboard owns separate server-only operator and Chief credentials; model execution gets only a per-role endpoint, session store, allowed network route, and the explicitly provisioned project context. Workers need private Git metadata with no writable linkage to delivery. Export only a bounded candidate transfer to a trusted quarantine importer, bind it to activation, assignment revision, base and file scope, and validate it before the existing VerifiedGit integration. The verifier must receive only the exact disposable revision, an authorized command, and allowed build resources, with a default-deny network policy, bounded resources/output, and an actual terminal result.

### Host experiment

On `thor128` (ARM64, systemd 255) a disposable system-manager transient service verified positive and negative OS primitives: separate `DynamicUser` UID, hidden host home and host `/tmp` workspace, writable private temporary file, clean `PATH`/`LANG` environment, and IPv4 socket creation rejected with `EAFNOSUPPORT`. The unit used `ProtectHome=yes`, `ProtectSystem=strict`, `PrivateTmp=yes`, `PrivateNetwork=yes`, `ProtectProc=invisible`, `NoNewPrivileges=yes`, and bounded tasks, memory, and runtime. Unprivileged `bwrap --unshare-all` failed initializing loopback on this host. The systemd probe is not evidence of four-role confinement, resource exhaustion behavior, or an integrated verifier. No production secrets were read by probes.

## Verification

| Run | Collected | Passed | Failed | Skipped | Deselected |
| --- | ---: | ---: | ---: | ---: | ---: |
| Complete runtime, isolated editable installation | 753 | 753 | 0 | 0 | 0 |
| Dashboard with Control Center and D2 opt-ins | 48 | 46 | 0 | 2 | 0 |
| Control Center plus simulated autonomous Chromium against both changed source trees | 5 | 5 | 0 | 0 | 0 |
| Node service-worker tests | 4 | 4 | 0 | 0 | 0 |

Runtime coverage includes process-daemon tests, the deterministic autonomous workflow, integration, and acceptance. Both parent and subprocess imports were checked against the intended isolated sources. `node --check` on the changed JavaScript and `git diff --check` passed. Evidence: `/tmp/opencode/t2r-runtime-regression.out`, `/tmp/opencode/t2r-dashboard-regression.out`, `/tmp/opencode/t2r-cc-exact-red.out`, and the disposable Chromium screenshots in `/tmp/opencode/t2r-cc-successor-screenshots` and `/tmp/opencode/t2r-d2-successor-screenshots`. These are not production screenshots.

Of the seven previously skipped browser cases, all four Control Center cases and the D2 autonomous case ran. `test_live_preview_views_and_controls` requires `DAB_PREVIEW_ROOT` with the separate disposable preview topology and did not run. `test_single_local_chief_connectivity` requires `DAB_PREVIEW_PROMPT=1` and remained gated on isolation; it uses the legacy prompt route and cannot establish V2 transport compliance. The required V2 live Chief probe is also outstanding. The deterministic fixtures still use in-process bindings, linked Worktrees, and the existing test verifier. Neither fixture verifies the proposed production security architecture.

## Cutover gate

| Requirement | Result |
| --- | --- |
| 1. Integrated verified runtime | Blocked: development changes only. |
| 2. Integrated verified dashboard | Blocked: development changes only. |
| 3. Persistent production registration | Blocked: daemon startup integration absent. |
| 4. Secure Chief provisioning | Blocked: file support verified, no production provisioning or UID separation. |
| 5. Four engineering roles registered | Blocked: fixture bindings only. |
| 6. Role credential isolation | Failed: existing execution services share the runtime UID. |
| 7. OS confinement | Failed on existing service layout; transient primitive probe only. |
| 8. Private candidate repositories | Failed: linked Git metadata remains. |
| 9. Controlled transfer | Blocked: no implementation or recovery evidence. |
| 10. Trusted validation | Blocked at transfer boundary; existing action and VerifiedGit checks hardened. |
| 11. Exclusive delivery authority | Failed at OS boundary; VerifiedGit runtime policy alone is insufficient. |
| 12. Confined verification | Failed: candidate-controlled checks still run as runtime. |
| 13. Acceptance regression | Passed in isolated Chromium. |
| 14. Complete runtime regression | Passed for the partial runtime branch. |
| 15. Complete applicable dashboard regression | Blocked: 46 passed, separate preview and live coverage outstanding. |
| 16. Combined autonomous runtime fixture | Blocked: baseline architecture workflow passed; required secure workflow not run. |
| 17. Combined autonomous browser fixture | Blocked: D2 simulation passed; required secure workflow not run. |
| 18. Security denial matrix | Blocked: standalone OS primitive checks only. |
| 19. Four local connectivity probes | Blocked by isolation. |
| 20. Live action contracts | Blocked by isolation. |
| 21. Worker B independence | Blocked: route observation is not execution evidence. |
| 22. Transport and cancellation | Blocked: deterministic coverage is not live evidence. |
| 23. Backup and rollback | Blocked: no cutover backup or rollback test prepared. |
| 24. Trial remains inactive | No trial or production Chief instruction initiated by this assignment; no successor project was prepared. |

No new production URL, backup location, or deployment rollback applies. Do not enable EngineeringSandbox or submit the initial Chief instruction on the strength of these changes. Resume from the isolated role, transfer, and verifier gate, then rerun both combined fixtures and bounded live probes before preparing a deployment or Product Owner handoff.

## Cost-first disposition

1. Deterministic operations: verified by regression without inference.
2. Local models preferred: unchanged; no live capability claim.
3. Explicit budgeted external invocation: not exercised; no new route.
4. Credential independence: deterministic fixtures required no inference credentials.
5. Paid fallback disabled: no invocation or fallback added.
6. Meaningful triggers: unchanged; deterministic fixtures cover explicit start and no automatic subsequent milestone.
7. Batched decisions: unchanged; fixtures exercise package and corrections.
8. Bounded context: unchanged; adapter regressions ran, live limits unverified.
9. No duplicate inference: deterministic delivery/reconciliation tests ran; live recovery not validated.
10. Provider interchange: unchanged; no production endpoint registration verified.
11. Lowest-cost future routing: not assessed.
12. Usage tracking: no live usage measurement.
13. Hard budget controls: unchanged; no new claims.
14. No slow-to-expensive fallback: no route introduced and no live latency experiment.
15. Quality verification: regression counts and limitations recorded above; deployment gate remains failed.
