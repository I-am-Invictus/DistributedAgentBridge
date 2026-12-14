"""Tests for per-job model/token telemetry (Phase 3B R2, decision D9).

Covers the driver's telemetry extraction (unit) and the end-to-end result
fields via the adapter + fake OpenCode server (integration), including the
backward-compatible case where the server reports no telemetry.
"""

import asyncio
import time

import pytest

from agent_bridge.adapters.opencode import OpenCodeAdapter
from agent_bridge.models import Job

from fake_opencode import FakeOpenCode


def make_job(job_id="job-tele000001", repo="/repo/x", task="implement feature X"):
    return Job(job_id=job_id, task=task, repo_path=repo)


async def wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    raise AssertionError("condition not met within timeout")


# ------------------------------------------------------- unit: extraction


def assistant(msg_id, model=None, tokens=None, completed=True,
              model_id=None, provider_id=None):
    info = {"id": msg_id, "role": "assistant", "time": {"created": 1, "completed": 1 if completed else 0}}
    if model is not None:
        info["model"] = model
    if model_id is not None:
        info["modelID"] = model_id
    if provider_id is not None:
        info["providerID"] = provider_id
    if tokens is not None:
        info["tokens"] = tokens
    return {"info": info, "parts": [{"type": "text", "text": "x"}]}


def user(msg_id="u1"):
    return {"info": {"id": msg_id, "role": "user", "time": {"created": 0}}, "parts": []}


def test_telemetry_sums_tokens_across_turns_and_reports_model():
    messages = [
        user(),
        assistant(
            "a1",
            model={"id": "qwen4-35b-a3b", "providerID": "thor2"},
            tokens={"input": 100, "output": 20, "reasoning": 5},
        ),
        assistant(
            "a2",
            model={"id": "qwen4-35b-a3b", "providerID": "thor2"},
            tokens={"input": 250, "output": 30, "reasoning": 7, "cache": {"read": 9, "write": 0}},
        ),
    ]
    model_used, totals = OpenCodeAdapter._telemetry(messages)
    assert model_used == "thor2/qwen4-35b-a3b"
    assert totals == {"input": 350, "output": 50, "reasoning": 12}


def test_telemetry_last_model_wins_on_switch():
    messages = [
        assistant("a1", model={"id": "m1", "providerID": "p1"}, tokens={"input": 1}),
        assistant("a2", model={"id": "m2", "providerID": "p2"}, tokens={"input": 2}),
    ]
    model_used, totals = OpenCodeAdapter._telemetry(messages)
    assert model_used == "p2/m2"
    assert totals["input"] == 3


def test_telemetry_absent_yields_none_and_empty():
    model_used, totals = OpenCodeAdapter._telemetry([user(), {"info": {"role": "user"}, "parts": []}])
    assert model_used is None
    assert totals == {}


def test_telemetry_model_without_tokens():
    model_used, totals = OpenCodeAdapter._telemetry(
        [assistant("a1", model={"id": "m", "providerID": "p"})]
    )
    assert model_used == "p/m"
    assert totals == {}


def test_telemetry_tokens_without_model():
    model_used, totals = OpenCodeAdapter._telemetry(
        [assistant("a1", tokens={"input": 4, "output": 2, "reasoning": 1})]
    )
    assert model_used is None
    assert totals == {"input": 4, "output": 2, "reasoning": 1}


def test_telemetry_ignores_user_messages_and_malformed_fields():
    messages = [
        {
            "info": {"role": "user", "model": {"id": "x", "providerID": "y"}, "tokens": {"input": 999}},
            "parts": [],
        },
        {"info": {"role": "assistant", "model": "not-a-dict", "tokens": "nope"}, "parts": []},
        assistant("a2", tokens={"input": "bad", "output": 3}),
    ]
    model_used, totals = OpenCodeAdapter._telemetry(messages)
    assert model_used is None
    assert totals == {"input": 0, "output": 3, "reasoning": 0}


