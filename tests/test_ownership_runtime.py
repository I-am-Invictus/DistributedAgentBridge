"""Hermetic tests for Phase 4C runtime ownership protections (§5).

When the persistent daemon owns a database, every other runtime facing the
same database must fail closed:

* a second daemon refuses to start (covered in test_runtime_daemon.py);
* a legacy in-process ``BridgeService`` becomes a read-only peer: it keeps
  serving reads but refuses every dispatching operation and never sweeps;
* an in-process service fenced by a live takeover stops dispatching
  immediately (decision D3, covered in test_lease.py).
"""

import json
import os

import pytest

from agent_bridge.models import JobState, TaskState
from agent_bridge.runtime.daemon import RuntimeDaemon
from agent_bridge.service import BridgeService, OwnershipLostError

CONFIG = """
mock:
  delay_seconds: 0.05
workers:
  - worker_id: w1
    machine: local
    adapter: mock
    available: true
"""

TOKEN = "ownership-test-token"


@pytest.fixture()
def config_path(tmp_path):
    path = tmp_path / "workers.yaml"
    path.write_text(CONFIG)
    return str(path)


@pytest.fixture()
async def daemon(tmp_path, config_path):
    d = RuntimeDaemon(
        db_path=str(tmp_path / "jobs.db"),
        config_path=config_path,
        port=0,
        token=TOKEN,
    )
    await d.start()
    yield d
    await d.stop()


async def test_legacy_service_becomes_read_only_peer(daemon, config_path, tmp_path):
    legacy = BridgeService(str(tmp_path / "jobs.db"), config_path)
    try:
        skip_reason = legacy.claim_ownership()
        assert skip_reason is not None
        assert "daemon" in skip_reason
        assert legacy.daemon_owned
        assert legacy.lease_role == "bridge"

        # Reads still work.
        workers = legacy.list_workers()
        assert any(w.worker_id == "w1" for w in workers.workers)

        # Dispatching operations are refused outright.
        with pytest.raises(OwnershipLostError) as exc_info:
            await legacy.start_job(task="t", repo_path="/r", worker_id="w1")
        assert "persistent daemon" in str(exc_info.value)

        task = daemon.service.create_task(
            title="t", spec="s", repo_path="/r"
        )
        assert task.state == TaskState.READY
        with pytest.raises(OwnershipLostError):
            await legacy.submit_task(task.task_id, worker_id="w1")
        # The refused submit never claimed the task.
        assert daemon.service.get_task(task.task_id).state == TaskState.READY

        # A QUEUED job in the store is never dispatched by the peer.
        job = daemon.service.manager.create_job("queued", "/r", worker_id="w1")
        await legacy._sweep()
        assert (
            daemon.service.manager.get_job(job.job_id).state is JobState.QUEUED
        )
    finally:
        await legacy.shutdown()


async def test_read_only_peer_shutdown_preserves_daemon_lease(
    daemon, config_path, tmp_path
):
    legacy = BridgeService(str(tmp_path / "jobs.db"), config_path)
    legacy.claim_ownership()
    await legacy.shutdown()
    # The peer never owned the lease, so shutting it down must not remove
    # the daemon's lease file.
    assert os.path.exists(daemon.service.lease_path)


async def test_fenced_owner_stops_dispatching(config_path, tmp_path):
    """A legacy service that owned the lease is fenced when a live peer
    takes over (decision D3): its next dispatch check fails."""
    other_db = str(tmp_path / "other.db")
    svc = BridgeService(other_db, config_path)
    assert svc.claim_ownership() is None
    assert svc._is_owner

    # A live foreign process takes over the lease.
    takeover = {
        "lease_id": "foreign-takeover",
        "pid": os.getpid(),
        "role": "bridge",
        "started_at": "2026-01-01T00:00:00+00:00",
        "heartbeat_at": "2099-01-01T00:00:00+00:00",
        "ttl_seconds": 60.0,
    }
    with open(svc.lease_path, "w") as fh:
        json.dump(takeover, fh)

    # The fenced service refuses dispatch even though it is still alive.
    with pytest.raises(OwnershipLostError):
        await svc.start_job(task="t", repo_path="/r", worker_id="w1")
    await svc.shutdown()