"""Phase 4B: service-level recovery tests.

Covers the non-destructive restart behavior end to end through
``BridgeService``: pending bookkeeping for unlocatable sessions, the bounded
retry loop (recovery on a later attempt, exhaustion with an explicit
infrastructure-classified failure), cancel-request honoring, and the legacy
fallback for adapters without recovery capability.
"""

import asyncio

import pytest

from agent_bridge.jobs import JobState
from agent_bridge.models import ERROR_CLASS_INFRASTRUCTURE
from agent_bridge.service import BridgeService

from fake_opencode import FakeOpenCode


@pytest.fixture()
def fake(monkeypatch):
    monkeypatch.delenv("OPENCODE_SERVER_USERNAME", raising=False)
    monkeypatch.delenv("OPENCODE_SERVER_PASSWORD", raising=False)
    f = FakeOpenCode()
    f.start()
    yield f
    f.stop()


def write_config(tmp_path, url):
    path = tmp_path / "workers.yaml"
    path.write_text(
        f"""
workers:
  - worker_id: oc1
    machine: local
    adapter: opencode
    available: true
    metadata:
      opencode:
        url: {url}
        poll_seconds: 0.05
"""
    )
    return str(path)


def make_running_job(service, job_task="t"):
    job = service.manager.create_job(job_task, "/repo/x", worker_id="oc1")
    service.manager.assign_worker(job.job_id, "oc1")
    service.manager.mark_running(job.job_id)
    return job


async def test_pending_bookkeeping_survives_restart(fake, tmp_path):
    """A RUNNING job with no locatable session becomes pending; the
    bookkeeping lives in job metadata, so a second restart resumes the same
    budget instead of starting over."""
    db = str(tmp_path / "jobs.db")
    config = write_config(tmp_path, fake.url)

    first = BridgeService(db, config)
    job = make_running_job(first)
    summary = await first.startup()
    assert summary["pending"] == 1
    await first.shutdown()

    second = BridgeService(db, config)
    summary2 = await second.startup()
    assert summary2["pending"] == 1
    recovered = second.manager.get_job(job.job_id)
    assert recovered.state is JobState.RUNNING
    assert recovered.metadata["recovery"]["pending"] is True
    assert recovered.metadata["recovery"]["attempts"] == 1
    await second.shutdown()


async def test_retry_loop_collects_session_that_appears(fake, tmp_path):
    """The bounded retry loop re-classifies: once the session shows up and
    has settled, the job is collected — no restart needed."""
    db = str(tmp_path / "jobs.db")
    config = write_config(tmp_path, fake.url)

    service = BridgeService(
        db, config,
        recovery_max_attempts=5,
        recovery_retry_interval_seconds=0.05,
    )
    job = make_running_job(service)
    await service.startup()
    assert service.manager.get_job(job.job_id).state is JobState.RUNNING

    # The session appears (settled) after the first classification.
    sid = fake.create_session(
        "/repo/x", f"agent-bridge {job.job_id}", {"bridge_job_id": job.job_id}
    )
    fake.sessions[sid]["messages"].append(
        {
            "info": {
                "id": "msg_done",
                "role": "assistant",
                "time": {"created": 1, "completed": 2},
            },
            "parts": [{"type": "text", "text": "finished late"}],
        }
    )

    deadline = asyncio.get_event_loop().time() + 5.0
    while asyncio.get_event_loop().time() < deadline:
        current = service.manager.get_job(job.job_id)
        if current.state is JobState.COMPLETED:
            break
        await asyncio.sleep(0.05)
    assert service.manager.get_job(job.job_id).state is JobState.COMPLETED
    await service.shutdown()


async def test_retry_exhaustion_fails_with_infrastructure(fake, tmp_path):
    """A session that never appears exhausts the retry budget and is failed
    explicitly — classified infrastructure, with a restart-aware message."""
    db = str(tmp_path / "jobs.db")
    config = write_config(tmp_path, fake.url)

    service = BridgeService(
        db, config,
        recovery_max_attempts=2,
        recovery_retry_interval_seconds=0.05,
    )
    job = make_running_job(service)
    await service.startup()

    deadline = asyncio.get_event_loop().time() + 5.0
    while asyncio.get_event_loop().time() < deadline:
        current = service.manager.get_job(job.job_id)
        if current.state is JobState.FAILED:
            break
        await asyncio.sleep(0.05)

    failed = service.manager.get_job(job.job_id)
    assert failed.state is JobState.FAILED
    assert failed.error_class == ERROR_CLASS_INFRASTRUCTURE
    assert "restart" in failed.error
    assert "reconciliation attempts" in failed.error
    await service.shutdown()


async def test_cancel_request_survives_restart(fake, tmp_path):
    """A CANCEL_REQUESTED job is honored at restart: the session is aborted
    and the job confirmed CANCELLED — the cancel is not lost."""
    db = str(tmp_path / "jobs.db")
    config = write_config(tmp_path, fake.url)

    first = BridgeService(db, config)
    job = make_running_job(first)
    sid = fake.create_session(
        "/repo/x", f"agent-bridge {job.job_id}", {"bridge_job_id": job.job_id}
    )
    first.manager.request_cancel(job.job_id)
    assert first.manager.get_job(job.job_id).state is JobState.CANCEL_REQUESTED
    await first.shutdown()

    second = BridgeService(db, config)
    summary = await second.startup()
    assert summary["reconciled"] == 1  # cancel honored counts as reconciled
    confirmed = second.manager.get_job(job.job_id)
    assert confirmed.state is JobState.CANCELLED
    assert sid in fake.aborted_sessions
    await second.shutdown()


async def test_mock_worker_falls_back_to_legacy_recovery(tmp_path):
    """Adapters without recovery capability (the stateless mock) keep the
    legacy crash-recovery semantics, now infrastructure-classified."""
    config_path = tmp_path / "workers.yaml"
    config_path.write_text(
        """
mock:
  delay_seconds: 0.05
workers:
  - worker_id: w1
    machine: local
    adapter: mock
    available: true
"""
    )
    db = str(tmp_path / "jobs.db")
    service = BridgeService(db, str(config_path))
    job = service.manager.create_job("t", "/r", worker_id="w1")
    service.manager.assign_worker(job.job_id, "w1")
    service.manager.mark_running(job.job_id)

    restarted = BridgeService(db, str(config_path))
    summary = await restarted.startup()
    # The mock adapter cannot classify; legacy recovery applies.
    assert summary["recovered"] == 1
    failed = restarted.manager.get_job(job.job_id)
    assert failed.state is JobState.FAILED
    assert failed.error_class == ERROR_CLASS_INFRASTRUCTURE
    assert "restart" in failed.error
    await restarted.shutdown()
