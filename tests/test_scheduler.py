import pytest

from agent_bridge.adapters.base import WorkerAdapter, WorkerUnavailableError
from agent_bridge.models import JobState, WorkerConfig
from agent_bridge.scheduler import Scheduler


class StubAdapter(WorkerAdapter):
    """Minimal adapter for scheduler tests; records calls, runs nothing."""

    def __init__(self, worker_id="stub", available=True, submit_error=None):
        self.worker_id = worker_id
        self._available = available
        self._submit_error = submit_error
        self.submitted = []
        self.cancelled = []
        self.shutdown_called = False

    def is_available(self):
        return self._available

    async def submit(self, job):
        if self._submit_error is not None:
            raise self._submit_error
        self.submitted.append(job.job_id)

    async def status(self, job_id):
        return {}

    async def get_result(self, job_id):
        return None

    async def cancel(self, job_id):
        self.cancelled.append(job_id)
        return True

    async def shutdown(self):
        self.shutdown_called = True


def config(worker_id="w1", **kwargs):
    return WorkerConfig(worker_id=worker_id, machine="m", **kwargs)


def test_register_id_mismatch_raises(manager):
    sched = Scheduler(manager)
    with pytest.raises(ValueError):
        sched.register(config("a"), StubAdapter(worker_id="b"))


async def test_dispatch_job_running(manager, scheduler):
    job = manager.create_job("t", "/r")
    dispatched = await scheduler.dispatch_job(job)
    assert dispatched.state is JobState.RUNNING
    assert dispatched.worker_id == "w1"


async def test_dispatch_non_queued_is_noop(manager, scheduler):
    job = manager.create_job("t", "/r")
    manager.assign_worker(job.job_id, "w1")
    dispatched = await scheduler.dispatch_job(job)
    assert dispatched.state is JobState.ASSIGNED


async def test_dispatch_suspended_project_stays_queued(manager):
    allowed = lambda job: False
    sched = Scheduler(manager, dispatch_allowed=allowed)
    sched.register(config(), StubAdapter("w1"))
    job = manager.create_job("suspended", "/r", worker_id="w1")
    dispatched = await sched.dispatch_job(job)
    assert dispatched.state is JobState.QUEUED
    assert any("project execution is suspended" in rec.message for rec in manager.get_logs(job.job_id))


async def test_dispatch_unknown_explicit_worker_raises(manager, scheduler):
    job = manager.create_job("t", "/r", worker_id="ghost")
    with pytest.raises(WorkerUnavailableError):
        await scheduler.dispatch_job(job)


async def test_dispatch_without_workers_stays_queued(manager):
    sched = Scheduler(manager)
    job = manager.create_job("t", "/r")
    dispatched = await sched.dispatch_job(job)
    assert dispatched.state is JobState.QUEUED
    assert any(rec.level == "WARN" for rec in manager.get_logs(job.job_id))


async def test_dispatch_unavailable_explicit_worker_stays_queued(manager):
    sched = Scheduler(manager)
    sched.register(config(available=False), StubAdapter("w1"))
    job = manager.create_job("t", "/r", worker_id="w1")
    dispatched = await sched.dispatch_job(job)
    assert dispatched.state is JobState.QUEUED


async def test_dispatch_submit_failure_marks_failed(manager):
    sched = Scheduler(manager)
    sched.register(
        config(), StubAdapter("w1", submit_error=RuntimeError("boom"))
    )
    job = manager.create_job("t", "/r")
    dispatched = await sched.dispatch_job(job)
    assert dispatched.state is JobState.FAILED
    assert "dispatch failed" in dispatched.error


async def test_dispatch_queued_counts(manager, scheduler):
    manager.create_job("a", "/r")
    manager.create_job("b", "/r")
    assert await scheduler.dispatch_queued() == 2


async def test_cancel_running_notifies_adapter(manager):
    sched = Scheduler(manager)
    stub = StubAdapter("w1")
    sched.register(config(), stub)
    job = manager.create_job("t", "/r")
    await sched.dispatch_job(job)
    accepted, updated, message = await sched.cancel(job.job_id)
    assert accepted is True
    assert updated.state is JobState.CANCEL_REQUESTED
    assert stub.cancelled == [job.job_id]
    assert "acknowledged" in message


async def test_cancel_queued_is_immediate(manager, scheduler):
    job = manager.create_job("t", "/r")
    accepted, updated, message = await scheduler.cancel(job.job_id)
    assert accepted is True
    assert updated.state is JobState.CANCELLED
    assert message == "cancelled"


async def test_cancel_terminal_is_rejected(manager, scheduler):
    job = manager.create_job("t", "/r")
    manager.fail_job(job.job_id, "x")
    accepted, updated, message = await scheduler.cancel(job.job_id)
    assert accepted is False
    assert "terminal" in message


async def test_list_workers_reports_availability(manager):
    sched = Scheduler(manager)
    sched.register(config("up"), StubAdapter("up"))
    sched.register(config("down", available=False), StubAdapter("down", available=False))
    statuses = {s.worker_id: s for s in sched.list_workers()}
    assert statuses["up"].available is True
    assert statuses["up"].message == "ready"
    assert statuses["down"].available is False
    assert statuses["down"].message == "marked unavailable in registry"


async def test_list_workers_counts_active_jobs(manager, scheduler):
    job = manager.create_job("t", "/r")
    await scheduler.dispatch_job(job)
    statuses = {s.worker_id: s for s in scheduler.list_workers()}
    assert statuses["w1"].active_jobs == 1


async def test_shutdown_calls_adapters(manager):
    sched = Scheduler(manager)
    stub = StubAdapter("w1")
    sched.register(config(), stub)
    await sched.shutdown()
    assert stub.shutdown_called is True
