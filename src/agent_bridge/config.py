"""Worker registry loaded from a YAML file.

The YAML file is the *only* place hostnames, model names, and inference
endpoints may appear; core code never hardcodes any deployment detail.
Workers whose inference environment differs from their execution environment
are fully supported: ``machine`` names the agent execution host, while
``inference_endpoint`` is opaque metadata the core never dereferences.

Expected shape::

    mock:
      delay_seconds: 2.0
    inference:
      - group: qwen4-thor128-2
        max_concurrent_jobs: 2
    manager:                      # optional (Phase 4D); absent => disabled
      url: http://127.0.0.1:4100  # dedicated manager OpenCode server
      worker_id: manager
      username_env: OPENCODE_MANAGER_USERNAME
      password_env: OPENCODE_MANAGER_PASSWORD
      event_kinds: [task.review_requested, task.integration_pending]
      debounce_seconds: 2.0
      poll_interval_seconds: 5.0
      consumer_prefix: manager
      max_batch_size: 20
      packet_budget_bytes: 8192
    cost:                         # optional (Phase 4E); absent => safe defaults
      profile: economy_hybrid     # local_only | economy_hybrid | performance_hybrid
      external_inference_enabled: false
      automatic_external_inference: false
      allowed_providers: []
      allowed_models: []
      budget:
        invocations_per_period: 0
        estimated_cost_per_period: 0.0
        tokens_per_period: null   # null = unmeasured/unlimited; 0 = forbidden
        escalations_per_period: 20
        period: day               # day | week | month
      per_invocation:
        max_context_bytes: 8192
        max_output_bytes: 4096
      routing:
        max_automatic_tier: local_manager
    integration_auth:             # optional (Phase 4E); absent => manager_routine
      mode: manager_routine       # manual | manager_routine | locked_down
    workers:
      - worker_id: thor128-2-qwen4
        machine: thor128-2
        worker_type: remote-model
        model: qwen4-35b-a3b
        adapter: mock
        available: true
        inference_group: qwen4-thor128-2
"""

from __future__ import annotations

import logging
import os
from typing import Any, Optional

import yaml

from .manager.cost import BUDGET_PERIODS, DEFAULT_PROFILE, OPERATING_PROFILES
from .manager.integration_auth import INTEGRATION_AUTH_MODES
from .manager.routing import EXECUTION_TIERS
from .models import InferenceGroupConfig, WorkerConfig

logger = logging.getLogger(__name__)

SUPPORTED_ADAPTERS: tuple[str, ...] = ("mock", "opencode")

_DEFAULT_MOCK_DELAY_SECONDS = 2.0


class ConfigError(Exception):
    """Raised when the worker registry file is missing or invalid."""


class MockDefaults:
    """Defaults applied to mock workers (per-job overrides win)."""

    def __init__(self, delay_seconds: float = _DEFAULT_MOCK_DELAY_SECONDS) -> None:
        self.delay_seconds = float(delay_seconds)


#: Default task-layer events that trigger an engineering-manager invocation
#: (Phase 4D). Mirrors ``manager.dispatcher.DEFAULT_MANAGER_EVENT_KINDS``.
_DEFAULT_MANAGER_EVENT_KINDS: tuple[str, ...] = (
    "task.review_requested",
    "task.integration_pending",
    "task.failed_attempts",
    "task.blocked",
    "task.escalated",
    "escalation.created",
    "deadline.exceeded",
)


