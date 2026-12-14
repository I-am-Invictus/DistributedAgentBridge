"""Hermetic tests for the Phase 4C persistent runtime daemon.

Covers the eight-step startup sequence end-to-end (in-process), exclusive
ownership (lease role, conflict on a second daemon, fencing on takeover),
the full job lifecycle over the HTTP transport, and graceful shutdown that
releases the lease without touching remote work.
"""

import asyncio
import json
import os

import httpx2
import pytest

from agent_bridge.runtime.daemon import (
    OwnershipConflictError,
    RuntimeDaemon,
)
from agent_bridge.runtime.protocol import PROTOCOL_VERSION

CONFIG = """
mock:
  delay_seconds: 0.05
workers:
  - worker_id: w1
    machine: local
    adapter: mock
    available: true
"""

TOKEN = "daemon-test-token"


def make_config(tmp_path):
    path = tmp_path / "workers.yaml"
    path.write_text(CONFIG)
    return str(path)


def make_daemon(tmp_path, *, port=0, **kwargs):
    return RuntimeDaemon(
        db_path=str(tmp_path / "jobs.db"),
        config_path=make_config(tmp_path),
        port=port,
        token=TOKEN,
        **kwargs,
    )


async def http_get(port, path, token=TOKEN):
    async with httpx2.AsyncClient(
        base_url=f"http://127.0.0.1:{port}",
        headers={"Authorization": f"Bearer {token}"} if token else {},
    ) as client:
        return await client.get(path)


async def test_daemon_lifecycle_and_job_over_transport(tmp_path):
    daemon = make_daemon(tmp_path)
    await daemon.start()
    try:
        assert daemon.ready
        health = (await http_get(daemon.bound_port, "/health")).json()
        assert health["ready"] is True
        assert health["protocol_version"] == PROTOCOL_VERSION

        async with httpx2.AsyncClient(
            base_url=f"http://127.0.0.1:{daemon.bound_port}",
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as client:
            response = await client.post(
                "/v1/rpc",
                json={
                    "protocol_version": PROTOCOL_VERSION,
                    "op": "worker_start",
                    "params": {"task": "t", "repo_path": "/r", "worker_id": "w1"},
                },
            )
            job_id = response.json()["result"]["job_id"]
            for _ in range(100):
                status = await client.post(
                    "/v1/rpc",
                    json={
                        "protocol_version": PROTOCOL_VERSION,
                        "op": "worker_status",
                        "params": {"job_id": job_id},
                    },
                )
                if status.json()["result"]["is_terminal"]:
                    break
                await asyncio.sleep(0.05)
            else:
                raise AssertionError("job did not reach a terminal state")
            assert status.json()["result"]["state"] == "COMPLETED"
    finally:
        await daemon.stop()
    # Graceful shutdown releases the lease.
    assert not os.path.exists(daemon.service.lease_path)


async def test_lease_records_daemon_role(tmp_path):
    daemon = make_daemon(tmp_path)
    await daemon.start()
    try:
        lease = json.loads(
            open(daemon.service.lease_path).read()
        )
        assert lease["role"] == "daemon"
        assert lease["pid"] == os.getpid()
    finally:
        await daemon.stop()


async def test_second_daemon_fails_closed_on_live_owner(tmp_path):
    first = make_daemon(tmp_path)
    await first.start()
    second = make_daemon(tmp_path)
    try:
        with pytest.raises(OwnershipConflictError):
            await second.start()
        # The first daemon is untouched and still serving.
        assert first.ready
        health = await http_get(first.bound_port, "/health")
        assert health.status_code == 200
    finally:
        await first.stop()


async def test_ownership_lost_fences_and_stops_daemon(tmp_path):
    exit_requested = asyncio.Event()
    daemon = make_daemon(tmp_path, lease_heartbeat_seconds=0.1, exit_requested=exit_requested)
    await daemon.start()
    try:
        # Simulate a takeover: another live process wrote its own lease.
        takeover = {
            "lease_id": "takeover-lease-id",
            "pid": os.getpid(),
            "role": "daemon",
            "started_at": "2026-01-01T00:00:00+00:00",
            "heartbeat_at": "2099-01-01T00:00:00+00:00",
            "ttl_seconds": 60.0,
        }
        with open(daemon.service.lease_path, "w") as fh:
            json.dump(takeover, fh)
        # The heartbeat loop must notice and fence this daemon.
        for _ in range(100):
            if daemon.ownership_lost:
                break
            await asyncio.sleep(0.05)
        assert daemon.ownership_lost
        assert exit_requested.is_set()
        # The fenced daemon stops serving.
        for _ in range(100):
            try:
                await http_get(daemon.bound_port, "/health")
                await asyncio.sleep(0.05)
            except (httpx2.ConnectError, OSError):
                break
        else:
            raise AssertionError("fenced daemon kept serving")
    finally:
        await daemon.stop()


async def test_stop_is_idempotent(tmp_path):
    daemon = make_daemon(tmp_path)
    await daemon.start()
    await daemon.stop()
    await daemon.stop()  # must not raise
    assert not daemon.ready


async def test_daemon_refuses_unauthenticated_requests(tmp_path):
    daemon = make_daemon(tmp_path)
    await daemon.start()
    try:
        response = await http_get(daemon.bound_port, "/health", token=None)
        assert response.status_code == 401
        response = await http_get(daemon.bound_port, "/health", token="wrong")
        assert response.status_code == 401
    finally:
        await daemon.stop()