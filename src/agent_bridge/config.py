"""Worker registry loaded from a YAML file.

The YAML file is the *only* place hostnames, model names, and inference
endpoints may appear; core code never hardcodes any deployment detail.
Workers whose inference environment differs from their execution environment
are fully supported: ``machine`` names the agent execution host, while
``inference_endpoint`` is opaque metadata the core never dereferences.

Expected shape::

    mock:
      delay_seconds: 2.0
    workers:
      - worker_id: thor128-2-qwen4
        machine: thor128-2
        worker_type: remote-model
        model: qwen4-35b-a3b
        adapter: mock
        available: true
"""

from __future__ import annotations

import os
from typing import Any, Optional

import yaml

from .models import WorkerConfig

SUPPORTED_ADAPTERS: tuple[str, ...] = ("mock", "opencode")

_DEFAULT_MOCK_DELAY_SECONDS = 2.0


class ConfigError(Exception):
    """Raised when the worker registry file is missing or invalid."""


class MockDefaults:
    """Defaults applied to mock workers (per-job overrides win)."""

    def __init__(self, delay_seconds: float = _DEFAULT_MOCK_DELAY_SECONDS) -> None:
        self.delay_seconds = float(delay_seconds)


class BridgeConfig:
    """Parsed worker registry plus bridge-wide defaults."""

    def __init__(
        self,
        workers: list[WorkerConfig],
        mock_defaults: Optional[MockDefaults] = None,
    ) -> None:
        self.workers = workers
        self.mock_defaults = mock_defaults or MockDefaults()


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
    return BridgeConfig(workers=workers, mock_defaults=mock_defaults)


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