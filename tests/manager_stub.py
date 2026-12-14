"""Scripted :class:`ManagerAdapter` stub for hermetic Phase 4D tests.

Implements the manager seam with no backend: tests queue the decisions the
stub should return and inspect the packets it received. This is the
"replaceable adapter" proof half of the contract tests — the same contract is
run against :class:`OpenCodeManagerAdapter` with a fake server.

Not a test module: pytest does not collect ``*_stub`` files.
"""

from __future__ import annotations

from typing import Optional

from agent_bridge.manager.adapter import ManagerAdapter
from agent_bridge.manager.models import ManagerDecision, ManagerPacket


class ScriptedManagerAdapter(ManagerAdapter):
    """Returns queued decisions; records every packet it was invoked with."""

    def __init__(
        self,
        worker_id: str = "manager-stub",
        decisions: Optional[list[ManagerDecision]] = None,
        default_decision: Optional[ManagerDecision] = None,
        available: bool = True,
        invoke_error: Optional[Exception] = None,
    ) -> None:
        self.worker_id = worker_id
        self._decisions: list[ManagerDecision] = list(decisions or [])
        self._default = default_decision
        self._available = available
        self._invoke_error = invoke_error
        #: Packets received, in invocation order.
        self.calls: list[ManagerPacket] = []
        self.shutdown_called = False

    def is_available(self) -> bool:
        return self._available

    async def invoke(self, packet: ManagerPacket) -> ManagerDecision:
        self.calls.append(packet)
        if self._invoke_error is not None:
            raise self._invoke_error
        if self._decisions:
            decision = self._decisions.pop(0)
        elif self._default is not None:
            decision = self._default
        else:
            decision = ManagerDecision(batch_id=packet.batch_id)
        # Mirror the dispatcher's binding: the decision carries the packet's id.
        decision.batch_id = packet.batch_id
        return decision

    async def shutdown(self) -> None:
        self.shutdown_called = True

    @property
    def call_count(self) -> int:
        return len(self.calls)

    def queue(self, *decisions: ManagerDecision) -> None:
        """Append more decisions to the queue (multi-batch simulations).

        Lets a test build later decisions once earlier ones have revealed the
        task ids they must reference (e.g. a decomposition that creates tasks
        a following review verdict needs to name).
        """
        self._decisions.extend(decisions)