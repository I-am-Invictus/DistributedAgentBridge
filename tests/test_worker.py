import asyncio

import pytest

from agent_bridge.adapters.base import WorkerUnavailableError
from agent_bridge.models import Job
from agent_bridge.worker import MockWorker


def make_job(**metadata):
    return Job(job_id="j1", task="t", repo_path="/r", metadata=metadata)


async def test_submit_runs_and_finishes(mock_worker, events, finishes):
    await mock_worker.submit(make_job())
    await asyncio.sleep(0.2)
    assert len(finishes) == 1
    job_id, result, error, cancelled = finishes[0]
    assert job_id == "j1"
    assert error is None
    assert cancelled is False
    assert result is not None and result["summary"]
    assert any(level == "INFO" for _, level, _ in events)


async def test_fail_override_via_metadata(mock_worker, finishes):
    job = make_job(mock={"delay_seconds": 0.01, "fail": True, "error": "boom"})
    await mock_worker.submit(job)
    await asyncio.sleep(0.1)
    assert len(finishes) == 1
    assert finishes[0][2] == "boom"
    assert finishes[0][3] is False


async def test_cancel_is_acknowledged_and_confirmed(mock_worker, finishes):
    job = make_job(mock={"delay_seconds": 1.0})
    await mock_worker.submit(job)
    assert await mock_worker.cancel(job.job_id) is True
    await asyncio.sleep(0.15)
    assert len(finishes) == 1
    assert finishes[0][3] is True
    assert finishes[0][1] is None


async def test_cancel_unknown_job_returns_false(mock_worker):
    assert await mock_worker.cancel("nope") is False


async def test_duplicate_submit_raises(mock_worker):
    job = make_job()
    await mock_worker.submit(job)
    with pytest.raises(WorkerUnavailableError):
        await mock_worker.submit(job)
    await mock_worker.shutdown()


async def test_status_reflects_running(mock_worker):
    job = make_job(mock={"delay_seconds": 0.2})
    assert await mock_worker.status(job.job_id) == {"running": False}
    await mock_worker.submit(job)
    assert await mock_worker.status(job.job_id) == {"running": True}
    await mock_worker.shutdown()


async def test_shutdown_cancels_running_without_finish(mock_worker, finishes):
    job = make_job(mock={"delay_seconds": 1.0})
    await mock_worker.submit(job)
    await mock_worker.shutdown()
    assert finishes == []