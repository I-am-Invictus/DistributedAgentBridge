"""Phase 4E: unit tests for cost policy, budget accounting, and the
external-inference authorization gate."""

from datetime import datetime, timezone

import pytest

from agent_bridge.config import CostBudgetConfig, CostPolicyConfig
from agent_bridge.manager.cost import (
    BUDGET_PERIODS,
    OPERATING_PROFILES,
    OVERRIDE_KEYS,
    BudgetExceededError,
    BudgetStore,
    BudgetTracker,
    ExternalInferenceDisabledError,
    period_key,
)


@pytest.fixture()
def store(store):
    return BudgetStore(store)


def _tracker(store, **policy_kwargs):
    policy = CostPolicyConfig(**policy_kwargs)
    return BudgetTracker(store, policy)


# ------------------------------------------------------------ period keys


def test_period_key_is_deterministic_and_period_aware():
    now = datetime(2026, 6, 15, 12, 30, tzinfo=timezone.utc)
    assert period_key(now, "day") == "2026-06-15"
    assert period_key(now, "month") == "2026-06"
    week = period_key(now, "week")
    assert week.startswith("2026-")
    assert period_key(now, "week") == week  # stable for the same instant
    for period in BUDGET_PERIODS:
        assert period_key(now, period)


def test_all_profiles_are_valid():
    for profile in OPERATING_PROFILES:
        CostPolicyConfig(profile=profile)


# ------------------------------------------------- authorize_external denials


def test_authorize_refuses_when_external_disabled(store):
    tracker = _tracker(store)  # default: external disabled
    with pytest.raises(ExternalInferenceDisabledError, match="disabled"):
        tracker.authorize_external(provider="p", model="m")


def test_authorize_refuses_local_only_entirely(store):
    tracker = _tracker(store, profile="local_only")
    with pytest.raises(ExternalInferenceDisabledError, match="local_only"):
        tracker.authorize_external(provider="p", model="m")


def test_authorize_refuses_automatic_without_permission(store):
    tracker = _tracker(store, external_inference_enabled=True)
    with pytest.raises(ExternalInferenceDisabledError, match="automatic"):
        tracker.authorize_external(automatic=True, provider="p", model="m")


def test_authorize_honors_provider_allowlist(store):
    tracker = _tracker(
        store,
        external_inference_enabled=True,
        allowed_providers=["anthropic"],
        budget=CostBudgetConfig(invocations_per_period=5),
    )
    with pytest.raises(ExternalInferenceDisabledError, match="not in the allowed"):
        tracker.authorize_external(provider="openai", model="m")
    # The allowed provider passes the allowlist (and the invocation budget).
    result = tracker.authorize_external(provider="anthropic", model="m")
    assert result["authorized"] is True


def test_authorize_honors_model_allowlist(store):
    tracker = _tracker(
        store,
        external_inference_enabled=True,
        allowed_models=["claude-x"],
        budget=CostBudgetConfig(invocations_per_period=5),
    )
    with pytest.raises(ExternalInferenceDisabledError, match="not in the allowed"):
        tracker.authorize_external(provider="p", model="other")


def test_authorize_refuses_when_invocation_budget_exhausted(store):
    tracker = _tracker(store, external_inference_enabled=True)
    # Default budget: 0 invocations per period.
    with pytest.raises(BudgetExceededError, match="invocation budget"):
        tracker.authorize_external(provider="p", model="m")


def test_authorize_refuses_when_cost_budget_exceeded(store):
    tracker = _tracker(
        store,
        external_inference_enabled=True,
        budget=CostBudgetConfig(invocations_per_period=5, estimated_cost_per_period=0.01),
    )
    with pytest.raises(BudgetExceededError, match="cost budget"):
        tracker.authorize_external(
            provider="p", model="m", estimated_cost=0.02
        )


def test_authorize_refuses_unknown_tokens_against_token_budget(store):
    """A configured token budget with unknown token usage is a refusal —
    unknown usage is never treated as zero (Phase 4E brief §9)."""
    tracker = _tracker(
        store,
        external_inference_enabled=True,
        budget=CostBudgetConfig(
            invocations_per_period=5, tokens_per_period=1000
        ),
    )
    with pytest.raises(BudgetExceededError, match="unknown"):
        tracker.authorize_external(provider="p", model="m")


def test_authorize_refuses_when_token_budget_exceeded(store):
    tracker = _tracker(
        store,
        external_inference_enabled=True,
        budget=CostBudgetConfig(
            invocations_per_period=5, tokens_per_period=100
        ),
    )
    with pytest.raises(BudgetExceededError, match="token budget"):
        tracker.authorize_external(
            provider="p", model="m", tokens_in=80, tokens_out=80
        )


# ------------------------------------------------- authorize_external success


def test_authorize_success_records_usage_with_sources(store):
    tracker = _tracker(
        store,
        external_inference_enabled=True,
        budget=CostBudgetConfig(
            invocations_per_period=5, estimated_cost_per_period=1.0
        ),
    )
    result = tracker.authorize_external(
        provider="p", model="m", estimated_cost=0.05,
        tokens_in=10, tokens_out=20,
    )
    assert result["authorized"] is True
    period = tracker.period_key()
    assert store.total(period, "external.invocations") == 1
    assert store.total(period, "external.estimated_cost") == pytest.approx(0.05)
    assert store.total(period, "external.tokens_in") == 10
    # Source labels are kept distinct.
    usage = store.usage(period)
    assert usage["external.invocations"]["measured"] == 1
    assert usage["external.estimated_cost"]["estimated"] == pytest.approx(0.05)


