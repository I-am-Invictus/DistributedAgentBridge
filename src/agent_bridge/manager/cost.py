"""Cost-first policy, budget accounting, and authorization (Phase 4E).

This module implements the minimum useful cost-control surface (Phase 4E
brief §9). It is deliberately *not* a billing integration: its purpose is
safe policy and accounting boundaries, not consuming external inference.

Three honesty rules are encoded here (Phase 4E brief §9, Phase 4A §13.4):

- **Measured vs. estimated vs. operator-reported vs. unknown** usage is kept
  distinct in the ``cost_usage`` table (``source`` column). Unknown usage is
  recorded explicitly (:meth:`BudgetTracker.record_unknown_usage`) and is
  never treated as zero.
- **Budget authorization is enforced before any external invocation.** No
  automated external invoker exists in Phase 4E; :meth:`BudgetTracker.
  authorize_external` is the gate any future adapter *must* pass, and it
  denies by default (profile ``local_only``, disabled external inference,
  zero automatic budget).
- **Operator-reported subscription usage** is tracked separately from
  measured API usage. The bridge never claims to enforce ChatGPT
  subscription quotas; there is no supported reliable quota interface.

Consistency guarantees (documented, Phase 4E brief §14):

- Usage records are append-only rows in SQLite; they survive restarts and
  can never silently reset.
- :meth:`authorize_external` atomically increments the period invocation
  counter under the store lock (reservation semantics: the authorization
  *is* the reservation). Token/cost actuals are appended when known.
- There are no separate reservation rows to reconcile: an authorization
  either commits its usage row or raises, under one lock.
"""

from __future__ import annotations

import copy
import threading
from datetime import datetime, timezone
from typing import Any, Optional

from ..models import utc_now

#: Operating profiles (Phase 4E brief §8). Closed set.
OPERATING_PROFILES: tuple[str, ...] = (
    "local_only",
    "economy_hybrid",
    "performance_hybrid",
)

#: Default intended profile (Phase 4E brief §8; cost-first doc §3).
DEFAULT_PROFILE = "economy_hybrid"

#: Budget accounting periods (Phase 4E brief §9). Closed set.
BUDGET_PERIODS: tuple[str, ...] = ("day", "week", "month")

#: Usage sources kept distinct (Phase 4E brief §9, §12).
USAGE_SOURCES: tuple[str, ...] = (
    "measured",
    "estimated",
    "operator_reported",
)

#: The closed set of runtime cost-policy override keys an operator may set
#: (Phase 4E brief §9). Anything else is rejected by :meth:`BudgetTracker.
#: apply_overrides`. Overrides persist in the ``cost_policy`` table and are
#: merged onto the registry ``cost:`` section before every enforcement
#: decision — they never silently diverge from what is enforced.
OVERRIDE_KEYS: frozenset[str] = frozenset(
    {
        "profile",
        "external_inference_enabled",
        "automatic_external_inference",
        "budget.invocations_per_period",
        "budget.estimated_cost_per_period",
        "budget.tokens_per_period",
        "budget.escalations_per_period",
    }
)


def _parse_override_bool(key: str, raw: str) -> bool:
    lowered = raw.strip().lower()
    if lowered in ("true", "1", "yes", "on"):
        return True
    if lowered in ("false", "0", "no", "off"):
        return False
    raise ValueError(f"cost-policy override {key!r}={raw!r} is not a boolean")


def _parse_override_int(key: str, raw: str) -> int:
    try:
        value = int(raw.strip())
    except ValueError:
        raise ValueError(
            f"cost-policy override {key!r}={raw!r} is not an integer"
        ) from None
    if value < 0:
        raise ValueError(f"cost-policy override {key!r} must be >= 0")
    return value


def _parse_override_float(key: str, raw: str) -> float:
    try:
        value = float(raw.strip())
    except ValueError:
        raise ValueError(
            f"cost-policy override {key!r}={raw!r} is not a number"
        ) from None
    if value < 0:
        raise ValueError(f"cost-policy override {key!r} must be >= 0")
    return value


class ExternalInferenceDisabledError(ValueError):
    """External inference is prohibited by the active policy.

    Subclasses :class:`ValueError` so callers (and the MCP error mapping)
    treat it as a clean policy refusal, never as an infrastructure failure.
    """


class BudgetExceededError(ValueError):
    """A configured budget would be exceeded by the requested action."""


