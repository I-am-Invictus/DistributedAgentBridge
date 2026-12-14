"""Phase 4D — local engineering-manager layer.

A model-agnostic, event-driven engineering manager sits above the persistent
runtime daemon (Phase 4C) and the durable task layer (Phase 4B). It is invoked
*only* for meaningful engineering decisions — never by periodic polling — and
is reached exclusively through the replaceable :class:`~agent_bridge.manager.
adapter.ManagerAdapter` seam (Phase 4A §7.2, §9).

Design invariants (Phase 4A §7.2, §9; cost-first orchestration):

- The manager is **never continuously active**: between debounced event batches
  it does not exist as a running session (:mod:`.dispatcher`, :mod:`.
  opencode_adapter`).
- Every invocation is **stateless-per-batch**: a fresh session per batch, the
  persistent state lives in SQLite, not in a conversation (§9.2).
- Decisions are **structured and validated** at the boundary; the manager's
  free-text reasoning is persisted only as a short rationale (§9.1).
- Decisions are applied **exactly once** under redelivery: a deterministic
  ``batch_id`` plus a UNIQUE decision record make replay idempotent (§8.4).
- The manager **prepares** escalations (fingerprint, dedupe, deterministic
  severity); principal-packet rendering and resolution stay in Phase 4E (§10).
- Deployment details (manager server URL, model, ports) enter only via
  configuration, never hardcoded (:mod:`agent_bridge.config`).
"""

from .models import (
    EscalationRequest,
    EscalationRecord,
    IntegrationDirective,
    ManagerDecision,
    ManagerPacket,
    ReviewItem,
    ReviewVerdict,
    TaskDelta,
    TaskSubmission,
)

__all__ = [
    "EscalationRequest",
    "EscalationRecord",
    "IntegrationDirective",
    "ManagerDecision",
    "ManagerPacket",
    "ReviewItem",
    "ReviewVerdict",
    "TaskDelta",
    "TaskSubmission",
]