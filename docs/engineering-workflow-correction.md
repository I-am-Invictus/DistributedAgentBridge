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
