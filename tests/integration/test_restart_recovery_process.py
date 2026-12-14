"""Process-level integration test: daemon crash + restart with a real
( fake) OpenCode worker server — non-destructive recovery at process level.

Scenario (Phase 4C §9 + Phase 4B recovery contract):

1. A fake OpenCode server runs in-process; the daemon subprocess is
   configured with an opencode worker pointing at it.
2. A job is dispatched through the daemon's RPC; the adapter creates a real
   session on the fake server and prompts it (slow completion).
3. The daemon is SIGKILLed mid-job (crash: no graceful shutdown).
4. A second daemon subprocess starts on the same database. Its startup
   recovery must locate the surviving session (title convention
   ``agent-bridge <job_id>``), reattach to it, and collect the result when
   the fake server finishes — the job reaches COMPLETED without ever being
   aborted or failed merely because the bridge restarted.
"""

import time
from pathlib import Path

import pytest

from conftest import DaemonProcess
from fake_opencode import FakeOpenCode

OPENCODE_CONFIG_TEMPLATE = """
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


@pytest.fixture()
def fake(monkeypatch):
    monkeypatch.delenv("OPENCODE_SERVER_USERNAME", raising=False)
    monkeypatch.delenv("OPENCODE_SERVER_PASSWORD", raising=False)
    f = FakeOpenCode()
    f.complete_after = 4.0  # slow enough to still be running at the crash
    f.start()
    yield f
    f.stop()


def test_crash_and_restart_reattaches_without_abandoning_work(
    fake, tmp_path, monkeypatch
):
    repo = tmp_path / "repo"
    repo.mkdir()
    config = tmp_path / "workers.yaml"
    config.write_text(OPENCODE_CONFIG_TEMPLATE.format(url=fake.url))

    daemon = DaemonProcess(tmp_path)
    daemon.config_path = str(config)
    daemon.start()
    daemon.wait_ready()
    restarted = None

    try:
        # 1. Dispatch a job through the daemon's RPC.
        status, started = daemon.rpc(
            "worker_start", {"task": "survive-restart", "repo_path": str(repo), "worker_id": "oc1"}
        )
        assert status == 200, started
        job_id = started["result"]["job_id"]

        # 2. Wait until the job is running and a real session exists on the
        #    fake OpenCode server.
        deadline = time.monotonic() + 15.0
        session_id = None
        while time.monotonic() < deadline:
            _, payload = daemon.rpc("worker_status", {"job_id": job_id})
            state = payload["result"]["state"]
            with fake.lock:
                sessions = list(fake.sessions.values())
            if state == "RUNNING" and sessions:
                session_id = sessions[0]["id"]
                break
            time.sleep(0.1)
        assert session_id is not None, "no OpenCode session was created"
        title = f"agent-bridge {job_id}"
        assert fake.sessions[session_id]["title"] == title

        # 3. Crash the daemon mid-job (SIGKILL: lease stays behind).
        daemon.kill()
        assert session_id in fake.sessions  # the session survives the crash

        # 4. Restart the daemon on the same database and port.
        restarted = DaemonProcess(tmp_path)
        restarted.port = daemon.port
        restarted.config_path = str(config)
        restarted.start()
        restarted.wait_ready(timeout=20.0)

        # 5. The job must reach COMPLETED via reattach + collect — never
        #    aborted, never failed merely because the bridge restarted.
        deadline = time.monotonic() + 40.0
        final = None
        while time.monotonic() < deadline:
            _, payload = restarted.rpc("worker_status", {"job_id": job_id})
            final = payload["result"]
            if final["is_terminal"]:
                break
            time.sleep(0.2)
        assert final is not None and final["is_terminal"], final
        assert final["state"] == "COMPLETED", final
        assert session_id not in fake.aborted_sessions

        # 6. The collected result carries the worker's summary and the
        #    session's diff.
        _, result_payload = restarted.rpc("worker_result", {"job_id": job_id})
        result = result_payload["result"]
        assert result["state"] == "COMPLETED"
        assert "survive-restart" in result["result"]["summary"]
    finally:
        for d in (daemon, restarted):
            if d is not None and d.running:
                d.terminate()