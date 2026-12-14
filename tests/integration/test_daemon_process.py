"""Process-level integration tests: the runtime daemon as a real subprocess.

Covers the deployment contract: the daemon starts as an independent process,
publishes health/readiness, serves RPC, exits 0 on SIGTERM (releasing the
lease), and refuses to start when a live owner already exists.
"""

import json
import os
import time

import pytest

from conftest import DaemonProcess

MOCK_CONFIG = """
mock:
  delay_seconds: 0.05
workers:
  - worker_id: w1
    machine: local
    adapter: mock
    available: true
"""


@pytest.fixture()
def daemon(tmp_path):
    d = DaemonProcess(tmp_path)
    d.write_config(MOCK_CONFIG)
    d.start()
    yield d
    if d.running:
        d.terminate()


def test_daemon_starts_ready_and_serves_rpc(daemon):
    health = daemon.wait_ready()
    assert health["ready"] is True
    assert health["protocol_version"] == 1

    status, payload = daemon.rpc("worker_list")
    assert status == 200
    assert payload["ok"] is True
    assert any(w["worker_id"] == "w1" for w in payload["result"]["workers"])


def test_daemon_runs_full_job_over_rpc(daemon):
    daemon.wait_ready()
    status, started = daemon.rpc(
        "worker_start", {"task": "t", "repo_path": "/r", "worker_id": "w1"}
    )
    assert status == 200
    job_id = started["result"]["job_id"]

    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        _, status_payload = daemon.rpc("worker_status", {"job_id": job_id})
        if status_payload["result"]["is_terminal"]:
            break
        time.sleep(0.1)
    else:
        pytest.fail("job did not reach a terminal state")
    assert status_payload["result"]["state"] == "COMPLETED"

    _, result = daemon.rpc("worker_result", {"job_id": job_id})
    assert result["result"]["state"] == "COMPLETED"


def test_sigterm_exits_zero_and_releases_lease(daemon):
    daemon.wait_ready()
    assert os.path.exists(daemon.lease_path)
    exit_code = daemon.terminate()
    assert exit_code == 0
    assert not os.path.exists(daemon.lease_path)


def test_second_daemon_refuses_to_start(tmp_path):
    first = DaemonProcess(tmp_path)
    first.write_config(MOCK_CONFIG)
    first.start()
    first.wait_ready()
    try:
        # Same database (the lease is per-database), different port.
        second = DaemonProcess(tmp_path)
        second.db_path = first.db_path
        second.lease_path = first.lease_path
        second.config_path = first.config_path
        second.start()
        # The second daemon must exit non-zero with an ownership conflict.
        exit_code = second.proc.wait(timeout=15)
        assert exit_code != 0
        # The conflict is recorded in the (shared) daemon log.
        log = open(first.db_path + ".daemon.log", "rb").read().decode(errors="replace")
        assert "ownership conflict" in log
        # The first daemon is unaffected and still serving.
        status, payload = first.rpc("worker_list")
        assert status == 200
        assert payload["ok"] is True
    finally:
        if first.running:
            first.terminate()


def test_daemon_without_token_fails_closed(tmp_path):
    d = DaemonProcess(tmp_path, token="")
    d.write_config(MOCK_CONFIG)
    # clean_env always sets a token key; override with empty to test refusal.
    d.start()
    exit_code = d.proc.wait(timeout=15)
    assert exit_code != 0


def test_lease_records_daemon_role(daemon):
    daemon.wait_ready()
    lease = json.loads(open(daemon.lease_path).read())
    assert lease["role"] == "daemon"
    assert lease["pid"] == daemon.proc.pid