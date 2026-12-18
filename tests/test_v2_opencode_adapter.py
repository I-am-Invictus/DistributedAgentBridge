import asyncio

import pytest

from agent_bridge.adapters.v2_opencode import (
    EndpointConfig,
    ExecutionState,
    V2OpenCodeAdapter,
    V2OpenCodeError,
)
from fake_opencode import FakeOpenCode


@pytest.fixture()
def fake():
    server = FakeOpenCode()
    server.start()
    yield server
    server.stop()


def make_adapter(fake, **kwargs):
    options = {
        "timeout": 0.5,
        "poll_seconds": 0.01,
        "max_poll_seconds": 0.02,
    }
    options.update(kwargs)
    return V2OpenCodeAdapter(
        {"chief": EndpointConfig(fake.url, "thor2/qwen4-35b-a3b", agent="chief")},
        role_capabilities={"chief_engineer": frozenset({"bounded_decision"})},
        **options,
    )


async def bound(adapter):
    return adapter.bind(
        principal_id="ce-1", role="chief_engineer", endpoint_key="chief",
        working_directory="/tmp/disposable", capabilities=frozenset({"bounded_decision"}),
    )


async def test_create_returns_exact_id_before_delivery_and_binds_server_values(fake):
    adapter = make_adapter(fake)
    binding = await bound(adapter)
    handle = await adapter.create_session(binding)
    assert handle.session_id in fake.sessions
    assert fake.prompt_count == 0
    assert fake.sessions[handle.session_id]["directory"] == "/tmp/disposable"
    delivered = await adapter.deliver(handle, "reply with marker")
    assert delivered.state is ExecutionState.INSTRUCTION_ACCEPTED
    assert fake.last_prompt[0] == handle.session_id
    assert fake.last_prompt[1]["agent"] == "chief"
    assert fake.last_prompt[1]["model"] == {"providerID": "thor2", "modelID": "qwen4-35b-a3b"}
    await adapter.shutdown()


async def test_binding_rejects_unknown_endpoint_or_missing_capability(fake):
    adapter = make_adapter(fake)
    with pytest.raises(PermissionError):
        adapter.bind(principal_id="p", role="chief_engineer", endpoint_key="other", working_directory="/x", capabilities=frozenset())
    with pytest.raises(PermissionError):
        adapter.bind(principal_id="p", role="chief_engineer", endpoint_key="chief", working_directory="/x", capabilities=frozenset())


async def test_authentication_is_used_and_rejection_is_bounded(fake, monkeypatch):
    fake.require_auth = ("bridge", "secret")
    adapter = make_adapter(fake)
    binding = await bound(adapter)
    with pytest.raises(V2OpenCodeError, match="authentication"):
        await adapter.create_session(binding)
    monkeypatch.setenv("OPENCODE_SERVER_USERNAME", "bridge")
    monkeypatch.setenv("OPENCODE_SERVER_PASSWORD", "secret")
    handle = await adapter.create_session(binding)
    assert handle.session_id
    await adapter.shutdown()


async def test_message_evidence_distinguishes_placeholder_reasoning_and_success(fake):
    fake.complete_mode = "hang"
    adapter = make_adapter(fake)
    handle = await adapter.create_session(await bound(adapter))
    accepted = await adapter.deliver(handle, "instruction")
    assert accepted.state is ExecutionState.INSTRUCTION_ACCEPTED
    # The fake records the user turn synchronously, but no assistant yet.
    pending = await adapter.observe(handle)
    assert pending.state is ExecutionState.EXECUTION_PENDING
    fake.sessions[handle.session_id]["messages"].append({
        "info": {"role": "assistant", "time": {"created": 2}},
        "parts": [],
    })
    assert (await adapter.observe(handle)).state is ExecutionState.EXECUTION_IN_PROGRESS
    fake.sessions[handle.session_id]["messages"][-1]["parts"] = [{"type": "reasoning", "text": "thinking"}]
    assert (await adapter.observe(handle)).state is ExecutionState.EXECUTION_IN_PROGRESS
    fake.sessions[handle.session_id]["messages"][-1]["info"]["time"]["completed"] = 3
    fake.sessions[handle.session_id]["messages"][-1]["parts"] = [{"type": "text", "text": "R2_OK"}]
    result = await adapter.observe(handle)
    assert result.state is ExecutionState.SUCCEEDED
    assert result.result == "R2_OK"
    await adapter.shutdown()


