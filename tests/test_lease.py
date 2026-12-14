"""Lease v2 semantics (decision D3): heartbeat/TTL takeover, lease_id
fencing of stale owners, and atomic single-dispatch under racing schedulers.

Hermetic by construction: a "foreign owner" is simulated by writing a lease
file whose pid is a live process (the pytest parent) — no real second bridge
is started.
"""

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agent_bridge.adapters.base import WorkerAdapter
from agent_bridge.models import JobState, WorkerConfig
from agent_bridge.scheduler import Scheduler
from agent_bridge.service import BridgeService
from agent_bridge.storage import InvalidTransitionError

CONFIG = """
mock:
  delay_seconds: 5
workers:
  - worker_id: w1
    machine: local
    adapter: mock
    available: true
"""


def _make_service(tmp_path, **kwargs):
    config_path = tmp_path / "workers.yaml"
    config_path.write_text(CONFIG)
    return BridgeService(str(tmp_path / "jobs.db"), str(config_path), **kwargs)


def _read_lease(svc):
    return json.loads(Path(svc.lease_path).read_text())


def _write_foreign_lease(svc, lease_id="new-owner", heartbeat_age_seconds=0.0,
                         ttl_seconds=60):
    """Simulate another bridge process taking over the lease file.

    The pid is the pytest parent: alive for the whole test run, but never
    the process under test.
    """
    stamp = datetime.now(timezone.utc) - timedelta(seconds=heartbeat_age_seconds)
    Path(svc.lease_path).write_text(
        json.dumps(
            {
                "lease_id": lease_id,
                "pid": os.getppid(),
                "started_at": stamp.isoformat(),
                "heartbeat_at": stamp.isoformat(),
                "ttl_seconds": ttl_seconds,
            }
        )
    )


def _running_job(svc):
    job = svc.manager.create_job("t", "/r", worker_id="w1")
    svc.manager.assign_worker(job.job_id, "w1")
    svc.manager.mark_running(job.job_id)
    return job


# ------------------------------------------------------------ lease payload


async def test_lease_payload_v2(tmp_path):
    svc = _make_service(tmp_path, lease_heartbeat_seconds=0.05,
                        lease_ttl_seconds=42)
    try:
        summary = await svc.startup()
        assert "skipped" not in summary
        lease = _read_lease(svc)
        assert isinstance(lease["lease_id"], str) and lease["lease_id"]
        assert lease["pid"] == os.getpid()
        assert lease["ttl_seconds"] == 42
        datetime.fromisoformat(lease["started_at"])
        datetime.fromisoformat(lease["heartbeat_at"])
    finally:
        await svc.shutdown()
    assert not Path(svc.lease_path).exists()


async def test_heartbeat_refreshes_lease(tmp_path):
    svc = _make_service(tmp_path, lease_heartbeat_seconds=0.05,
                        lease_ttl_seconds=60)
    try:
        await svc.startup()
        first = _read_lease(svc)
        await asyncio.sleep(0.2)
        second = _read_lease(svc)
        assert second["lease_id"] == first["lease_id"]
        assert second["started_at"] == first["started_at"]
        assert second["heartbeat_at"] > first["heartbeat_at"]
    finally:
        await svc.shutdown()


# ------------------------------------------------------------------ takeover


async def test_takeover_on_stale_heartbeat(tmp_path):
    svc = _make_service(tmp_path, lease_ttl_seconds=60)
    try:
        job = _running_job(svc)
        # A live owner whose heartbeat went stale (older than the TTL) is
        # taken over; its RUNNING job is crash-recovered as usual.
        _write_foreign_lease(svc, lease_id="foreign-owner",
                             heartbeat_age_seconds=120)
        summary = await svc.startup()
        assert "skipped" not in summary
        assert summary["recovered"] == 1
        assert svc.manager.get_job(job.job_id).state is JobState.FAILED
        lease = _read_lease(svc)
        assert lease["lease_id"] != "foreign-owner"
        assert lease["pid"] == os.getpid()
    finally:
        await svc.shutdown()


async def test_fresh_foreign_lease_respected(tmp_path):
    svc = _make_service(tmp_path, lease_ttl_seconds=60)
    job = _running_job(svc)
    _write_foreign_lease(svc, lease_id="foreign-owner")
    summary = await svc.startup()
    assert summary["recovered"] == 0
    assert summary["dispatched"] == 0
    assert "skipped" in summary
    # The owner's active job must not be failed or re-dispatched.
    assert svc.manager.get_job(job.job_id).state is JobState.RUNNING
    await svc.shutdown()
    # A non-owner shutdown must not remove the owner's lease.
    assert _read_lease(svc)["lease_id"] == "foreign-owner"


# -------------------------------------------------------- stale-owner fence