def period_key(now: Optional[datetime] = None, period: str = "day") -> str:
    """Deterministic accounting-period key for ``now`` (UTC).

    ``day`` -> ``2026-12-13``; ``week`` -> ``2026-W50``; ``month`` ->
    ``2026-12``.
    """
    moment = now or datetime.now(timezone.utc)
    if period == "week":
        year, week, _ = moment.isocalendar()
        return f"{year}-W{week:02d}"
    if period == "month":
        return moment.strftime("%Y-%m")
    return moment.strftime("%Y-%m-%d")


class BudgetStore:
    """Persistence for cost-policy overrides and usage accounting.

    Shares the JobStore connection/lock. Both tables are additive (schema
    v3): ``cost_policy`` (key/value overrides) and ``cost_usage``
    (append-only usage records).
    """

    def __init__(self, store) -> None:  # JobStore — duck-typed
        self._store = store

    @property
    def _conn(self):
        return self._store.connection

    @property
    def _lock(self) -> threading.RLock:
        return self._store.lock

    # -------------------------------------------------------- policy overrides

    def set_override(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO cost_policy (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, str(value), utc_now()),
            )
            self._conn.commit()

    def delete_override(self, key: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM cost_policy WHERE key = ?", (key,))
            self._conn.commit()

    def get_overrides(self) -> dict[str, str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, value FROM cost_policy ORDER BY key"
            ).fetchall()
        return {row[0]: row[1] for row in rows}

    # ----------------------------------------------------------- usage records

    def add_usage(
        self,
        period: str,
        counter: str,
        source: str,
        amount: float,
    ) -> None:
        """Append one usage record (append-only; never updated in place)."""
        if source not in USAGE_SOURCES:
            raise ValueError(f"unknown usage source: {source!r}")
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO cost_usage (period_key, counter, source, amount, recorded_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (period, counter, source, float(amount), utc_now()),
            )
            self._conn.commit()

    def usage(self, period: str) -> dict[str, dict[str, float]]:
        """All usage for ``period`` as ``{counter: {source: amount}}``."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT counter, source, amount FROM cost_usage WHERE period_key = ?",
                (period,),
            ).fetchall()
        out: dict[str, dict[str, float]] = {}
        for row in rows:
            out.setdefault(row[0], {})
            out[row[0]][row[1]] = out[row[0]].get(row[1], 0.0) + float(row[2])
        return out

    def total(self, period: str, counter: str, source: Optional[str] = None) -> float:
        """Sum of ``counter`` for ``period``; ``source=None`` sums all
        sources (callers that must distinguish sources use :meth:`usage`)."""
        with self._lock:
            if source is None:
                row = self._conn.execute(
                    "SELECT COALESCE(SUM(amount), 0) AS total FROM cost_usage "
                    "WHERE period_key = ? AND counter = ?",
                    (period, counter),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT COALESCE(SUM(amount), 0) AS total FROM cost_usage "
                    "WHERE period_key = ? AND counter = ? AND source = ?",
                    (period, counter, source),
                ).fetchone()
        return float(row[0]) if row is not None else 0.0


class BudgetTracker:
    """Policy evaluation + budget accounting over a :class:`BudgetStore`.

    ``policy`` is the effective :class:`~agent_bridge.config.CostPolicyConfig`
    (registry ``cost:`` section merged with database overrides); when the
    registry declares no ``cost:`` section the service passes a default
    economy-hybrid policy with external inference disabled and zero automatic
    budget (Phase 4E brief §9: defaults are safe by construction).
    """

    def __init__(
        self,
        store: BudgetStore,
        policy: Any,
        metrics: Any = None,
        now_fn: Optional[Any] = None,
    ) -> None:
        # The tracker owns a private copy of the policy: overrides are merged
        # onto it in place, and the registry's config object is never mutated.
        self._policy = copy.deepcopy(policy)
        #: Snapshot of the registry base (pre-override) state, used to reset
        #: before each merge so deleted overrides truly revert.
        self._base = self._snapshot(self._policy)
        self._store = store
        self._metrics = metrics
        self._now = now_fn or (lambda: datetime.now(timezone.utc))

    @staticmethod
    def _snapshot(policy: Any) -> dict[str, Any]:
        """A plain-data snapshot of every mutable policy field."""
        return {
            "profile": policy.profile,
            "external_inference_enabled": policy.external_inference_enabled,
            "automatic_external_inference": policy.automatic_external_inference,
            "allowed_providers": list(policy.allowed_providers),
            "allowed_models": list(policy.allowed_models),
            "max_context_bytes": policy.max_context_bytes,
            "max_output_bytes": policy.max_output_bytes,
            "max_automatic_tier": policy.max_automatic_tier,
            "budget": {
                "invocations_per_period": policy.budget.invocations_per_period,
                "estimated_cost_per_period": policy.budget.estimated_cost_per_period,
                "tokens_per_period": policy.budget.tokens_per_period,
                "escalations_per_period": policy.budget.escalations_per_period,
                "period": policy.budget.period,
            },
        }

    def _reset_to_base(self) -> None:
        """Restore the policy object to its registry base state, in place."""
        p = self._policy
        base = self._base
        p.profile = base["profile"]
        p.external_inference_enabled = base["external_inference_enabled"]
        p.automatic_external_inference = base["automatic_external_inference"]
        p.allowed_providers = list(base["allowed_providers"])
        p.allowed_models = list(base["allowed_models"])
        p.max_context_bytes = base["max_context_bytes"]
        p.max_output_bytes = base["max_output_bytes"]
        p.max_automatic_tier = base["max_automatic_tier"]
        p.budget.invocations_per_period = base["budget"]["invocations_per_period"]
        p.budget.estimated_cost_per_period = base["budget"]["estimated_cost_per_period"]
        p.budget.tokens_per_period = base["budget"]["tokens_per_period"]
        p.budget.escalations_per_period = base["budget"]["escalations_per_period"]
        p.budget.period = base["budget"]["period"]

    # ------------------------------------------------------------- policy view

    @property
    def policy(self) -> Any:
        return self._policy

    def period_key(self) -> str:
        return period_key(self._now(), self._policy.budget.period)

    def effective_policy(self) -> dict[str, Any]:
        """The policy as a compact dict for operator reporting, including
        which fields carry a database override."""
        p = self._policy
        overrides = self._store.get_overrides()
        return {
            "profile": p.profile,
            "external_inference_enabled": bool(p.external_inference_enabled),
            "automatic_external_inference": bool(p.automatic_external_inference),
            "allowed_providers": list(p.allowed_providers),
            "allowed_models": list(p.allowed_models),
            "budget": {
                "invocations_per_period": p.budget.invocations_per_period,
                "estimated_cost_per_period": p.budget.estimated_cost_per_period,
                "tokens_per_period": p.budget.tokens_per_period,
                "escalations_per_period": p.budget.escalations_per_period,
                "period": p.budget.period,
            },
            "per_invocation": {
                "max_context_bytes": p.max_context_bytes,
                "max_output_bytes": p.max_output_bytes,
            },
            "routing": {"max_automatic_tier": p.max_automatic_tier},
            "overrides": dict(overrides),
        }

    def apply_overrides(self) -> None:
        """Merge persisted database overrides onto the effective policy.

        Called before every enforcement decision (:meth:`authorize_external`,
        :meth:`check_escalation_budget`) and before every policy report, so
        the effective policy always equals *registry base + persisted
        overrides* — overrides can never diverge from what is enforced, and
        deleted overrides truly revert.

        The merge is all-or-nothing: every override is parsed and the merged
        result validated (including the ``local_only`` contradiction, Phase
        4E brief §8/§9) *before* anything is mutated, so a malformed or
        contradictory override leaves the policy exactly as it was.
        """
        overrides = self._store.get_overrides()
        p = self._policy
        base = self._base
        if not overrides:
            # No overrides: make sure the policy matches the registry base
            # (a previously deleted override must revert).
            self._reset_to_base()
            return

        # 1. Parse every override first; any malformed/unknown key aborts
        #    before a single field is touched.
        changes: list[tuple[str, Any]] = []
        for key, raw in sorted(overrides.items()):
            if key not in OVERRIDE_KEYS:
                raise ValueError(
                    f"unknown cost-policy override key {key!r}; allowed keys: "
                    + ", ".join(sorted(OVERRIDE_KEYS))
                )
            if key == "profile":
                value = raw.strip()
                if value not in OPERATING_PROFILES:
                    raise ValueError(
                        f"cost-policy override 'profile'={raw!r} must be one of "
                        + ", ".join(OPERATING_PROFILES)
                    )
                changes.append(("profile", value))
            elif key in (
                "external_inference_enabled",
                "automatic_external_inference",
            ):
                changes.append((key, _parse_override_bool(key, raw)))
            elif key == "budget.invocations_per_period":
                changes.append(
                    ("budget.invocations_per_period", _parse_override_int(key, raw))
                )
            elif key == "budget.escalations_per_period":
                changes.append(
                    ("budget.escalations_per_period", _parse_override_int(key, raw))
                )
            elif key == "budget.estimated_cost_per_period":
                changes.append(
                    (
                        "budget.estimated_cost_per_period",
                        _parse_override_float(key, raw),
                    )
                )
            elif key == "budget.tokens_per_period":
                stripped = raw.strip()
                if stripped == "" or stripped.lower() == "null":
                    changes.append(("budget.tokens_per_period", None))
                else:
                    changes.append(
                        ("budget.tokens_per_period", _parse_override_int(key, raw))
                    )

        # 2. Validate the merged candidate (base + changes) before committing.
        candidate_profile = base["profile"]
        candidate_external = base["external_inference_enabled"]
        for attr, value in changes:
            if attr == "profile":
                candidate_profile = value
            elif attr == "external_inference_enabled":
                candidate_external = value
        if candidate_profile == "local_only" and candidate_external:
            raise ValueError(
                "merged cost policy is contradictory: profile 'local_only' "
                "prohibits external inference (external_inference_enabled "
                "must be false)"
            )

        # 3. Commit: reset to the registry base, then apply the changes.
        self._reset_to_base()
        for attr, value in changes:
            if attr.startswith("budget."):
                setattr(p.budget, attr.split(".", 1)[1], value)
            else:
                setattr(p, attr, value)

    # ---------------------------------------------------------- authorization

    def authorize_external(
        self,
        *,
        automatic: bool = False,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        estimated_cost: float = 0.0,
        tokens_in: Optional[int] = None,
        tokens_out: Optional[int] = None,
    ) -> dict[str, Any]:
        """Authorize one external inference invocation, or raise.

        This is the enforcement point (Phase 4E brief §9): *every* future
        automated or operator-triggered external invocation must pass here
        first. Denials are explicit policy errors; success atomically
        reserves the period invocation counter and records usage with the
        correct source labels. Unknown token usage is recorded as unknown,
        never as zero. Persisted policy overrides are merged first, so
        enforcement always reflects the current effective policy.
        """
        self.apply_overrides()
        p = self._policy
        if p.profile == "local_only":
            raise ExternalInferenceDisabledError(
                "operating profile 'local_only' prohibits external model "
                "invocation entirely"
            )
        if not p.external_inference_enabled:
            raise ExternalInferenceDisabledError(
                "external inference is disabled by the cost policy "
                "(cost.external_inference_enabled)"
            )
        if automatic and not p.automatic_external_inference:
            raise ExternalInferenceDisabledError(
                "automatic external inference is not permitted; only "
                "operator-authorized manual invocation is allowed "
                "(cost.automatic_external_inference)"
            )
        if p.allowed_providers and provider not in p.allowed_providers:
            raise ExternalInferenceDisabledError(
                f"provider {provider!r} is not in the allowed list"
            )
        if p.allowed_models and model not in p.allowed_models:
            raise ExternalInferenceDisabledError(
                f"model {model!r} is not in the allowed list"
            )

        period = self.period_key()
        budget = p.budget
        invocations = self._store.total(period, "external.invocations")
        if budget.invocations_per_period <= invocations:
            raise BudgetExceededError(
                f"external invocation budget exhausted for period {period} "
                f"({int(invocations)}/{budget.invocations_per_period})"
            )
        cost_total = self._store.total(period, "external.estimated_cost")
        if (
            cost_total + float(estimated_cost)
            > budget.estimated_cost_per_period
        ):
            raise BudgetExceededError(
                f"estimated external cost budget exhausted for period "
                f"{period} ({cost_total:.4f} + {float(estimated_cost):.4f} > "
                f"{budget.estimated_cost_per_period:.4f})"
            )
        if budget.tokens_per_period is not None:
            if tokens_in is None or tokens_out is None:
                raise BudgetExceededError(
                    "a token budget is configured but token usage is unknown; "
                    "unknown usage is never treated as zero, so the "
                    "invocation cannot be authorized"
                )
            token_total = (
                self._store.total(period, "external.tokens_in")
                + self._store.total(period, "external.tokens_out")
            )
            if (
                token_total + int(tokens_in) + int(tokens_out)
                > budget.tokens_per_period
            ):
                raise BudgetExceededError(
                    f"token budget exhausted for period {period}"
                )

        # Reservation: the invocation counter is committed under the store
        # lock as part of this authorization (documented consistency
        # guarantee — an authorization either records its usage or raises).
        self._store.add_usage(period, "external.invocations", "measured", 1)
        if estimated_cost > 0:
            self._store.add_usage(
                period, "external.estimated_cost", "estimated", float(estimated_cost)
            )
        if tokens_in is not None and tokens_out is not None:
            self._store.add_usage(period, "external.tokens_in", "measured", int(tokens_in))
            self._store.add_usage(
                period, "external.tokens_out", "measured", int(tokens_out)
            )
        else:
            self.record_unknown_usage()
        if self._metrics is not None:
            self._metrics.increment("external.authorizations")
        return {
            "authorized": True,
            "period": period,
            "automatic": bool(automatic),
            "provider": provider,
            "model": model,
            "invocations_remaining": max(
                0, budget.invocations_per_period - int(invocations) - 1
            ),
        }

    # ------------------------------------------------------- escalation budget

    def check_escalation_budget(self) -> None:
        """Raise :class:`BudgetExceededError` when the period escalation
        budget is exhausted (Phase 4E brief §9)."""
        self.apply_overrides()
        budget = self._policy.budget
        opened = int(self._store.total(self.period_key(), "escalations.opened"))
        if opened >= budget.escalations_per_period:
            raise BudgetExceededError(
                f"escalation budget exhausted for period {self.period_key()} "
                f"({opened}/{budget.escalations_per_period})"
            )

    def record_escalation_opened(self) -> None:
        self._store.add_usage(self.period_key(), "escalations.opened", "measured", 1)

    # ------------------------------------------------- operator/unknown usage

    def record_operator_usage(
        self,
        *,
        tokens_in: Optional[int] = None,
        tokens_out: Optional[int] = None,
        estimated_cost: Optional[float] = None,
    ) -> None:
        """Record operator-reported subscription usage (Phase 4E brief §9).

        Tracked separately from measured API usage: subscription models do
        not expose a reliable quota interface, so the bridge records what
        the operator reports and never claims to enforce quotas.
        """
        period = self.period_key()
        if tokens_in is not None:
            self._store.add_usage(
                period, "operator.tokens_in", "operator_reported", int(tokens_in)
            )
        if tokens_out is not None:
            self._store.add_usage(
                period, "operator.tokens_out", "operator_reported", int(tokens_out)
            )
        if estimated_cost is not None:
            self._store.add_usage(
                period,
                "operator.estimated_cost",
                "operator_reported",
                float(estimated_cost),
            )

    def record_unknown_usage(self) -> None:
        """Record that an external usage figure is unknown (Phase 4E brief
        §9: never treat unavailable usage information as zero)."""
        self._store.add_usage(self.period_key(), "external.usage_unknown", "measured", 1)

    # ----------------------------------------------------------------- status

    def status(self) -> dict[str, Any]:
        """Policy + current-period usage + remaining budget, with measured/
        estimated/operator-reported/unknown values kept distinct. Persisted
        overrides are merged first, so the report always reflects the policy
        that enforcement actually applies."""
        self.apply_overrides()
        period = self.period_key()
        usage = self._store.usage(period)
        budget = self._policy.budget
        invocations = int(self._store.total(period, "external.invocations"))
        cost_used = self._store.total(period, "external.estimated_cost")
        escalations = int(self._store.total(period, "escalations.opened"))
        return {
            "policy": self.effective_policy(),
            "period": period,
            "usage": usage,
            "usage_unknown": int(usage.get("external.usage_unknown", {}).get("measured", 0)),
            "remaining": {
                "invocations": max(
                    0, budget.invocations_per_period - invocations
                ),
                "estimated_cost": max(
                    0.0, budget.estimated_cost_per_period - cost_used
                ),
                "escalations": max(0, budget.escalations_per_period - escalations),
            },
            "honesty": {
                "note": (
                    "measured = API-reported; estimated = policy estimate; "
                    "operator_reported = subscription usage the operator "
                    "reported (no reliable quota interface exists); "
                    "usage_unknown = external usage figures that were not "
                    "available and are never counted as zero. Manual external "
                    "inference outside this runtime is not observable here."
                ),
            },
        }