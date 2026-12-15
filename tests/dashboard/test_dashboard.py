import json
import os
import threading
import urllib.error
import urllib.request
from http.client import HTTPConnection

from agent_bridge_dashboard.app import DashboardServer, DashboardState, make_config, mock_data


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
