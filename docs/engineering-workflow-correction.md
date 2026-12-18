# Engineering Control Center workflow correction

## Production incident

EngineeringSandbox (`proj-e8a012a51c89`) accepted the objective on 2026-12-17 at 23:06:13 UTC. Activation `act-821d5251aa97460e9f3dded2c1ba502f` completed at 23:06:48 UTC. The exact recorded 3,110-character output proposed `create_milestone` but was missing the outer closing brace. Replaying the strict parser against the read-only durable result failed at EOF. There is no evidence that the latest activation hit the token limit. The preceding Chief activation failed separately.

Runtime events 24 and 25 record model completion and rejected action processing, respectively. Receipt `act-821d5251aa97460e9f3dded2c1ba502f:0` is `invalid` / `rejected`, with `action output is not JSON`. No lifecycle mutation landed. After deployment, the project still had two activations, one rejected receipt, zero milestones, zero tasks, zero responsibilities and zero engineering communications. No request was replayed and no historical rows were edited.

The trial-local S1 gateway requests JSON-object output and disables thinking for decision-only Chief and Manager turns within the existing token budget. Worker tool requests stay unchanged. The runtime still validates exactly one complete action, its schema, authority and revision. The Product Owner activation list now joins the project-scoped durable action receipt, without using model status to infer action success. The dashboard uses existing task, review, integration and acceptance records; its polling does not create work.

## Deployment and verification

- Deployed to `dab-trial-runtime`, `dab-trial-dashboard`, and the trial-only S1 runner and proxy on thor128. Source bases: runtime `1a6e2a9`, dashboard `3267279`, with local changes. Exact installed hashes and pre-deploy file/SQLite backups are in `/opt/dab-trial/rollback-workflow.9WWRB2AS/`. Both pre-deploy snapshots passed SQLite integrity checks; no schema migration was required. Rollback is file restoration and restart, not database restoration.
- Authenticated deployed dashboard verified the original Chief rejection, explanation for the absent milestone, and draft, focus, selection and expanded-record stability across refresh. Evidence: `/tmp/opencode/dab-workflow-deployed/`.
- The first disposable live run created the milestone and reached two reviewed deliverables, but reproduced the missing outer brace on Manager consolidation. Enabling structured output for both decision roles allowed the next real-model run to complete Chief and Manager actions, run both Workers, review and consolidate, verify and land both tasks, and record `awaiting_operator_acceptance` with evidence revision 1. The second browser harness stopped watching at transient `v2_landing`; the saved records confirm both integrations subsequently merged. Screenshots and durable records: `/tmp/opencode/dab-real-browser-_uiokcbr/`. The corrected harness waits through landing.
- The corrected harness subsequently caught a different Manager failure: syntactically valid JSON with an object where `proposed_verification` expects a list of strings, and submission IDs supplied as decision IDs. It correctly failed closed. This is a remaining end-to-end reliability blocker, not a failure of the JSON constraint. Evidence: `/tmp/opencode/dab-real-browser-fmu566vw/`.
- Authenticated Chromium accepted an exact evidence revision in a separate populated, deterministic fixture and verified the draft stayed intact through refresh before the operator decision. Screenshot: `/tmp/opencode/dab-workflow-deployed/acceptance-mutated.png`. This is UI acceptance evidence, not a claim of acceptance on either real-model project. The runtime regression suite passed 772 tests (4 skipped); the default dashboard suite passed 54 tests (10 skipped), and the separate opt-in acceptance test passed.
- EngineeringSandbox remains idle and blocked at the rejected objective. The Product Owner can inspect the failure and explicitly issue a bounded replacement instruction. The production project also lacks a configured delivery target and verification command, and automatic integration was not enabled; review delivery settings before expecting automatic verified landing. Human acceptance was not changed.

## Cost-first compliance for this change

