# Repository readiness

For the trial runtime, install `deploy/repository-readiness.conf` as a runtime
unit drop-in and create `/var/lib/dab-managed-repositories` owned by the runtime
user and group, mode `0750`. The dashboard does not create or own repositories.
The runtime initializes a managed repository with an empty baseline commit and
a delivery branch separate from its checked-out bootstrap branch. Registration
neither enables execution nor starts inference.

External registration requires an approved path and an explicit local delivery
branch. Runtime checks use the service identity and namespace. In secure
execution they use the hardened Git environment, which excludes system and
global Git trust configuration. A foreign-owned or unsupported repository must
be prepared as a standalone runtime-owned copy; no blanket trust exception is
installed. The delivery ref must be committed and not checked out. The probe
checks effective read and write access without writing Git objects or refs.

Before claiming a secure Worker turn the scheduler runs the same readiness
checks. Repository failures are recorded against the exact assignment, before
starting a Worker. The Product Owner can recheck the recorded repository, not
an arbitrary path. A successful recheck requests ordinary scheduling only if
project activation is enabled and execution is not suspended. Existing claims,
review, integration verification, and Product Owner acceptance remain gated.

## Cost-first evidence

| Principle | Disposition |
| --- | --- |
| 1 | Verified: registration/recheck and diagnostics are deterministic (`test_project_provisioning.py`, `test_organization_workflow.py`). |
| 2 | Existing local Worker binding remains the only route selected by the workflow. |
| 3 | External authorization and budgets unchanged. |
| 4 | Readiness checks run without a model credential. |
| 5 | No automatic paid fallback added. |
| 6 | Recheck is explicit and uses the existing event-driven scheduler; UI polling reads projections. |
| 7 | Existing handoff batching unchanged. |
| 8 | No model prompt context added. |
| 9 | Existing activation claims deduplicate dispatch; recheck is request-idempotent. |
| 10 | Models and provider adapters unchanged. |
| 11 | Model selection unchanged; no comparison performed. |
| 12 | Durable preflight evidence added; no new accounting metric. |
| 13 | Existing execution and budget policy unchanged. |
| 14 | No routing escalation. |
| 15 | Delivery verification/acceptance unchanged; readiness does not certify a deliverable. |