class ManagerConfig:
    """Optional ``manager:`` section of the registry (Phase 4D).

    Holds everything needed to construct an :class:`OpenCodeManagerAdapter`
    and drive a :class:`ManagerDispatcher`. Deployment details (manager server
    URL, credential env-var names, packet budget) live here — never in core
    code. When the section is absent the manager is simply not configured
    (``BridgeConfig.manager is None``); the runtime is fully backward
    compatible.
    """

    def __init__(
        self,
        url: str,
        worker_id: str = "manager",
        directory: Optional[str] = None,
        model: Optional[str] = None,
        agent: Optional[str] = None,
        username_env: str = "OPENCODE_MANAGER_USERNAME",
        password_env: str = "OPENCODE_MANAGER_PASSWORD",
        timeout: float = 30.0,
        wait_timeout: float = 300.0,
        poll_seconds: float = 0.5,
        quiet_seconds: float = 2.0,
        stall_timeout: float = 120.0,
        system_prompt: Optional[str] = None,
        packet_budget_bytes: int = 8192,
        event_kinds: Optional[list[str]] = None,
        poll_interval_seconds: float = 5.0,
        debounce_seconds: float = 2.0,
        consumer_prefix: str = "manager",
        max_batch_size: int = 20,
    ) -> None:
        self.url = url
        self.worker_id = worker_id
        self.directory = directory
        self.model = model
        self.agent = agent
        self.username_env = username_env
        self.password_env = password_env
        self.timeout = float(timeout)
        self.wait_timeout = float(wait_timeout)
        self.poll_seconds = float(poll_seconds)
        self.quiet_seconds = float(quiet_seconds)
        self.stall_timeout = float(stall_timeout)
        self.system_prompt = system_prompt
        self.packet_budget_bytes = int(packet_budget_bytes)
        self.event_kinds: list[str] = list(
            event_kinds
            if event_kinds is not None
            else _DEFAULT_MANAGER_EVENT_KINDS
        )
        self.poll_interval_seconds = float(poll_interval_seconds)
        self.debounce_seconds = float(debounce_seconds)
        self.consumer_prefix = consumer_prefix
        self.max_batch_size = int(max_batch_size)

    def build_adapter(self) -> "Any":
        """Construct the configured :class:`OpenCodeManagerAdapter`.

        Imported lazily so the core registry never depends on the manager
        package at import time.
        """
        from .manager.opencode_adapter import OpenCodeManagerAdapter

        return OpenCodeManagerAdapter(
            worker_id=self.worker_id,
            url=self.url,
            directory=self.directory,
            model=self.model,
            agent=self.agent,
            username_env=self.username_env,
            password_env=self.password_env,
            timeout=self.timeout,
            wait_timeout=self.wait_timeout,
            poll_seconds=self.poll_seconds,
            quiet_seconds=self.quiet_seconds,
            stall_timeout=self.stall_timeout,
            system_prompt=self.system_prompt,
            packet_budget_bytes=self.packet_budget_bytes,
        )


class CostBudgetConfig:
    """Budget limits for one accounting period (Phase 4E brief §9).

    Defaults are safe by construction: zero external invocations, zero
    estimated spend, and a modest escalation budget. ``tokens_per_period``
    is ``None`` when token usage is unmeasured/unlimited; ``0`` forbids any
    token-consuming invocation (unknown usage is never treated as zero).
    """

    def __init__(
        self,
        invocations_per_period: int = 0,
        estimated_cost_per_period: float = 0.0,
        tokens_per_period: Optional[int] = None,
        escalations_per_period: int = 20,
        period: str = "day",
    ) -> None:
        self.invocations_per_period = int(invocations_per_period)
        self.estimated_cost_per_period = float(estimated_cost_per_period)
        self.tokens_per_period = (
            None if tokens_per_period is None else int(tokens_per_period)
        )
        self.escalations_per_period = int(escalations_per_period)
        self.period = period


class CostPolicyConfig:
    """The optional ``cost:`` section of the registry (Phase 4E).

    Carries the operating profile, external-inference authorization flags,
    allow-lists, budget limits, per-invocation context/output limits, and
    the model-selection routing ceiling. Deployment details never live here
    beyond provider/model *identifiers* used for allow-listing; the core
    hardcodes no provider.
    """

    def __init__(
        self,
        profile: str = DEFAULT_PROFILE,
        external_inference_enabled: bool = False,
        automatic_external_inference: bool = False,
        allowed_providers: Optional[list[str]] = None,
        allowed_models: Optional[list[str]] = None,
        budget: Optional[CostBudgetConfig] = None,
        max_context_bytes: int = 8192,
        max_output_bytes: int = 4096,
        max_automatic_tier: str = "local_manager",
    ) -> None:
        self.profile = profile
        self.external_inference_enabled = bool(external_inference_enabled)
        self.automatic_external_inference = bool(automatic_external_inference)
        self.allowed_providers: list[str] = list(allowed_providers or [])
        self.allowed_models: list[str] = list(allowed_models or [])
        self.budget = budget or CostBudgetConfig()
        self.max_context_bytes = int(max_context_bytes)
        self.max_output_bytes = int(max_output_bytes)
        self.max_automatic_tier = max_automatic_tier