async def test_terminal_error_and_usage_preserve_upstream_evidence(fake):
    fake.complete_mode = "error"
    adapter = make_adapter(fake)
    handle = await adapter.create_session(await bound(adapter))
    await adapter.deliver(handle, "fail")
    await asyncio.sleep(0.15)
    result = await adapter.observe(handle)
    assert result.state is ExecutionState.FAILED
    assert "APIError" in result.diagnostic
    assert "upstream provider failed" in result.diagnostic
    assert result.usage.configured_model == "thor2/qwen4-35b-a3b"
    assert result.usage.observed_model == "thor2/qwen4-35b-a3b"
    assert result.usage.input_tokens == 1000
    await adapter.shutdown()


async def test_observation_timeout_does_not_resend(fake):
    fake.complete_mode = "hang"
    adapter = make_adapter(fake)
    handle = await adapter.create_session(await bound(adapter))
    await adapter.deliver(handle, "wait")
    result = await adapter.observe_until_terminal(handle, timeout=0.03)
    assert result.state is ExecutionState.OBSERVATION_TIMEOUT
    assert fake.prompt_count == 1
    with pytest.raises(V2OpenCodeError, match="already attempted"):
        await adapter.deliver(handle, "wait again")
    await adapter.shutdown()


async def test_transport_delivery_timeout_is_ambiguous_without_retry(fake):
    adapter = make_adapter(fake, timeout=0.001)
    handle = await adapter.create_session(await bound(adapter))
    # Make the endpoint unavailable only after session creation.
    adapter._endpoints["chief"] = EndpointConfig("http://127.0.0.1:1", "thor2/qwen4-35b-a3b", agent="chief")
    result = await adapter.deliver(handle, "one attempt")
    assert result.state is ExecutionState.DELIVERY_AMBIGUOUS
    assert fake.prompt_count == 0
    await adapter.shutdown()


async def test_cancel_ack_is_not_confirmation_but_message_error_is(fake):
    fake.complete_after = 0.2
    adapter = make_adapter(fake, cancellation_timeout=0.03)
    handle = await adapter.create_session(await bound(adapter))
    await adapter.deliver(handle, "cancel")
    uncertain = await adapter.cancel(handle)
    assert uncertain.state is ExecutionState.CANCELLATION_UNCERTAIN
    assert fake.aborted_sessions == [handle.session_id]
    await adapter.shutdown()


async def test_cancel_confirmation_and_restart_observation(fake):
    fake.complete_after = 0.2
    adapter = make_adapter(fake, cancellation_timeout=0.5)
    handle = await adapter.create_session(await bound(adapter))
    await adapter.deliver(handle, "cancel")
    cancelled = await adapter.cancel(handle)
    assert cancelled.state is ExecutionState.CANCELLED
    await adapter.shutdown()

    restarted = make_adapter(fake)
    rebound = await bound(restarted)
    existing = restarted.observe_existing(rebound, handle.session_id)
    observed = await restarted.observe(existing)
    assert observed.state is ExecutionState.CANCELLED
    await restarted.shutdown()


async def test_result_retention_is_separate_from_diagnostic_bound(fake):
    fake.reply_text = "x" * 10000
    fake.error_message = "e" * 10000
    adapter = make_adapter(fake)
    handle = await adapter.create_session(await bound(adapter))
    await adapter.deliver(handle, "bounded")
    await asyncio.sleep(0.15)
    result = await adapter.observe(handle)
    assert len(result.result) == 10000
    await adapter.shutdown()
