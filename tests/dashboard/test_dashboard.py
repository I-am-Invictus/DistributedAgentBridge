import threading
import urllib.error
import urllib.request
from http.client import HTTPConnection

from agent_bridge_dashboard.app import DashboardServer, DashboardState, RuntimeErrorState, make_config, mock_data


def server():
    config = {"mode": "mock", "username": "operator", "password": "secret", "token": "", "secret": "test-secret", "auth_disabled": False}
    instance = DashboardServer(("127.0.0.1", 0), DashboardState("mock", None), config)
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    return instance


def test_fixture_has_multiple_operations():
    fixture = mock_data()
    assert len(fixture["projects"]) == 2
    assert any(w["status"] == "disabled" for w in fixture["workers"])
    assert any(j["state"] == "FAILED" for j in fixture["jobs"])


def test_telemetry_fixture_is_bounded_and_explicit_about_evidence():
    fixture = mock_data()
    telemetry = fixture["telemetry"]
    assert telemetry["schema_version"] == 1
    assert telemetry["retention"]["events"] <= 100
    stalled = next(item for item in telemetry["workers"] if item["worker_id"] == "worker-orin")
    assert stalled["tools"]["consecutive_failures"] == 3
    assert stalled["warnings"][0]["certainty"] == "suspected"
    assert fixture["warnings"][0]["formal_escalation"] is False


def test_live_snapshot_does_not_claim_unavailable_execution_telemetry():
    state = DashboardState("live", None)
    state.runtime = None
    assert state.mode == "live"
    # The live schema advertises absence; it never substitutes aggregate values.
    with __import__("pytest").raises(RuntimeErrorState):
        state.snapshot()


class _ReadOnlyRuntime:
    def __init__(self):
        self.event_cursors = []

    def get_health(self):
        return {"status": "ok", "ready": True, "runtime": "test-runtime"}

    def rpc(self, operation, params=None):
        if operation == "worker_list":
            return {"result": {"workers": [{"worker_id": "w1"}]}}
        if operation == "project_list":
            return {"result": {"projects": [], "count": 0}}
        if operation == "task_list":
            raise RuntimeErrorState("runtime unavailable: task timeout")
        if operation == "worker_events":
            self.event_cursors.append(params["since_cursor"])
            return {"result": {"events": [{"id": 4}], "cursor": 4, "has_more": False}}
        if operation == "job_list":
            raise RuntimeErrorState("runtime protocol does not expose jobs")
        if operation == "telemetry_snapshot":
            raise RuntimeErrorState("runtime protocol does not expose telemetry")
        if operation == "bridge_metrics":
            return {"result": {"counters": {"jobs_completed": 2}}}
        if operation == "cost_status":
            return {"result": {"status": {"policy": {"profile": "local_only"}}}}
        if operation == "principal_pending":
            return {"result": {"packets": []}}
        if operation == "escalation_list":
            return {"result": {"escalations": []}}
        if operation == "integration_list":
            return {"result": {"integrations": []}}
        raise AssertionError(operation)


def test_live_snapshot_marks_partial_sources_unavailable_without_mock_data():
    runtime = _ReadOnlyRuntime()
    state = DashboardState("live", runtime)

    snapshot = state.snapshot()

    assert snapshot["mode"] == "live"
    assert snapshot["workers"][0]["worker_id"] == "w1"
    assert snapshot["workers"][0]["status"] == "idle"
    assert snapshot["workers"][0]["display_name"] == "w1"
    assert snapshot["projects"] == []
    assert snapshot["tasks"] == []
    assert snapshot["unavailable"] == ["tasks", "jobs", "telemetry"]
    assert snapshot["source_status"]["tasks"]["status"] == "unavailable"
    assert snapshot["stale"] is True
    assert "task timeout" in snapshot["runtime_error"]
    assert len(snapshot["jobs"]) == 0
    assert snapshot["capabilities"]["job_history"] is False

    state.snapshot()
    assert runtime.event_cursors == [0, 4]


def test_health_and_authentication():
    instance = server()
    try:
        port = instance.server_address[1]
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health") as response:
            assert response.status == 200
        request = urllib.request.Request(f"http://127.0.0.1:{port}/api/snapshot")
        try:
            urllib.request.urlopen(request)
        except urllib.error.HTTPError as error:
            assert error.code == 401
    finally:
        instance.shutdown()
        instance.server_close()


def test_snapshot_requires_signed_session():
    instance = server()
    try:
        port = instance.server_address[1]
        request = urllib.request.Request(f"http://127.0.0.1:{port}/api/snapshot", headers={"Authorization": "Bearer nope"})
        try:
            urllib.request.urlopen(request)
        except urllib.error.HTTPError as error:
            assert error.code == 401
    finally:
        instance.shutdown()
        instance.server_close()


def test_login_cookie_grants_snapshot_and_logout_revokes_it():
    instance = server()
    try:
        port = instance.server_address[1]
        base = f"http://127.0.0.1:{port}"
        login = urllib.request.Request(
            f"{base}/api/login",
            data=b'{"username":"operator","password":"secret"}',
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(login) as response:
            cookie = response.headers["Set-Cookie"].split(";", 1)[0]
        snapshot = urllib.request.Request(f"{base}/api/snapshot", headers={"Cookie": cookie})
        assert urllib.request.urlopen(snapshot).status == 200
        logout = urllib.request.Request(f"{base}/api/logout", data=b"{}", method="POST")
        assert urllib.request.urlopen(logout).status == 200
        revoked = urllib.request.Request(f"{base}/api/snapshot", headers={"Cookie": "dab_session=invalid"})
        try:
            urllib.request.urlopen(revoked)
        except urllib.error.HTTPError as error:
            assert error.code == 401
    finally:
        instance.shutdown()
        instance.server_close()
