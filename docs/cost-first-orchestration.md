# Cost-First Orchestration — Canonical Architectural Requirements

**Status:** Authoritative. These are primary system design requirements, not
guidelines. They apply to **all current and future implementation phases** of
DistributedAgentBridge.
**Origin:** Canonical requirements provided by the project owner during
Phase 4C (2026-12-13). Preserved verbatim below.
**Companion:** Per-phase compliance is reported in each phase's results
document. Phase 4C mapping: `docs/phase-4c-results.md` §3.

---

## 1. Purpose

Cost minimization is a primary system design requirement for
DistributedAgentBridge.

The system must optimize for **verified engineering output per dollar** rather
than maximum model utilization, token throughput, or development speed.

---

## 2. The 15 canonical principles

The following are the original 15 canonical principles. They are authoritative
architectural requirements.

1. All deterministic operations must execute without LLM inference.
2. Prefer local inference for all engineering work that local models can
   complete reliably.
3. External model invocation must be optional, explicitly authorized, and
   budget-controlled.
4. The system must remain fully operational when external model credentials,
   subscriptions, quotas, or API access are unavailable.
5. No automatic paid API consumption is permitted by default.
6. Manager and principal engineer invocations must be triggered by meaningful
   engineering events, not periodic polling.
7. Batch related engineering decisions and completion events to minimize
   unnecessary model invocations.
8. Provide compact, task-specific context instead of repeatedly transmitting
   complete project histories, worker transcripts, or large unchanged files.
9. Prevent duplicate execution, redundant investigations, unnecessary retries,
   and repeated escalation of unchanged problems.
10. Support interchangeable model providers and configurable model selection
    without requiring architectural changes.
11. Future model routing must prefer the lowest-cost model capable of
    satisfying the task's quality requirements.
12. Track external model invocations, token consumption where available,
    estimated cost, quota consumption where available, local execution
    duration, rework, and verified engineering output.
13. Support future configurable hard spending limits, escalation budgets, and
    external inference disablement.
14. Never automatically escalate to a more expensive model solely because a
    cheaper model is slower.
15. Preserve engineering quality, correctness, and regression verification.
    Cost savings that produce defective implementations or excessive rework
    are not acceptable.

---

## 3. Default operating profile: Economy Hybrid

The default future operating profile is **Economy Hybrid**:

- The **deterministic runtime** handles all monitoring and scheduling.
- **Local models** perform routine engineering management and implementation.
- **External frontier models** are used selectively for high-value engineering
  decisions.
- **Automatic paid API invocation is disabled by default.**
- **Local-only operation remains fully supported.**

Phase 4C delivers the first pillar of this profile: a deterministic runtime
daemon that performs all scheduling, monitoring, and recovery with **zero LLM
inference** (principles 1, 4, 5). The remaining pillars — local-model
management, selective frontier escalation, and budget control — are the
subject of later phases (4D/4E) and are governed by the principles below.

---

## 4. Compliance requirements (binding on future phases)

Every future implementation phase **must**:

1. **Consult this document** before designing or implementing.
2. **Report compliance** with each applicable principle, using one of the
   statuses in §5.
3. **Provide supporting implementation references** (source file, test, or
   captured command output). **Do not claim compliance without evidence.**
4. **Not expand scope** beyond the phase's brief in order to satisfy a
   principle prematurely; a principle may be recorded as
   "architecturally supported but not implemented" or "deferred" instead.

Compliance reporting lives in each phase's results document
(e.g. `docs/phase-4c-results.md` §3). This document is the single source of
truth for the requirements; results documents record per-phase status.

---

## 5. Status vocabulary

Each principle is mapped to exactly one status:

| Status | Meaning |
| --- | --- |
| **Implemented and verified** | The behavior exists in code and is covered by a test or captured evidence. |
| **Partially implemented** | Some aspects exist and are verified; the remainder is not built. |
| **Architecturally supported but not implemented** | The design/interfaces allow it, but no behavior is built yet. |
| **Deferred to a specific future phase** | Explicitly scheduled for a named later phase (e.g. 4D/4E). |
| **Unsupported or requiring an architectural change** | Not achievable within the current architecture; would need redesign. |

---

## 6. Phase 4C compliance

See `docs/phase-4c-results.md` §3 for the per-principle status mapping and
supporting references. Summary: the deterministic runtime satisfies the
inference-free, credential-independent, no-automatic-paid-consumption,
compact-context, and duplicate-dispatch-prevention principles; model-routing,
budget-control, and cost-tracking principles are architecturally supported or
deferred to Phase 4D/4E, which are explicitly out of Phase 4C scope.

---

## 7. Relationship to other documents

- `docs/phase-4a-hierarchical-orchestration.md` — the orchestration design
  this document constrains; cost considerations there (§6.2, §8, decision D5)
  are subordinate to these 15 principles.
- `docs/runtime-daemon.md` — the Phase 4C runtime deployment/operations doc.
- `docs/architecture.md` §1 — model-agnostic core (supports principle 10).
- `AGENTS.md` — persistent agent instructions; references this document as a
  binding requirement for all future work.