def test_authorize_without_token_usage_records_unknown(store):
    tracker = _tracker(
        store,
        external_inference_enabled=True,
        budget=CostBudgetConfig(invocations_per_period=5),
    )
    tracker.authorize_external(provider="p", model="m")
    period = tracker.period_key()
    # Unknown usage is explicit, never zero.
    assert store.total(period, "external.usage_unknown") == 1


def test_invocation_reservation_is_atomic(store):
    """Each authorization consumes exactly one invocation slot."""
    tracker = _tracker(
        store,
        external_inference_enabled=True,
        budget=CostBudgetConfig(invocations_per_period=2),
    )
    tracker.authorize_external(provider="p", model="m")
    tracker.authorize_external(provider="p", model="m")
    with pytest.raises(BudgetExceededError):
        tracker.authorize_external(provider="p", model="m")


# --------------------------------------------------------------- overrides


def test_override_roundtrip(store):
    tracker = _tracker(store)
    store.set_override("budget.escalations_per_period", "3")
    tracker.apply_overrides()
    assert tracker.policy.budget.escalations_per_period == 3
    status = tracker.status()
    assert status["policy"]["overrides"]["budget.escalations_per_period"] == "3"
    store.delete_override("budget.escalations_per_period")
    tracker.apply_overrides()
    assert tracker.policy.budget.escalations_per_period == 20  # registry default


def test_unknown_override_key_rejected(store):
    tracker = _tracker(store)
    store.set_override("bogus", "1")
    with pytest.raises(ValueError, match="unknown cost-policy override key"):
        tracker.apply_overrides()


def test_malformed_override_rejected_without_mutation(store):
    tracker = _tracker(store)
    store.set_override("budget.invocations_per_period", "abc")
    before = tracker.policy.budget.invocations_per_period
    with pytest.raises(ValueError):
        tracker.apply_overrides()
    assert tracker.policy.budget.invocations_per_period == before


def test_contradictory_override_rejected_without_mutation(store):
    """local_only + external enabled cannot be merged, in any order."""
    tracker = _tracker(store, profile="local_only")
    store.set_override("external_inference_enabled", "true")
    with pytest.raises(ValueError, match="contradictory"):
        tracker.apply_overrides()
    # Nothing was mutated.
    assert tracker.policy.profile == "local_only"
    assert tracker.policy.external_inference_enabled is False

    # The other order: external enabled by the base policy, then a
    # local_only override — the merged candidate is still contradictory.
    tracker2 = _tracker(store, external_inference_enabled=True)
    store.set_override("profile", "local_only")
    with pytest.raises(ValueError, match="contradictory"):
        tracker2.apply_overrides()
    assert tracker2.policy.profile == "economy_hybrid"
    assert tracker2.policy.external_inference_enabled is True


def test_enforcement_applies_overrides(store):
    """authorize_external merges persisted overrides before deciding: an
    override that enables external inference with budget takes effect."""
    tracker = _tracker(store)  # default: external disabled, zero budget
    store.set_override("external_inference_enabled", "true")
    store.set_override("budget.invocations_per_period", "1")
    result = tracker.authorize_external(provider="p", model="m")
    assert result["authorized"] is True


def test_override_keys_are_closed(store):
    assert "profile" in OVERRIDE_KEYS
    assert "budget.tokens_per_period" in OVERRIDE_KEYS
    assert "automatic_external_inference" in OVERRIDE_KEYS


# -------------------------------------------------------- escalation budget


def test_escalation_budget_enforced(store):
    tracker = _tracker(store, budget=CostBudgetConfig(escalations_per_period=1))
    tracker.record_escalation_opened()
    with pytest.raises(BudgetExceededError, match="escalation budget"):
        tracker.check_escalation_budget()


# ------------------------------------------------------ operator/unknown use


def test_operator_usage_recorded_separately(store):
    tracker = _tracker(store)
    tracker.record_operator_usage(tokens_in=100, tokens_out=50, estimated_cost=0.01)
    period = tracker.period_key()
    usage = store.usage(period)
    assert usage["operator.tokens_in"]["operator_reported"] == 100
    assert usage["operator.tokens_out"]["operator_reported"] == 50
    assert usage["operator.estimated_cost"]["operator_reported"] == pytest.approx(0.01)
    # Operator-reported usage never mixes into measured buckets.
    assert "external.tokens_in" not in usage


def test_unknown_usage_recorded_explicitly(store):
    tracker = _tracker(store)
    tracker.record_unknown_usage()
    period = tracker.period_key()
    assert store.total(period, "external.usage_unknown") == 1


# ------------------------------------------------------------------- status


def test_status_structure(store):
    tracker = _tracker(store)
    status = tracker.status()
    assert set(status) >= {"policy", "period", "usage", "remaining", "honesty"}
    assert status["policy"]["profile"] == "economy_hybrid"
    assert status["remaining"]["invocations"] == 0
    assert "never" in status["honesty"]["note"] or "unknown" in status["honesty"]["note"]


def test_status_reflects_persisted_overrides_across_instances(store):
    """A second tracker over the same store sees the persisted override —
    overrides survive restarts and are merged before reporting."""
    first = _tracker(store)
    store.set_override("budget.invocations_per_period", "9")
    first.apply_overrides()
    second = _tracker(store)
    assert second.status()["policy"]["budget"]["invocations_per_period"] == 9