async def test_stale_owner_sweep_blocked(tmp_path):
    # The heartbeat interval is long on purpose: only the sweep's own
    # lease re-read can detect the takeover, proving the dispatch-point
    # fence (not the heartbeat) stops the stale owner.
    svc = _make_service(tmp_path, lease_heartbeat_seconds=30,
                        lease_ttl_seconds=60)
    try:
        await svc.startup()
        job = svc.manager.create_job("t", "/r", worker_id="w1")
        _write_foreign_lease(svc, lease_id="new-owner")
        svc._trigger_sweep()
        await asyncio.sleep(0.1)
        assert svc.manager.get_job(job.job_id).state is JobState.QUEUED
        assert svc._check_ownership() is False
        assert svc._ownership_lost is True
    finally:
        await svc.shutdown()


async def test_stale_owner_start_job_raises(tmp_path):
    svc = _make_service(tmp_path, lease_heartbeat_seconds=30,
                        lease_ttl_seconds=60)
    try:
        await svc.startup()
        _write_foreign_lease(svc, lease_id="new-owner")
        with pytest.raises(ValueError, match="ownership lost"):
            await svc.start_job("t", "/r", worker_id="w1")
        # The fenced process must not create jobs it cannot dispatch.
        assert svc.manager.list_jobs() == []
    finally:
        await svc.shutdown()


async def test_owner_sweep_dispatches(tmp_path):
    # Control: the fence must not over-block the healthy owner.
    svc = _make_service(tmp_path)
    try:
        await svc.startup()
        job = svc.manager.create_job("t", "/r", worker_id="w1")
        svc._trigger_sweep()
        await asyncio.sleep(0.1)
        assert svc.manager.get_job(job.job_id).state is JobState.RUNNING
    finally:
        await svc.shutdown()


async def test_fenced_owner_shutdown_keeps_foreign_lease(tmp_path):
    svc = _make_service(tmp_path, lease_heartbeat_seconds=30,
                        lease_ttl_seconds=60)
    await svc.startup()
    _write_foreign_lease(svc, lease_id="new-owner")
    await svc.shutdown()
    # A stale owner's shutdown must not delete the new owner's lease.
    assert _read_lease(svc)["lease_id"] == "new-owner"


async def test_heartbeat_detects_takeover(tmp_path):
    svc = _make_service(tmp_path, lease_heartbeat_seconds=0.05,
                        lease_ttl_seconds=60)
    try:
        await svc.startup()
        _write_foreign_lease(svc, lease_id="new-owner")
        await asyncio.sleep(0.2)
        assert svc._ownership_lost is True
        assert svc._lease_task is not None and svc._lease_task.done()
    finally:
        await svc.shutdown()


# --------------------------------------------------- same-process ownership


async def test_same_process_services_share_lease(tmp_path):
    svc1 = _make_service(tmp_path)
    svc2 = _make_service(tmp_path)
    try:
        await svc1.startup()
        lease_id = _read_lease(svc1)["lease_id"]
        summary = await svc2.startup()
        assert "skipped" not in summary
        # svc2 adopted the shared lease id instead of fencing svc1.
        assert svc2._lease_id == lease_id
        assert _read_lease(svc2)["lease_id"] == lease_id

        await svc1.shutdown()
        assert not Path(svc1.lease_path).exists()

        # svc2 re-claims the removed lease and keeps dispatching.
        job = svc2.manager.create_job("t", "/r", worker_id="w1")
        svc2._trigger_sweep()
        await asyncio.sleep(0.1)
        assert svc2.manager.get_job(job.job_id).state is JobState.RUNNING
        assert svc2._ownership_lost is False
    finally:
        await svc2.shutdown()


# ------------------------------------------------- atomic single dispatch


class YieldingStubAdapter(WorkerAdapter):
    """Records submits; yields inside submit to force interleaving."""

    def __init__(self, worker_id):
        self.worker_id = worker_id
        self.submitted = []

    def is_available(self):
        return True

    async def submit(self, job):
        await asyncio.sleep(0)
        self.submitted.append(job.job_id)

    async def status(self, job_id):
        return {}

    async def get_result(self, job_id):
        return None

    async def cancel(self, job_id):
        return True

    async def shutdown(self):
        pass


async def test_concurrent_dispatch_single_winner(manager):
    # Two schedulers (simulating two bridges sharing one database) race on
    # the same QUEUED job; the validated QUEUED -> ASSIGNED transition under
    # the store lock lets exactly one of them run it (decision D3: atomic
    # state transitions prevent double dispatch after a takeover).
    sched_a = Scheduler(manager)
    sched_b = Scheduler(manager)
    stub_a = YieldingStubAdapter("w1")
    stub_b = YieldingStubAdapter("w2")
    sched_a.register(WorkerConfig(worker_id="w1", machine="m"), stub_a)
    sched_b.register(WorkerConfig(worker_id="w2", machine="m"), stub_b)
    job = manager.create_job("t", "/r")

    await asyncio.gather(sched_a.dispatch_job(job), sched_b.dispatch_job(job))

    assert stub_a.submitted + stub_b.submitted == [job.job_id]
    assert manager.get_job(job.job_id).state is JobState.RUNNING


def test_double_assign_raises_invalid_transition(manager):
    job = manager.create_job("t", "/r")
    manager.assign_worker(job.job_id, "w1")
    with pytest.raises(InvalidTransitionError):
        manager.assign_worker(job.job_id, "w2")