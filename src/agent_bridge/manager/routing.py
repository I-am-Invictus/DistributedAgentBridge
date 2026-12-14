"""Cost-aware model-selection policy (Phase 4E brief §10).

A deliberately simple, deterministic, explainable policy: prefer the
lowest-cost execution tier capable of meeting the engineering requirement.

Tier ladder (cheapest first):

1. ``deterministic``     — runtime software; no LLM at all.
2. ``local_worker``      — local implementation worker.
3. ``local_manager``     — local engineering manager.
4. ``external_authorized`` — optional, explicitly authorized external model.
5. ``principal``         — optional higher-capability principal engineer
   (manual packet exchange; never an automatic API call).

Rules encoded here:

- Monitoring, scheduling, and dependency tracking are always ``deterministic``
  (principle 1: no LLM for deterministic operations).
- ``external_authorized`` is **never** returned by automatic selection: it
  requires explicit authorization through
  :meth:`~agent_bridge.manager.cost.BudgetTracker.authorize_external`.
- There is no latency/slowness input anywhere in this module: a cheaper model
  being slower can never trigger escalation (principle 14 — structurally,
  not by convention).
- Quality signals (risk, verification evidence, repeated failures) are the
  only inputs that can raise the tier.

No LLM is used to make routing decisions, and no speculative benchmarking or
dynamic routing exists (Phase 4E brief §10).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

#: Execution tiers, cheapest first (Phase 4E brief §10). Closed set.
EXECUTION_TIERS: tuple[str, ...] = (
    "deterministic",
    "local_worker",
    "local_manager",
    "external_authorized",
    "principal",
)

#: Work kinds the router understands (closed set; extensible without
#: architectural change — principle 10).
WORK_KINDS: tuple[str, ...] = (
    "monitoring",
    "implementation",
    "management",
    "architecture",
    "critical_review",
    "milestone_acceptance",
    "escalation",
)

#: Risk levels (deterministic classification lives in
#: :mod:`agent_bridge.manager.integration_auth`).
RISK_LEVELS: tuple[str, ...] = ("routine", "elevated", "high")

_TIER_RANK: dict[str, int] = {tier: i for i, tier in enumerate(EXECUTION_TIERS)}

#: Work kinds that always require the principal engineer (high-value
#: decisions; Phase 4E brief §3). Manual packet exchange — not an API call.
_PRINCIPAL_WORK_KINDS = frozenset(
    {"architecture", "critical_review", "milestone_acceptance", "escalation"}
)


@dataclass(frozen=True)
class RoutingRequest:
    """One routing decision's inputs. Deterministic fields only — there is
    deliberately no timing/latency field (principle 14)."""

    work_kind: str
    risk: str = "routine"
    #: True when independent verification evidence already exists for the
    #: work (a raised tier on missing evidence is a quality signal, not a
    #: cost signal).
    verification_available: bool = False
    #: Number of prior failed attempts (repeated failures are a quality
    #: signal that may justify a higher tier).
    failed_attempts: int = 0


@dataclass(frozen=True)
class TierSelection:
    """The explainable outcome of one routing decision."""

    tier: str
    reason: str

    @property
    def is_automatic(self) -> bool:
        """True when the runtime may act on this selection without an
        operator: ``principal`` selections are manual packet decisions and
        ``external_authorized`` requires explicit budget authorization."""
        return self.tier in ("deterministic", "local_worker", "local_manager")


class ModelSelectionPolicy:
    """Deterministic, configurable lowest-capable-tier selection."""

    def __init__(self, max_automatic_tier: str = "local_manager") -> None:
        if max_automatic_tier not in EXECUTION_TIERS:
            raise ValueError(
                f"unknown max_automatic_tier {max_automatic_tier!r}; "
                f"expected one of {', '.join(EXECUTION_TIERS)}"
            )
        self._max_automatic_rank = _TIER_RANK[max_automatic_tier]

    @property
    def max_automatic_tier(self) -> str:
        return EXECUTION_TIERS[self._max_automatic_rank]

    def select(self, request: RoutingRequest) -> TierSelection:
        """Select the lowest-cost tier capable of the requested work.

        Raises :class:`ValueError` for unknown work kinds or risk levels —
        routing is fail-closed, never defaulted to a more expensive tier.
        """
        if request.work_kind not in WORK_KINDS:
            raise ValueError(
                f"unknown work_kind {request.work_kind!r}; "
                f"expected one of {', '.join(WORK_KINDS)}"
            )
        if request.risk not in RISK_LEVELS:
            raise ValueError(
                f"unknown risk level {request.risk!r}; "
                f"expected one of {', '.join(RISK_LEVELS)}"
            )

        # Principle 1: deterministic operations never involve an LLM.
        if request.work_kind == "monitoring":
            return TierSelection(
                "deterministic",
                "monitoring/scheduling is deterministic runtime work; no "
                "model invocation is permitted or needed",
            )

        # High-value decisions and quality-signal failures go to the
        # principal engineer via manual packets — never an automatic call.
        if request.work_kind in _PRINCIPAL_WORK_KINDS or request.risk == "high":
            return TierSelection(
                "principal",
                f"work_kind={request.work_kind!r} risk={request.risk!r} is a "
                "high-value decision reserved to the principal engineer "
                "(manual packet; no automatic external invocation)",
            )
        if request.failed_attempts >= 3:
            return TierSelection(
                "principal",
                "repeated implementation failure after bounded local attempts "
                "exceeds local capability; principal review required",
            )

        # Otherwise: the lowest local tier capable of the work.
        tier = "local_worker" if request.work_kind == "implementation" else "local_manager"
        if _TIER_RANK[tier] > self._max_automatic_rank:
            # The configured automatic ceiling is below the capable tier:
            # the work is not auto-routed; it goes to the principal's manual
            # packet queue (never silently to a paid external model).
            return TierSelection(
                "principal",
                f"capable tier {tier!r} exceeds configured "
                f"max_automatic_tier {self.max_automatic_tier!r}; routed to "
                "the principal engineer's manual packet queue",
            )
        return TierSelection(
            tier,
            f"work_kind={request.work_kind!r} risk={request.risk!r} is within "
            f"the lowest-cost capable local tier ({tier})",
        )

    def explain(self) -> str:
        """A short human-readable explanation of the active policy."""
        return (
            f"tiers: {' < '.join(EXECUTION_TIERS)}; automatic selections are "
            f"capped at {self.max_automatic_tier!r}; external_authorized is "
            "never selected automatically (requires budget authorization); "
            "no latency input exists, so slowness never escalates a tier"
        )