def test_telemetry_real_wire_shape_flat_ids():
    # The 1.18.27 wire shape (verified against a live server): assistant info
    # carries flat modelID/providerID strings; tokens include total and cache
    # alongside the counters.
    messages = [
        assistant(
            "a1",
            model_id="qwen4-35b-a3b",
            provider_id="thor2",
            tokens={
                "total": 1250,
                "input": 1000,
                "output": 200,
                "reasoning": 50,
                "cache": {"read": 0, "write": 0},
            },
        )
    ]
    model_used, totals = OpenCodeAdapter._telemetry(messages)
    assert model_used == "thor2/qwen4-35b-a3b"
    assert totals == {"input": 1000, "output": 200, "reasoning": 50}


def test_telemetry_wire_shape_last_model_wins_and_sums_turns():
    messages = [
        assistant("a1", model_id="m1", provider_id="p1",
                  tokens={"input": 1, "output": 2, "reasoning": 0}),
        assistant("a2", model_id="m2", provider_id="p2",
                  tokens={"input": 3, "output": 4, "reasoning": 5}),
    ]
    model_used, totals = OpenCodeAdapter._telemetry(messages)
    assert model_used == "p2/m2"
    assert totals == {"input": 4, "output": 6, "reasoning": 5}


def test_telemetry_wire_shape_requires_both_ids():
    # A bare modelID without providerID is not a usable composite; with no
    # nested model object either, the model stays None (tokens still count).
    messages = [assistant("a1", model_id="m1", tokens={"input": 7})]
    model_used, totals = OpenCodeAdapter._telemetry(messages)
    assert model_used is None
    assert totals == {"input": 7, "output": 0, "reasoning": 0}


# ---------------------------------------------------- integration: result


@pytest.fixture()
def fake():
    f = FakeOpenCode()
    f.start()
    yield f
    f.stop()


@pytest.fixture()
def finishes():
    return []


@pytest.fixture()
def events():
    return []


@pytest.fixture()
def adapter(fake, events, finishes, monkeypatch):
    monkeypatch.delenv("OPENCODE_SERVER_USERNAME", raising=False)
    monkeypatch.delenv("OPENCODE_SERVER_PASSWORD", raising=False)
    return OpenCodeAdapter(
        "oc1",
        url=fake.url,
        timeout=1.0,
        health_interval=0.05,
        poll_seconds=0.05,
        quiet_seconds=0.2,
        stall_timeout=30.0,
        on_event=lambda job_id, level, msg: events.append((job_id, level, msg)),
        on_finish=lambda job_id, res, err, canc: finishes.append((job_id, res, err, canc)),
    )


async def test_result_carries_model_and_token_telemetry(fake, adapter, finishes, events):
    fake.complete_after = 0.05
    job = make_job()
    await adapter.submit(job)

    await wait_for(lambda: finishes)
    _, result, error, cancelled = finishes[0]
    assert error is None and cancelled is False
    assert result["model_used"] == "thor2/qwen4-35b-a3b"
    assert result["input_tokens"] == 1000
    assert result["output_tokens"] == 200
    assert result["reasoning_tokens"] == 50
    assert any("telemetry:" in msg for _, _, msg in events)
    await adapter.shutdown()


async def test_result_telemetry_none_when_server_reports_nothing(
    fake, adapter, finishes, events
):
    fake.telemetry = False
    fake.complete_after = 0.05
    job = make_job()
    await adapter.submit(job)

    await wait_for(lambda: finishes)
    _, result, error, _ = finishes[0]
    assert error is None
    assert result["model_used"] is None
    assert result["input_tokens"] is None
    assert result["output_tokens"] is None
    assert result["reasoning_tokens"] is None
    assert not any("telemetry:" in msg for _, _, msg in events)
    await adapter.shutdown()


async def test_result_telemetry_reflects_configured_model(fake, adapter, finishes):
    fake.provider_id = "local"
    fake.model_id = "qwen3.8-27b"
    fake.message_tokens = {"input": 10, "output": 4, "reasoning": 1}
    fake.complete_after = 0.05
    job = make_job()
    await adapter.submit(job)

    await wait_for(lambda: finishes)
    _, result, error, _ = finishes[0]
    assert error is None
    assert result["model_used"] == "local/qwen3.8-27b"
    assert (result["input_tokens"], result["output_tokens"], result["reasoning_tokens"]) == (10, 4, 1)
    await adapter.shutdown()