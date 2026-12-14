"""Phase 4E: registry parsing tests for the ``cost:`` and
``integration_auth:`` sections."""

import pytest

from agent_bridge.config import ConfigError, load_workers
from agent_bridge.manager.cost import DEFAULT_PROFILE, OPERATING_PROFILES
from agent_bridge.manager.integration_auth import INTEGRATION_AUTH_MODES

BASE = """
workers:
  - worker_id: w1
    machine: m1
    adapter: mock
    available: true
"""


def write_yaml(tmp_path, text):
    path = tmp_path / "workers.yaml"
    path.write_text(text)
    return str(path)


# ------------------------------------------------------- absent => safe None


def test_cost_section_absent_is_none(tmp_path):
    cfg = load_workers(write_yaml(tmp_path, BASE))
    assert cfg.cost is None
    # The integration-auth mode defaults explicitly.
    assert cfg.integration_auth_mode == "manager_routine"


# ------------------------------------------------------------- valid parses


def test_cost_section_minimal_valid(tmp_path):
    cfg = load_workers(
        write_yaml(
            tmp_path,
            BASE
            + """
cost:
  profile: economy_hybrid
  external_inference_enabled: false
""",
        )
    )
    assert cfg.cost is not None
    assert cfg.cost.profile == "economy_hybrid"
    assert cfg.cost.external_inference_enabled is False
    # Defaults are safe by construction.
    assert cfg.cost.automatic_external_inference is False
    assert cfg.cost.budget.invocations_per_period == 0
    assert cfg.cost.budget.estimated_cost_per_period == 0.0
    assert cfg.cost.budget.tokens_per_period is None
    assert cfg.cost.budget.escalations_per_period == 20
    assert cfg.cost.budget.period == "day"
    assert cfg.cost.max_context_bytes == 8192
    assert cfg.cost.max_output_bytes == 4096
    assert cfg.cost.max_automatic_tier == "local_manager"


def test_cost_section_full_valid(tmp_path):
    cfg = load_workers(
        write_yaml(
            tmp_path,
            BASE
            + """
cost:
  profile: performance_hybrid
  external_inference_enabled: true
  automatic_external_inference: false
  allowed_providers: [anthropic]
  allowed_models: [claude-x]
  budget:
    invocations_per_period: 10
    estimated_cost_per_period: 2.5
    tokens_per_period: 100000
    escalations_per_period: 5
    period: week
  per_invocation:
    max_context_bytes: 4096
    max_output_bytes: 2048
  routing:
    max_automatic_tier: local_worker
""",
        )
    )
    cost = cfg.cost
    assert cost.profile == "performance_hybrid"
    assert cost.external_inference_enabled is True
    assert cost.allowed_providers == ["anthropic"]
    assert cost.allowed_models == ["claude-x"]
    assert cost.budget.invocations_per_period == 10
    assert cost.budget.estimated_cost_per_period == 2.5
    assert cost.budget.tokens_per_period == 100000
    assert cost.budget.escalations_per_period == 5
    assert cost.budget.period == "week"
    assert cost.max_context_bytes == 4096
    assert cost.max_output_bytes == 2048
    assert cost.max_automatic_tier == "local_worker"


@pytest.mark.parametrize("profile", OPERATING_PROFILES)
def test_all_profiles_parse(tmp_path, profile):
    # local_only is only contradictory when external inference is enabled.
    external = "false" if profile == "local_only" else "true"
    cfg = load_workers(
        write_yaml(
            tmp_path,
            BASE
            + f"""
cost:
  profile: {profile}
  external_inference_enabled: {external}
""",
        )
    )
    assert cfg.cost.profile == profile


# ------------------------------------------------------------- invalid parses


def test_cost_non_mapping_raises(tmp_path):
    with pytest.raises(ConfigError, match="must be a mapping"):
        load_workers(write_yaml(tmp_path, BASE + "cost: 5\n"))


def test_cost_unknown_profile_raises(tmp_path):
    with pytest.raises(ConfigError, match="profile"):
        load_workers(write_yaml(tmp_path, BASE + "cost:\n  profile: turbo\n"))


def test_local_only_with_external_enabled_raises(tmp_path):
    with pytest.raises(ConfigError, match="contradictory"):
        load_workers(
            write_yaml(
                tmp_path,
                BASE
                + """
cost:
  profile: local_only
  external_inference_enabled: true
""",
            )
        )


def test_cost_non_boolean_flag_raises(tmp_path):
    with pytest.raises(ConfigError, match="boolean"):
        load_workers(
            write_yaml(
                tmp_path,
                BASE + "cost:\n  external_inference_enabled: maybe\n",
            )
        )


def test_cost_unknown_budget_period_raises(tmp_path):
    with pytest.raises(ConfigError, match="period"):
        load_workers(
            write_yaml(
                tmp_path,
                BASE
                + """
cost:
  budget:
    period: fortnight
""",
            )
        )


def test_cost_negative_budget_raises(tmp_path):
    with pytest.raises(ConfigError):
        load_workers(
            write_yaml(
                tmp_path,
                BASE
                + """
cost:
  budget:
    invocations_per_period: -1
""",
            )
        )


def test_cost_non_string_allowlist_entry_raises(tmp_path):
    with pytest.raises(ConfigError):
        load_workers(
            write_yaml(
                tmp_path,
                BASE
                + """
cost:
  allowed_providers: [ok, 42]
""",
            )
        )


def test_cost_unknown_routing_tier_raises(tmp_path):
    with pytest.raises(ConfigError, match="max_automatic_tier"):
        load_workers(
            write_yaml(
                tmp_path,
                BASE
                + """
cost:
  routing:
    max_automatic_tier: quantum
""",
            )
        )


def test_cost_zero_context_bytes_rejected(tmp_path):
    # per_invocation limits must be >= 1 (a zero-byte packet is unusable).
    with pytest.raises(ConfigError):
        load_workers(
            write_yaml(
                tmp_path,
                BASE
                + """
cost:
  per_invocation:
    max_context_bytes: 0
""",
            )
        )


# ------------------------------------------------------- integration_auth


@pytest.mark.parametrize("mode", INTEGRATION_AUTH_MODES)
def test_integration_auth_modes_parse(tmp_path, mode):
    cfg = load_workers(
        write_yaml(
            tmp_path,
            BASE
            + f"""
integration_auth:
  mode: {mode}
""",
        )
    )
    assert cfg.integration_auth_mode == mode


def test_integration_auth_unknown_mode_raises(tmp_path):
    with pytest.raises(ConfigError, match="mode"):
        load_workers(
            write_yaml(
                tmp_path,
                BASE + "integration_auth:\n  mode: yolo\n",
            )
        )


def test_integration_auth_non_mapping_raises(tmp_path):
    with pytest.raises(ConfigError, match="must be a mapping"):
        load_workers(write_yaml(tmp_path, BASE + "integration_auth: 7\n"))


def test_cost_and_integration_auth_coexist(tmp_path):
    cfg = load_workers(
        write_yaml(
            tmp_path,
            BASE
            + """
cost:
  profile: local_only
integration_auth:
  mode: manual
""",
        )
    )
    assert cfg.cost.profile == "local_only"
    assert cfg.integration_auth_mode == "manual"