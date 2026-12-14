"""The replaceable manager seam (Phase 4D; Phase 4A §9.1).

The engineering manager is reached *only* through :class:`ManagerAdapter`.
Swapping the local model, or the manager for a human operator console, changes
only the adapter implementation and its registry entry — never the runtime.

Contract (Phase 4A §9.1):

- :meth:`invoke` delivers one debounced event batch (a :class:`ManagerPacket`)
  and returns the validated :class:`ManagerDecision`. Implementations may
  create a fresh session per invocation (the default, stateless-per-batch,
  §9.2); between invocations the manager does not exist as a running session.
- :meth:`is_available` reports whether the manager backend can currently serve
  an invocation (synchronous, like :meth:`WorkerAdapter.is_available`).
- :meth:`shutdown` releases resources; persistence is the source of truth.

The manager must not poll worker status, sleep, merge/push/delete git state,
or escalate routine failures (§9.4) — those are runtime responsibilities, and
the packet simply does not offer the manager any way to do them.
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from .models import ManagerDecision, ManagerPacket


class ManagerAdapter(ABC):
    """Contract every engineering-manager backend must implement."""

    #: Stable identifier for the manager backend (matches its registry entry).
    worker_id: str

    @abstractmethod
    def is_available(self) -> bool:
        """True if the manager can currently serve an invocation.

        Synchronous by contract; implementations may keep a cached value
        current via a background health probe.
        """

    @abstractmethod
    async def invoke(self, packet: ManagerPacket) -> ManagerDecision:
        """Deliver one event batch and return the validated decision.

        Implementations own the prompt format (they render ``packet``) and the
        session lifecycle. The decision's ``batch_id`` is bound by the caller;
        implementations should not need to set it themselves.

        Raises on backend failure (unavailable, timeout, unparseable reply);
        the dispatcher then leaves the batch un-acked for redelivery (§8.4).
        """

    @abstractmethod
    async def shutdown(self) -> None:
        """Release resources. No invocation is in flight when this is called;
        an un-acked batch is redelivered after restart (§9.2)."""