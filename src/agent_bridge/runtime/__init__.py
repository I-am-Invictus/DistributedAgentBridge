"""Phase 4C: persistent orchestration runtime.

This package decouples engineering-task execution from the lifetime of
individual OpenCode/MCP sessions:

* :mod:`agent_bridge.runtime.protocol` — the versioned JSON request/response
  contract and the operation registry shared by server and client.
* :mod:`agent_bridge.runtime.transport` — the loopback-only HTTP transport
  served by the daemon.
* :mod:`agent_bridge.runtime.daemon` — the long-lived runtime process that
  owns scheduling, monitoring, recovery, and persistence exclusively.
* :mod:`agent_bridge.runtime.client` — the thin-client transport used by MCP
  servers running in daemon-backed mode.
* :mod:`agent_bridge.runtime.__main__` — the ``agent-bridge-runtime`` CLI.

The daemon wraps the existing :class:`~agent_bridge.service.BridgeService`
orchestration runtime; it introduces no second implementation of scheduling,
job lifecycle, or task management.
"""

from .client import DaemonClient, RuntimeUnavailableError
from .daemon import (
    OwnershipConflictError,
    OwnershipLostDuringStartupError,
    RuntimeDaemon,
)
from .protocol import PROTOCOL_VERSION

__all__ = [
    "DaemonClient",
    "RuntimeUnavailableError",
    "OwnershipConflictError",
    "OwnershipLostDuringStartupError",
    "RuntimeDaemon",
    "PROTOCOL_VERSION",
]