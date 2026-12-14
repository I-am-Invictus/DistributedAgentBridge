"""Phase 4E: unit tests for the model-selection routing policy and the
integration-authorization policy (including the decision applier's
enforcement of the boundary)."""

import pytest

from agent_bridge.manager.integration_auth import (
    INTEGRATION_AUTH_MODES,
    PRIVILEGED_REVIEWERS,
    IntegrationAuthError,
    IntegrationAuthPolicy,
)
from agent_bridge.manager.routing import (
    EXECUTION_TIERS,
    RISK_LEVELS,
    WORK_KINDS,
    ModelSelectionPolicy,
    RoutingRequest,
)


# ================================================================== routing


def test_tiers_are_ordered_cheapest_first():
    assert EXECUTION_TIERS[0] == "deterministic"
    assert EXECUTION_TIERS[-1] == "principal"
    assert "external_authorized" in EXECUTION_TIERS


def test_monitoring_is_deterministic():
    policy = ModelSelectionPolicy()
    selection = policy.select(RoutingRequest(work_kind="monitoring"))
    assert selection.tier == "deterministic"
    assert selection.is_automatic


def test_implementation_routes_to_local_worker():
    policy = ModelSelectionPolicy()
    selection = policy.select(RoutingRequest(work_kind="implementation"))
    assert selection.tier == "local_worker"
    assert selection.is_automatic


def test_management_routes_to_local_manager():
    policy = ModelSelectionPolicy()
    selection = policy.select(RoutingRequest(work_kind="management"))
    assert selection.tier == "local_manager"
    assert selection.is_automatic


@pytest.mark.parametrize(
    "work_kind",
    ["architecture", "critical_review", "milestone_acceptance", "escalation"],
)
def test_high_value_work_kinds_go_to_principal(work_kind):
    policy = ModelSelectionPolicy()
    selection = policy.select(RoutingRequest(work_kind=work_kind))
    assert selection.tier == "principal"
    assert not selection.is_automatic


def test_high_risk_goes_to_principal():
    policy = ModelSelectionPolicy()
    selection = policy.select(
        RoutingRequest(work_kind="implementation", risk="high")
    )
    assert selection.tier == "principal"


def test_repeated_failures_go_to_principal():
    policy = ModelSelectionPolicy()
    selection = policy.select(
        RoutingRequest(work_kind="implementation", failed_attempts=3)
    )
    assert selection.tier == "principal"


def test_elevated_risk_does_not_escalate_on_its_own():
    """Quality signals other than high risk/repeated failure keep the work
    in the lowest capable local tier."""
    policy = ModelSelectionPolicy()
    selection = policy.select(
        RoutingRequest(work_kind="implementation", risk="elevated")
    )
    assert selection.tier == "local_worker"


def test_external_authorized_is_never_selected_automatically():
    """No input combination routes to external_authorized: it requires
    explicit budget authorization (a separate gate)."""
    policy = ModelSelectionPolicy(max_automatic_tier="external_authorized")
    for work_kind in WORK_KINDS:
        for risk in RISK_LEVELS:
            for failed in (0, 1, 2, 5):
                selection = policy.select(
                    RoutingRequest(
                        work_kind=work_kind, risk=risk, failed_attempts=failed
                    )
                )
                assert selection.tier != "external_authorized"


def test_max_automatic_tier_ceiling_routes_to_principal():
    """With the automatic ceiling below the capable tier, work goes to the
    principal's manual queue — never silently to a paid tier."""
    policy = ModelSelectionPolicy(max_automatic_tier="local_worker")
    selection = policy.select(RoutingRequest(work_kind="management"))
    assert selection.tier == "principal"
    assert not selection.is_automatic
    # Implementation still fits under the ceiling.
    assert policy.select(
        RoutingRequest(work_kind="implementation")
    ).tier == "local_worker"


def test_unknown_work_kind_or_risk_is_fail_closed():
    policy = ModelSelectionPolicy()
    with pytest.raises(ValueError, match="unknown work_kind"):
        policy.select(RoutingRequest(work_kind="quantum"))
    with pytest.raises(ValueError, match="unknown risk"):
        policy.select(RoutingRequest(work_kind="implementation", risk="apocalyptic"))


