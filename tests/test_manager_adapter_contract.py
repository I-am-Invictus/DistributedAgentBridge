"""Phase 4D acceptance criterion 5: manager-adapter replaceability.

The *same* contract is run against the scripted stub and the OpenCode-backed
adapter (hermetic: a fake OpenCode server, no real inference). Passing both
proves the :class:`ManagerAdapter` seam is genuinely replaceable — swapping the
manager backend changes only the adapter, never the runtime.
"""

import asyncio
import json

import pytest

from agent_bridge.manager.adapter import ManagerAdapter
from agent_bridge.manager.models import ManagerDecision, ManagerPacket
from agent_bridge.manager.opencode_adapter import OpenCodeManagerAdapter

from fake_opencode import FakeOpenCode
from manager_stub import ScriptedManagerAdapter


def _packet(batch_id: str = "batch-contract") -> ManagerPacket:
    return ManagerPacket(
        batch_id=batch_id, project_id="proj-1", cursor_start=1, cursor_end=3
    )


async def _run_manager_contract(adapter: ManagerAdapter) -> ManagerDecision:
    """The adapter-independent contract every manager backend must satisfy."""
    assert isinstance(adapter, ManagerAdapter)
    # Availability is a synchronous boolean.
    assert isinstance(adapter.is_available(), bool)

    packet = _packet()
    decision = await adapter.invoke(packet)
    # The decision is a validated ManagerDecision bound to the packet's id.
    assert isinstance(decision, ManagerDecision)
    assert decision.batch_id == packet.batch_id
    return decision


# ------------------------------------------------------------------ stub


async def test_stub_adapter_passes_contract():
    adapter = ScriptedManagerAdapter(
        decisions=[ManagerDecision(batch_id="ignored", rationale="stub")]
    )
    decision = await _run_manager_contract(adapter)
    assert decision.rationale == "stub"
    assert adapter.call_count == 1
    await adapter.shutdown()
    assert adapter.shutdown_called


# -------------------------------------------------------------- OpenCode


def _decision_reply(payload: dict) -> str:
    return "Decision:\n```json\n" + json.dumps(payload) + "\n```"


async def test_opencode_adapter_passes_contract():
    fake = FakeOpenCode()
    fake.complete_after = 0.05
    fake.reply_text = _decision_reply(
        {"batch_id": "ignored", "rationale": "opencode", "principal_questions": ["q?"]}
    )
    url = fake.start()
    adapter = OpenCodeManagerAdapter(
        "manager", url=url, poll_seconds=0.05, quiet_seconds=0.1, wait_timeout=10
    )
    try:
        decision = await _run_manager_contract(adapter)
        assert decision.rationale == "opencode"
        assert decision.principal_questions == ["q?"]
    finally:
        await adapter.shutdown()
        fake.stop()


async def test_opencode_manager_is_stateless_per_batch():
    """Each invocation creates a fresh session; none is left active."""
    fake = FakeOpenCode()
    fake.complete_after = 0.05
    fake.reply_text = _decision_reply({"batch_id": "x", "rationale": "r1"})
    url = fake.start()
    adapter = OpenCodeManagerAdapter(
        "manager", url=url, poll_seconds=0.05, quiet_seconds=0.1, wait_timeout=10
    )
    try:
        await adapter.invoke(_packet("batch-1"))
        sessions_after_first = len(fake.sessions)
        # The first session settled (idle), i.e. the manager is not active.
        statuses = {s["status"] for s in fake.sessions.values()}
        assert statuses == {"idle"}

        fake.reply_text = _decision_reply({"batch_id": "x", "rationale": "r2"})
        await adapter.invoke(_packet("batch-2"))
        # A second, distinct session was created (stateless-per-batch).
        assert len(fake.sessions) == sessions_after_first + 1
        # Still no active session between/after batches.
        assert {s["status"] for s in fake.sessions.values()} == {"idle"}
    finally:
        await adapter.shutdown()
        fake.stop()


async def test_opencode_adapter_invalid_reply_raises():
    """An unparseable manager reply fails the invocation (batch redelivers)."""
    from agent_bridge.manager.opencode_adapter import ManagerInvokeError

    fake = FakeOpenCode()
    fake.complete_after = 0.05
    fake.reply_text = "I think we should approve, but I have no JSON for you."
    url = fake.start()
    adapter = OpenCodeManagerAdapter(
        "manager", url=url, poll_seconds=0.05, quiet_seconds=0.1, wait_timeout=10
    )
    try:
        with pytest.raises(ManagerInvokeError):
            await adapter.invoke(_packet())
    finally:
        await adapter.shutdown()
        fake.stop()


async def test_opencode_adapter_server_error_raises():
    from agent_bridge.manager.opencode_adapter import ManagerInvokeError

    fake = FakeOpenCode()
    fake.complete_after = 0.05
    fake.complete_mode = "error"
    fake.error_name = "ProviderError"
    fake.error_message = "upstream down"
    url = fake.start()
    adapter = OpenCodeManagerAdapter(
        "manager", url=url, poll_seconds=0.05, quiet_seconds=0.1, wait_timeout=10
    )
    try:
        with pytest.raises(ManagerInvokeError):
            await adapter.invoke(_packet())
    finally:
        await adapter.shutdown()
        fake.stop()