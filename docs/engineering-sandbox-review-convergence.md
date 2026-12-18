# EngineeringSandbox review convergence

This change resumes project `proj-e8a012a51c89`, milestone
`ms-a3bdf02e63f94b04959da5b9b424cd18`; it is not evidence of delivery or acceptance.

- Historical review feedback quotes the runtime's 800-character excerpts. The
  full submission summaries existed in the ledger, and both Workers reused
  their original commits. No independent verification or file inspection was
  recorded for those historical reviews. The exact historical prompts were
  not retained; the excerpt behavior was reconstructed from source and receipts.
- Worker A's original revision-3 activation completed, but its action receipt
  rejected a mistyped responsibility ID. The scheduler correctly refused to
  dispatch the same revision again on its own. Retrying the exact responsibility
  with runtime-bound identity produced an applied submission. No dependency
  on Worker B and no project suspension blocked that retry.
- Review verifier execution `0d9adf81ee399d6aa75fe9bb9112096f` tested Candidate
  B `836dab9eafaa6bfb7b80064868ae1ae168999d9f` together with Candidate A
  `cdc8e8d3f7be11f739b5c499dc516379bd8f9ebc`. The configured command exited
  1: 27 tests, 7 errors. B's config fixtures submitted a literal `api_key`,
  rejected by A's environment-only config contract. B called a module-level
  `check_endpoint`, while A implemented it on `EndpointClient`. B's original
  dashboard default checker made the same incorrect import. The README also
  used the incompatible configuration fields, and the original dashboard
  accepted arbitrary `--host` values despite the loopback-only requirement.
- The Product Owner's one extra revision for B was recorded by
  `v2_grant_correction_revision` on B's exact exhausted submission. The Manager
  then issued a real correction against the failed test evidence. The grant
  did not make a review decision, reset counters or add a second assignment.

## Cost-first compliance

| Principle | Disposition and evidence |
| --- | --- |
| 1 | Implemented and verified: Git provenance, preview verification, grant and budget projection are deterministic (`organization_live.py`, `organization_live_prompt.py`, `organization.py`). |
| 2 | Implemented and verified in the production continuation: existing S1 `qwen4-35b-a3b` routes handled the Manager and Worker actions. |
| 3 | Preserved; no external invocation or budget authority added. |
| 4 | Verified for this continuation using the existing local routes only. |
| 5 | Preserved; no paid fallback added. |
| 6 | Preserved: previews run on review dispatch or explicit operator retry, not dashboard polls. |
| 7 | Partially implemented: one candidate-set preview supplies checks for the review; no new inference batching. |
| 8 | Implemented and verified: production used bounded Git/test excerpts with exact bindings and original criteria, with optional material removed before exceeding the existing prompt limit. |
| 9 | Implemented and verified for the resumed work: unchanged assignment identity and retry origin, cached secure verification journal for exact inputs, no extra Worker run asking to restore omitted summary text. |
| 10 | Preserved: role/model routing remains configured, not hardcoded. |
| 11 | Not changed; no comparative model routing introduced. |
| 12 | Partially implemented: durable execution IDs, verifier exit codes and review results are available; no new token or spend accounting. |
| 13 | Preserved: no budget or execution-time increases; the one correction grant is a project-scoped lifecycle decision. |
| 14 | Preserved: retries stay on the existing role/model; no slow-turn escalation. |
| 15 | Partially implemented: regression and authenticated Chromium checks passed, and the real candidate check exposed defects; software delivery still requires successful trusted verification and manual acceptance. |