| Principle | Status and evidence |
| --- | --- |
| 1 | Implemented and verified for workspace operations: `organization.js` polls projections; `runtime/protocol.py` reads receipts directly. |
| 2 | Implemented and verified for the trial: Chief, Manager and both Workers used the existing local endpoints in the disposable live run. |
| 3 | External authorization and budgets unchanged; no external engineering execution was configured or used in the trial. |
| 4 | Implemented and verified for browsing: deployed Chromium read and explained historical state without initiating inference. |
| 5 | Preserved: the update added neither external inference nor paid fallback. |
| 6 | Preserved: dispatch remains driven by existing durable handoffs; polling reads only. |
| 7 | Existing event batching unchanged; this correction does not add batching. |
| 8 | Preserved: existing isolated role context and token bounds are unchanged; the activation receipt adds structured outcome data only to the Product Owner read. |
| 9 | Partially implemented: request identifiers and existing claim uniqueness are preserved; UI suppresses repeated sends while active. Rejected outputs are not retried automatically. |
| 10 | Preserved: the adapter and configured endpoints remain in place. JSON decoding is requested by the trial gateway, not assumed from arbitrary providers. |
| 11 | Routing policy unchanged; no lowest-cost model comparison was part of this correction. |
| 12 | Durable elapsed times, outcomes and verified outputs are recorded; trustworthy token or spend data were not available for the isolated live run. |
| 13 | Budget controls unchanged; S1 request output remains bounded at 4,096 tokens. |
| 14 | Preserved: no model escalation was introduced. |
| 15 | Implemented and verified at the tested seams: strict validation, browser regressions and the disposable real-runtime evidence described above. |

## Bounded decision correction

Confined Chief and Manager turns now use a compact typed action schema, an example, and the records bound to the decision. The trial-local gateway still requests JSON-object constrained decoding. The full action schema and authority checks are enforced by the runtime; the gateway's JSON mode is not full schema-constrained decoding. The Worker tool path and model routes are unchanged.

Manager consolidation can map required scope labels to exact accepted task IDs. The runtime resolves them to the accepted submission and decision records in the bound milestone, checks the resolved records still match the dispatched snapshot, and invokes the same consolidation command. A deliverable review decision is keyed by its submission ID in this ledger; that key is not the review responsibility ID or Chief package decision ID. `proposed_verification` is descriptive `list[str]` data only and does not set the execution command.

For a correctable rejection, a new isolated activation uses the same role, principal, model, project, responsibility revision, and original decision snapshot. Each chain is limited by its origin key to two correction activations. Each validation receipt and completed response is retained separately. Successful actions, failed or ambiguous model executions, and authorization/fencing conflicts do not trigger more inference. Existing terminal receipts are not replayed at startup; a correction interrupted by restart needs operator inspection. No schema migration is required.

### EngineeringSandbox delivery approval

The intact delivery branch for project `proj-e8a012a51c89` is `refs/heads/delivery` at `b8b0ecd`, separate from the checked-out `sandbox` branch. Its tree currently contains only `README.md`. For a standard-library Python application with tests under `tests/`, the proposed operator-owned command is:

```sh
/usr/bin/python3 -B -c 'import sys, unittest; suite = unittest.defaultTestLoader.discover("tests"); sys.exit(not (suite.countTestCases() and unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful()))'
```

The S1 verifier executes an argv rather than a shell command and bounds the verifier unit to 20 seconds. The command fails without a discoverable, nonempty passing test suite. The first independently landable Python change must include its tests, because verification runs before each landing as well as against the final tip. This command is proposed, not applied or verified against an existing application. Once the Product Owner explicitly approves the target and policy, the existing runtime-service `v2_configure_integration` operation can bind the branch and command before a first milestone; only then opt in to autonomous integration through the operator control. Do not submit the historical objective as part of setup. Manual acceptance of exact evidence remains mandatory.

### Cost-first check for bounded correction

| Principle | Disposition and evidence |
| --- | --- |
| 1 | Preserved: reference resolution, receipts, scheduling and dashboard projection are deterministic. |
| 2 | Implemented on the confined local routes (`organization_live.py`; disposable S1 browser harness). |
| 3 | External authorization and budgeting unchanged; no external invocation. |
| 4 | Correction uses existing local bindings and does not require external credentials. |
| 5 | No automatic paid fallback. |
| 6 | Correction is driven by a completed output rejection, not a poll. |
| 7 | Existing handoff batching unchanged; related validation errors can be included in one correction. |
| 8 | Reuses one bounded decision snapshot, without copying a worker transcript or previous model output into the prompt. |
| 9 | The activation origin key and existing command checks prevent duplicate sends and mutations; exhaustion has no automatic follow-up. |
| 10 | Role binding and model configuration remain server-owned and provider-specific transport is unchanged. |
| 11 | Lowest-cost model selection was not added; no change of route/model during correction. |
| 12 | Attempt count, receipts, activation timing and verified delivery evidence are durable; no new spend or token measurement. |
| 13 | Existing output and runtime bounds retained; two correction turns at most. |
| 14 | No escalation to a different model on rejection or slowness. |
| 15 | Typed validation and acceptance fencing remain in place; deterministic cases exercised in `test_organization_live_prompt.py`, `test_v2_agent_actions.py`, and `test_organization_workflow.py`. |