def test_invalid_max_automatic_tier_rejected():
    with pytest.raises(ValueError):
        ModelSelectionPolicy(max_automatic_tier="hyperdrive")


def test_routing_has_no_latency_input():
    """Principle 14 structurally: RoutingRequest has no timing field, so
    slowness can never escalate a tier."""
    fields = RoutingRequest.__dataclass_fields__
    assert not any(
        name in fields for name in ("latency", "delay", "slow", "elapsed", "duration")
    )


def test_selection_is_explainable():
    policy = ModelSelectionPolicy()
    selection = policy.select(RoutingRequest(work_kind="implementation"))
    assert selection.reason  # every selection carries a reason
    assert policy.explain()


# ======================================================= integration auth


def test_modes_are_closed_set():
    assert set(INTEGRATION_AUTH_MODES) == {"manual", "manager_routine", "locked_down"}


def test_invalid_mode_rejected():
    with pytest.raises(ValueError):
        IntegrationAuthPolicy(mode="yolo")


def test_worker_never_self_approves_in_any_mode():
    for mode in INTEGRATION_AUTH_MODES:
        policy = IntegrationAuthPolicy(mode=mode)
        with pytest.raises(IntegrationAuthError, match="never approve"):
            policy.check(
                decided_by="w1",
                attempt_worker_ids=["w1"],
                has_approving_review=True,
            )


def test_merged_requires_approving_review():
    policy = IntegrationAuthPolicy()
    with pytest.raises(IntegrationAuthError, match="verification evidence"):
        policy.check(decided_by="manager", has_approving_review=False)
    policy.check(decided_by="manager", has_approving_review=True)  # no raise


def test_non_merged_directives_need_no_review_evidence():
    policy = IntegrationAuthPolicy()
    policy.check(
        decided_by="manager", directive_status="rejected", has_approving_review=False
    )  # no raise


def test_manager_routine_allows_routine_by_manager():
    policy = IntegrationAuthPolicy(mode="manager_routine")
    policy.check(decided_by="manager", has_approving_review=True)


def test_manager_routine_blocks_high_risk_by_manager():
    policy = IntegrationAuthPolicy(mode="manager_routine")
    with pytest.raises(IntegrationAuthError, match="high-risk"):
        policy.check(
            decided_by="manager",
            task_metadata={"high_risk": True},
            has_approving_review=True,
        )
    # ...but permits it for a privileged reviewer.
    policy.check(
        decided_by="principal",
        task_metadata={"high_risk": True},
        has_approving_review=True,
    )


def test_open_critical_escalation_makes_risk_high():
    policy = IntegrationAuthPolicy(mode="manager_routine")
    with pytest.raises(IntegrationAuthError, match="high-risk"):
        policy.check(
            decided_by="manager",
            open_critical_escalations=1,
            has_approving_review=True,
        )


def test_manual_mode_requires_privileged_reviewer():
    policy = IntegrationAuthPolicy(mode="manual")
    with pytest.raises(IntegrationAuthError, match="operator or principal"):
        policy.check(decided_by="manager", has_approving_review=True)
    policy.check(decided_by="operator", has_approving_review=True)  # no raise


def test_locked_down_matches_manual_enforcement():
    manual = IntegrationAuthPolicy(mode="manual")
    locked = IntegrationAuthPolicy(mode="locked_down")
    for decided_by in ("manager", "operator", "principal", "worker-x"):
        for kwargs in (
            {"has_approving_review": True},
            {"has_approving_review": False},
            {"task_metadata": {"high_risk": True}, "has_approving_review": True},
        ):
            results = []
            for policy in (manual, locked):
                try:
                    policy.check(decided_by=decided_by, **kwargs)
                    results.append("ok")
                except IntegrationAuthError:
                    results.append("denied")
            assert results[0] == results[1], (decided_by, kwargs, results)


def test_privileged_reviewers_are_operator_and_principal():
    assert PRIVILEGED_REVIEWERS == {"operator", "principal"}


def test_classify_risk_is_deterministic():
    classify = IntegrationAuthPolicy.classify_risk
    assert classify(None) == "routine"
    assert classify({}) == "routine"
    assert classify({"high_risk": True}) == "high"
    assert classify({"high_risk": False}) == "routine"
    assert classify(None, open_critical_escalations=2) == "high"