class BridgeConfig:
    """Parsed worker registry plus bridge-wide defaults."""

    def __init__(
        self,
        workers: list[WorkerConfig],
        mock_defaults: Optional[MockDefaults] = None,
        inference_groups: Optional[list[InferenceGroupConfig]] = None,
        manager: Optional[ManagerConfig] = None,
        cost: Optional[CostPolicyConfig] = None,
        integration_auth_mode: str = "manager_routine",
    ) -> None:
        self.workers = workers
        self.mock_defaults = mock_defaults or MockDefaults()
        #: Aggregate concurrent-job caps for shared inference backends
        #: (Phase 3B R3); empty when the registry declares no ``inference:``
        #: section (fully backward compatible).
        self.inference_groups: list[InferenceGroupConfig] = inference_groups or []
        #: Phase 4D: optional engineering-manager configuration; ``None`` when
        #: the registry declares no ``manager:`` section (manager disabled).
        self.manager: Optional[ManagerConfig] = manager
        #: Phase 4E: optional cost policy; ``None`` when the registry declares
        #: no ``cost:`` section. The service substitutes a default economy-
        #: hybrid policy with external inference disabled and zero automatic
        #: budget (safe by construction).
        self.cost: Optional[CostPolicyConfig] = cost
        #: Phase 4E: integration authorization mode (``manual``,
        #: ``manager_routine`` — default — or ``locked_down``).
        self.integration_auth_mode: str = integration_auth_mode
        self.secure_execution = None


def load_workers(path: str | os.PathLike[str]) -> BridgeConfig:
    """Parse the YAML registry at ``path`` into a :class:`BridgeConfig`.

    Raises :class:`ConfigError` for missing files, malformed YAML, duplicate
    worker ids, empty identifiers, or unsupported adapters.
    """
    path = os.fspath(path)
    if not os.path.exists(path):
        raise ConfigError(f"worker registry file not found: {path}")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw: Any = yaml.safe_load(fh)
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {path}: {exc}") from exc

    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: top level must be a mapping")

    workers_raw = raw.get("workers") or []
    if not isinstance(workers_raw, list):
        raise ConfigError(f"{path}: 'workers' must be a list")

    workers: list[WorkerConfig] = []
    seen: set[str] = set()
    for index, entry in enumerate(workers_raw):
        if not isinstance(entry, dict):
            raise ConfigError(f"{path}: worker entry #{index} must be a mapping")
        worker = _parse_worker(path, entry, index)
        if worker.worker_id in seen:
            raise ConfigError(
                f"{path}: duplicate worker_id {worker.worker_id!r}"
            )
        seen.add(worker.worker_id)
        workers.append(worker)

    mock_defaults = _parse_mock_defaults(path, raw.get("mock"))
    inference_groups = _parse_inference_groups(path, raw.get("inference"))
    _validate_inference_groups(path, workers, inference_groups)
    manager = _parse_manager(path, raw.get("manager"))
    cost = _parse_cost(path, raw.get("cost"))
    integration_auth_mode = _parse_integration_auth(path, raw.get("integration_auth"))
    config = BridgeConfig(
        workers=workers,
        mock_defaults=mock_defaults,
        inference_groups=inference_groups,
        manager=manager,
        cost=cost,
        integration_auth_mode=integration_auth_mode,
    )
    if "secure_execution" in raw:
        from pathlib import Path
        from .secure_execution import OpenCodeRole, SecureExecutionConfig

        secure = raw["secure_execution"]
        keys = {"backend", "quarantine_root", "worker_command", "worker_principals"}
        if (not isinstance(secure, dict) or set(secure) - {'opencode_roles'} != keys or workers or manager is not None
                or not isinstance(secure["quarantine_root"], str)
                or not isinstance(secure["worker_command"], list)
                or not isinstance(secure["worker_principals"], list)
                or not isinstance(secure.get('opencode_roles', []), list)):
            raise ConfigError("invalid secure_execution or incompatible legacy bindings")
        try:
            config.secure_execution = SecureExecutionConfig(Path(secure["quarantine_root"]),
                tuple(secure["worker_command"]), tuple(secure["worker_principals"]), secure["backend"],
                tuple(OpenCodeRole(**role) for role in secure.get('opencode_roles', [])))
        except (TypeError, ValueError) as exc:
            raise ConfigError(str(exc)) from exc
    return config


def _parse_cost(path: str, cost_raw: Any) -> Optional[CostPolicyConfig]:
    """Parse the optional top-level ``cost:`` section (Phase 4E).

    Returns ``None`` when the section is absent (the service then applies
    the safe default policy). Raises :class:`ConfigError` when present but
    malformed — notably a ``local_only`` profile that also enables external
    inference, which is a contradictory configuration.
    """
    if cost_raw is None:
        return None
    if not isinstance(cost_raw, dict):
        raise ConfigError(f"{path}: 'cost' must be a mapping")

    profile = cost_raw.get("profile", DEFAULT_PROFILE)
    if not isinstance(profile, str) or profile not in OPERATING_PROFILES:
        raise ConfigError(
            f"{path}: 'cost.profile' must be one of "
            + ", ".join(OPERATING_PROFILES)
        )

    def _bool(key: str, default: bool) -> bool:
        value = cost_raw.get(key, default)
        if not isinstance(value, bool):
            raise ConfigError(f"{path}: 'cost.{key}' must be a boolean")
        return value

    external_enabled = _bool("external_inference_enabled", False)
    automatic_enabled = _bool("automatic_external_inference", False)
    if profile == "local_only" and external_enabled:
        raise ConfigError(
            f"{path}: 'cost.profile: local_only' is contradictory with "
            "'cost.external_inference_enabled: true' — the local-only "
            "profile prohibits external model invocation"
        )

    def _str_list(key: str) -> list[str]:
        value = cost_raw.get(key, [])
        if not isinstance(value, list) or not all(
            isinstance(item, str) and item.strip() for item in value
        ):
            raise ConfigError(
                f"{path}: 'cost.{key}' must be a list of non-empty strings"
            )
        return [item.strip() for item in value]

    budget_raw = cost_raw.get("budget", {})
    if not isinstance(budget_raw, dict):
        raise ConfigError(f"{path}: 'cost.budget' must be a mapping")

    def _budget_int(key: str, default: int) -> int:
        value = budget_raw.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ConfigError(
                f"{path}: 'cost.budget.{key}' must be an integer >= 0"
            )
        return int(value)

    def _budget_float(key: str, default: float) -> float:
        value = budget_raw.get(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(f"{path}: 'cost.budget.{key}' must be a number >= 0")
        if float(value) < 0:
            raise ConfigError(f"{path}: 'cost.budget.{key}' must be >= 0")
        return float(value)

    tokens_raw = budget_raw.get("tokens_per_period", None)
    if tokens_raw is not None:
        if isinstance(tokens_raw, bool) or not isinstance(tokens_raw, int) or tokens_raw < 0:
            raise ConfigError(
                f"{path}: 'cost.budget.tokens_per_period' must be an integer "
                ">= 0 or null"
            )
    period = budget_raw.get("period", "day")
    if not isinstance(period, str) or period not in BUDGET_PERIODS:
        raise ConfigError(
            f"{path}: 'cost.budget.period' must be one of "
            + ", ".join(BUDGET_PERIODS)
        )

    per_invocation_raw = cost_raw.get("per_invocation", {})
    if not isinstance(per_invocation_raw, dict):
        raise ConfigError(f"{path}: 'cost.per_invocation' must be a mapping")

    def _per_invocation_int(key: str, default: int) -> int:
        value = per_invocation_raw.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ConfigError(
                f"{path}: 'cost.per_invocation.{key}' must be an integer >= 1"
            )
        return int(value)

    routing_raw = cost_raw.get("routing", {})
    if not isinstance(routing_raw, dict):
        raise ConfigError(f"{path}: 'cost.routing' must be a mapping")
    max_automatic_tier = routing_raw.get("max_automatic_tier", "local_manager")
    if not isinstance(max_automatic_tier, str) or max_automatic_tier not in EXECUTION_TIERS:
        raise ConfigError(
            f"{path}: 'cost.routing.max_automatic_tier' must be one of "
            + ", ".join(EXECUTION_TIERS)
        )

    budget = CostBudgetConfig(
        invocations_per_period=_budget_int("invocations_per_period", 0),
        estimated_cost_per_period=_budget_float("estimated_cost_per_period", 0.0),
        tokens_per_period=tokens_raw,
        escalations_per_period=_budget_int("escalations_per_period", 20),
        period=period,
    )
    return CostPolicyConfig(
        profile=profile,
        external_inference_enabled=external_enabled,
        automatic_external_inference=automatic_enabled,
        allowed_providers=_str_list("allowed_providers"),
        allowed_models=_str_list("allowed_models"),
        budget=budget,
        max_context_bytes=_per_invocation_int("max_context_bytes", 8192),
        max_output_bytes=_per_invocation_int("max_output_bytes", 4096),
        max_automatic_tier=max_automatic_tier,
    )


def _parse_integration_auth(path: str, auth_raw: Any) -> str:
    """Parse the optional top-level ``integration_auth:`` section (Phase
    4E). Returns the mode; ``manager_routine`` when the section is absent."""
    if auth_raw is None:
        return "manager_routine"
    if not isinstance(auth_raw, dict):
        raise ConfigError(f"{path}: 'integration_auth' must be a mapping")
    mode = auth_raw.get("mode", "manager_routine")
    if not isinstance(mode, str) or mode not in INTEGRATION_AUTH_MODES:
        raise ConfigError(
            f"{path}: 'integration_auth.mode' must be one of "
            + ", ".join(INTEGRATION_AUTH_MODES)
        )
    return mode


def _parse_manager(path: str, manager_raw: Any) -> Optional[ManagerConfig]:
    """Parse the optional top-level ``manager:`` section (Phase 4D).

    Returns ``None`` when the section is absent (manager disabled). Raises
    :class:`ConfigError` when present but malformed — notably a missing
    ``url``, which is the one field with no sane default.
    """
    if manager_raw is None:
        return None
    if not isinstance(manager_raw, dict):
        raise ConfigError(f"{path}: 'manager' must be a mapping")

    url = manager_raw.get("url")
    if not isinstance(url, str) or not url.strip():
        raise ConfigError(f"{path}: 'manager.url' is required and must be a string")

    def _num(key: str, default: float) -> float:
        value = manager_raw.get(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(f"{path}: 'manager.{key}' must be a number")
        return float(value)

    def _int(key: str, default: int) -> int:
        value = manager_raw.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ConfigError(
                f"{path}: 'manager.{key}' must be an integer >= 1"
            )
        return int(value)

    event_kinds_raw = manager_raw.get("event_kinds")
    if event_kinds_raw is None:
        event_kinds = None
    elif not isinstance(event_kinds_raw, list) or not all(
        isinstance(k, str) and k.strip() for k in event_kinds_raw
    ):
        raise ConfigError(
            f"{path}: 'manager.event_kinds' must be a list of non-empty strings"
        )
    else:
        event_kinds = [k.strip() for k in event_kinds_raw]

    system_prompt = manager_raw.get("system_prompt")
    if system_prompt is not None and not isinstance(system_prompt, str):
        raise ConfigError(f"{path}: 'manager.system_prompt' must be a string")

    directory = manager_raw.get("directory")
    if directory is not None and not isinstance(directory, str):
        raise ConfigError(f"{path}: 'manager.directory' must be a string")

    model = manager_raw.get("model")
    if model is not None and (not isinstance(model, str) or not model.strip()):
        raise ConfigError(f"{path}: 'manager.model' must be a non-empty string")

    agent = manager_raw.get("agent")
    if agent is not None and (not isinstance(agent, str) or not agent.strip()):
        raise ConfigError(f"{path}: 'manager.agent' must be a non-empty string")

    return ManagerConfig(
        url=url.strip(),
        worker_id=str(manager_raw.get("worker_id", "manager")),
        directory=directory,
        model=model.strip() if model else None,
        agent=agent.strip() if agent else None,
        username_env=str(
            manager_raw.get("username_env", "OPENCODE_MANAGER_USERNAME")
        ),
        password_env=str(
            manager_raw.get("password_env", "OPENCODE_MANAGER_PASSWORD")
        ),
        timeout=_num("timeout", 30.0),
        wait_timeout=_num("wait_timeout", 300.0),
        poll_seconds=_num("poll_seconds", 0.5),
        quiet_seconds=_num("quiet_seconds", 2.0),
        stall_timeout=_num("stall_timeout", 120.0),
        system_prompt=system_prompt,
        packet_budget_bytes=_int("packet_budget_bytes", 8192),
        event_kinds=event_kinds,
        poll_interval_seconds=_num("poll_interval_seconds", 5.0),
        debounce_seconds=_num("debounce_seconds", 2.0),
        consumer_prefix=str(manager_raw.get("consumer_prefix", "manager")),
        max_batch_size=_int("max_batch_size", 20),
    )


def _parse_inference_groups(
    path: str, inference_raw: Any
) -> list[InferenceGroupConfig]:
    """Parse the optional top-level ``inference:`` group-cap section."""
    if inference_raw is None:
        return []
    if not isinstance(inference_raw, list):
        raise ConfigError(f"{path}: 'inference' must be a list")
    groups: list[InferenceGroupConfig] = []
    seen: set[str] = set()
    for index, entry in enumerate(inference_raw):
        if not isinstance(entry, dict):
            raise ConfigError(f"{path}: inference entry #{index} must be a mapping")
        group = entry.get("group")
        cap = entry.get("max_concurrent_jobs")
        if not isinstance(group, str) or not group.strip():
            raise ConfigError(
                f"{path}: inference entry #{index} needs a non-empty 'group'"
            )
        if isinstance(cap, bool) or not isinstance(cap, int) or cap < 1:
            raise ConfigError(
                f"{path}: inference entry #{index} needs an integer "
                "'max_concurrent_jobs' >= 1"
            )
        if group in seen:
            raise ConfigError(f"{path}: duplicate inference group {group!r}")
        seen.add(group)
        groups.append(InferenceGroupConfig(group=group, max_concurrent_jobs=cap))
    return groups


def _validate_inference_groups(
    path: str,
    workers: list[WorkerConfig],
    inference_groups: list[InferenceGroupConfig],
) -> None:
    """Cross-check worker group references against the declared sections."""
    declared = {g.group for g in inference_groups}
    for worker in workers:
        group = worker.inference_group
        if group is None:
            continue
        if not group.strip():
            raise ConfigError(
                f"{path}: worker {worker.worker_id!r}: 'inference_group' must "
                "be a non-empty string"
            )
        if group not in declared:
            raise ConfigError(
                f"{path}: worker {worker.worker_id!r}: inference_group "
                f"{group!r} is not declared under 'inference'"
            )
    used = {w.inference_group for w in workers if w.inference_group}
    for g in inference_groups:
        if g.group not in used:
            logger.warning(
                "%s: inference group %r is declared but used by no worker",
                path,
                g.group,
            )


def _parse_worker(path: str, entry: dict[str, Any], index: int) -> WorkerConfig:
    worker_id = entry.get("worker_id")
    if not isinstance(worker_id, str) or not worker_id.strip():
        raise ConfigError(
            f"{path}: worker entry #{index} needs a non-empty 'worker_id'"
        )
    machine = entry.get("machine")
    if not isinstance(machine, str) or not machine.strip():
        raise ConfigError(
            f"{path}: worker {worker_id!r} needs a non-empty 'machine'"
        )
    adapter = entry.get("adapter", "mock")
    if not isinstance(adapter, str) or adapter not in SUPPORTED_ADAPTERS:
        raise ConfigError(
            f"{path}: worker {worker_id!r} has unsupported adapter "
            f"{adapter!r} (supported: {', '.join(SUPPORTED_ADAPTERS)})"
        )
    try:
        return WorkerConfig(**entry)
    except Exception as exc:  # pydantic validation errors
        raise ConfigError(f"{path}: worker {worker_id!r} is invalid: {exc}") from exc


def _parse_mock_defaults(path: str, mock_raw: Any) -> MockDefaults:
    if mock_raw is None:
        return MockDefaults()
    if not isinstance(mock_raw, dict):
        raise ConfigError(f"{path}: 'mock' must be a mapping")
    delay = mock_raw.get("delay_seconds", _DEFAULT_MOCK_DELAY_SECONDS)
    try:
        delay = float(delay)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{path}: 'mock.delay_seconds' must be a number") from exc
    return MockDefaults(delay_seconds=delay)
