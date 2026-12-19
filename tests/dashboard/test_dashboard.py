import io
import json
import threading
import tempfile
import urllib.error
import urllib.request
from http.client import HTTPConnection

import pytest

from agent_bridge_dashboard.app import DashboardServer, DashboardState, OpenCodeSessionClient, RuntimeClient, RuntimeErrorState, RuntimeRejection, make_config, mock_data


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


def test_scoped_snapshot_restores_runtime_authorized_workspace_after_restart():
    class Owner:
        def get_health(self):
            return {"status": "ready"}

        def rpc(self, operation, params=None):
            if operation == "v2_visible_projects":
                return {"result": {"projects": [{"project_id": "registered"}]}}
            assert operation == "v2_project_projection" and params["project_id"] == "registered"
            return {"result": {"items": []}}

    state = DashboardState("live", Owner(), session_config={"_v2_scoped": True, "_v2_projects": ["stale"]})
    state.v2_owner = Owner()
    assert state.snapshot()["v2_projects"] == ["registered"]
    assert state.organization_projection("registered", "tasks", "", "") == {"items": []}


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


def test_production_configuration_rejects_mock_mode(monkeypatch):
    monkeypatch.setenv("DASHBOARD_MODE", "mock")
    monkeypatch.setenv("DASHBOARD_PRODUCTION", "1")
    with __import__("pytest").raises(ValueError, match="production dashboard must run in live mode"):
        make_config()


def test_v2_chief_configuration_accepts_only_a_private_distinct_credential(monkeypatch, tmp_path):
    monkeypatch.setenv("DASHBOARD_PRODUCTION", "1")
    monkeypatch.setenv("DASHBOARD_MODE", "live")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "dashboard-password")
    monkeypatch.setenv("DASHBOARD_V2_PROJECTS", "project")
    monkeypatch.setenv("DASHBOARD_V2_OWNER_TOKEN", "owner-canary")
    monkeypatch.delenv("DASHBOARD_V2_OWNER_TOKEN_FILE", raising=False)
    monkeypatch.delenv("DASHBOARD_V2_CHIEF_TOKEN", raising=False)
    path = tmp_path / "chief.token"
    path.write_text("chief-canary\n")
    monkeypatch.setenv("DASHBOARD_V2_CHIEF_TOKEN_FILE", str(path))
    path.chmod(0o644)
    with pytest.raises(ValueError, match="owner-only regular file"):
        make_config()
    path.chmod(0o600)
    config = make_config()["session_config"]
    assert config["_v2_owner_token"] == "owner-canary"
    assert config["_v2_chief_token"] == "chief-canary"
    monkeypatch.setenv("DASHBOARD_V2_PROJECTS", "")
    with pytest.raises(ValueError, match="requires explicit projects"):
        make_config()
    monkeypatch.setenv("DASHBOARD_V2_PROJECTS", "project")
    path.write_text("owner-canary\n")
    with pytest.raises(ValueError, match="must be distinct"):
        make_config()


def test_live_snapshot_has_deployment_identity_and_no_fixture_records():
    runtime = _ReadOnlyRuntime()
    state = DashboardState("live", runtime, {"dashboard": {"commit": "release-1"}})
    snapshot = state.snapshot()
    assert snapshot["deployment"]["dashboard"]["commit"] == "release-1"
    assert snapshot["deployment"]["runtime"]["commit"] == "unknown"
    assert snapshot["projects"] == []
    assert snapshot["workers"][0]["worker_id"] == "w1"


def test_opencode_message_filter_excludes_thinking_and_redacts_output():
    message = OpenCodeSessionClient._message({
        "info": {"id": "m1", "role": "assistant", "time": {"created": 1000}},
        "parts": [
            {"type": "reasoning", "text": "private reasoning"},
            {"type": "text", "text": "Visible report"},
            {"type": "tool", "tool": "shell", "state": {"status": "completed", "output": "token=secret"}},
        ],
    })
    assert [part["type"] for part in message["parts"]] == ["text", "tool"]
    assert "private reasoning" not in str(message)
    assert "secret" not in str(message)
    assert "[REDACTED]" in message["parts"][1]["output"]


def test_session_monitor_requires_an_authorized_session():
    class Client:
        def available_models(self):
            return [{"id": "openai/gpt-5.6-luna", "name": "Luna"}]

        def list_sessions(self):
            return [{"id": "authorized", "title": "Engineering", "updated_at": None}]

        def messages(self, session_id, limit=None):
            return [{"id": "m1", "role": "assistant", "parts": [], "created_at": None}]

    state = DashboardState("live", None, session_config={"chief_engineer": {"display_name": "Chief Engineer", "url": "http://session", "credentials_file": "secret"}})
    state.session_clients["chief_engineer"] = Client()
    assert state.session_monitor("chief_engineer", "authorized")["session"]["id"] == "authorized"
    with __import__("pytest").raises(RuntimeErrorState, match="not authorized"):
        state.session_monitor("chief_engineer", "unrelated")


def test_session_history_is_bounded_and_cached_for_pagination():
    class Client:
        calls = 0

        def list_sessions(self):
            return [{"id": "long", "title": "Long", "updated_at": "same"}]

        def messages(self, session_id, limit=None):
            self.calls += 1
            values = [{"id": f"m-{index}", "role": "assistant", "parts": []} for index in range(130)]
            return values[-limit:] if limit else values

    state = DashboardState("live", None, session_config={"chief_engineer": {"display_name": "Chief Engineer", "url": "http://session", "credentials_file": "secret"}})
    client = Client()
    state.session_clients["chief_engineer"] = client
    latest = state.session_monitor("chief_engineer", "long")
    older = state.session_monitor("chief_engineer", "long", before=15)
    refreshed = state.session_monitor("chief_engineer", "long", known=True)
    assert len(latest["messages"]) == 15
    assert latest["history"]["has_older"] is True
    assert older["messages"][0]["id"] == "m-100"
    assert older["history"]["has_older"] is True
    assert refreshed["messages"] == []
    assert refreshed["unchanged"] is True
    assert client.calls == 2


def test_chief_mutations_are_allowlisted_and_idempotent():
    expected_directory = tempfile.mkdtemp()

    class Client:
        def available_models(self):
            return [{"id": "openai/gpt-5.6-luna", "name": "Luna"}]

        def list_sessions(self):
            return [{"id": "ses-chief", "title": "Chief", "updated_at": "same"}]

        def create_session(self, directory, title, model):
            assert directory == expected_directory
            assert model == "openai/gpt-5.6-luna"
            return {"id": "ses-chief", "title": title, "directory": directory}

        def prompt(self, session_id, text, model):
            assert (session_id, text, model) == ("ses-chief", "Inspect solver", "openai/gpt-5.6-luna")

    with tempfile.NamedTemporaryFile() as database:
        config = {"chief_engineer": {"display_name": "Chief Engineer", "url": "http://session", "credentials_file": "secret"},
                  "_chief_projects": [{"project_id": "forgecad", "name": "ForgeCAD", "directory": expected_directory}],
                  "_operator_db": database.name}
        state = DashboardState("live", None, session_config=config)
        state.session_clients["chief_engineer"] = Client()
        created = state.create_chief_session("forgecad", "openai/gpt-5.6-luna", "request-1", "now")
        assert created["session"]["id"] == "ses-chief"
        assert state.create_chief_session("forgecad", "openai/gpt-5.6-luna", "request-1", "later") == created
        sent = state.prompt_chief_session("ses-chief", "forgecad", "openai/gpt-5.6-luna", "Inspect solver", "request-2", "now")
        assert sent["accepted"] is True
        with __import__("pytest").raises(RuntimeErrorState, match="project_not_registered"):
            state.create_chief_session("other", "openai/gpt-5.6-luna", "request-3", "now")


def test_chief_prompt_requires_session_project_association(tmp_path):
    class Client:
        def __init__(self):
            self.prompts = []

        def list_sessions(self):
            return [
                {"id": "stored"},
                {"id": "reported", "project_id": "project-a"},
                {"id": "other", "project_id": "project-b"},
                {"id": "unassociated"},
            ]

        def available_models(self):
            return [{"id": "provider/model"}]

        def prompt(self, session_id, text, model):
            self.prompts.append((session_id, text, model))

    config = {"_chief_projects": [
        {"project_id": "project-a", "directory": str(tmp_path)},
        {"project_id": "project-b", "directory": str(tmp_path)},
    ]}
    state = DashboardState("live", None, session_config=config)
    client = Client()
    state.session_clients["chief_engineer"] = client
    state.operator_store.save_session("chief_engineer", "project-a", str(tmp_path), "provider/model", "stored", "now")

    for session_id in ("other", "unassociated"):
        with __import__("pytest").raises(RuntimeErrorState, match="session_project_mismatch"):
            state.prompt_chief_session(session_id, "project-a", "provider/model", "hello", session_id, "now")
    with __import__("pytest").raises(RuntimeErrorState, match="not authorized"):
        state.prompt_chief_session("missing", "project-a", "provider/model", "hello", "missing", "now")
    assert client.prompts == []

    for session_id in ("stored", "reported"):
        result = state.prompt_chief_session(session_id, "project-a", "provider/model", "hello", session_id, "now")
        assert result["accepted"] is True
    assert client.prompts == [("stored", "hello", "provider/model"), ("reported", "hello", "provider/model")]


def test_prompt_uncertainty_survives_failure_and_restart(tmp_path):
    class Client:
        calls = 0

        def list_sessions(self):
            return [{"id": "session", "project_id": "project"}]

        def available_models(self):
            return [{"id": "provider/model"}]

        def prompt(self, *args):
            self.calls += 1
            raise TimeoutError("response lost after delivery")

    config = {"_chief_projects": [{"project_id": "project", "directory": str(tmp_path)}], "_operator_db": str(tmp_path / "operator.db")}
    client = Client()
    state = DashboardState("live", None, session_config=config)
    state.session_clients["chief_engineer"] = client
    args = ("session", "project", "provider/model", "hello", "key", "now")
    result = state.prompt_chief_session(*args)
    assert result["delivery"] == "unknown"
    restarted = DashboardState("live", None, session_config=config)
    restarted.session_clients["chief_engineer"] = client
    assert restarted.prompt_chief_session(*args) == result
    assert client.calls == 1
    with __import__("pytest").raises(ValueError, match="different request"):
        restarted.prompt_chief_session("session", "project", "provider/model", "changed", "key", "now")


def test_prompt_result_persistence_failure_does_not_resend(tmp_path, monkeypatch):
    class Client:
        calls = 0

        def list_sessions(self):
            return [{"id": "session", "project_id": "project"}]

        def available_models(self):
            return [{"id": "provider/model"}]

        def prompt(self, *args):
            self.calls += 1

    config = {"_chief_projects": [{"project_id": "project", "directory": str(tmp_path)}], "_operator_db": str(tmp_path / "operator.db")}
    state = DashboardState("live", None, session_config=config)
    client = Client()
    state.session_clients["chief_engineer"] = client
    monkeypatch.setattr(state.operator_store, "complete_prompt", lambda *args: (_ for _ in ()).throw(OSError("disk failure")))
    args = ("session", "project", "provider/model", "hello", "key", "now")
    assert state.prompt_chief_session(*args)["delivery"] == "unknown"
    restarted = DashboardState("live", None, session_config=config)
    restarted.session_clients["chief_engineer"] = client
    assert restarted.prompt_chief_session(*args)["delivery"] == "unknown"
    assert client.calls == 1


def test_prompt_claim_failure_prevents_dispatch(tmp_path, monkeypatch):
    state = DashboardState("live", None, session_config={"_chief_projects": [{"project_id": "project", "directory": str(tmp_path)}]})
    class Client:
        def list_sessions(self): return [{"id": "session", "project_id": "project"}]
        def available_models(self): return [{"id": "provider/model"}]
        def prompt(self, *args): __import__("pytest").fail("must not dispatch")
    state.session_clients["chief_engineer"] = Client()
    monkeypatch.setattr(state.operator_store, "claim_prompt", lambda *args: (_ for _ in ()).throw(OSError("disk failure")))
    with __import__("pytest").raises(OSError, match="disk failure"):
        state.prompt_chief_session("session", "project", "provider/model", "hello", "key", "now")


def test_v2_chief_turn_uses_server_bound_runtime_principal(tmp_path, monkeypatch):
    from agent_bridge_dashboard.app import RuntimeClient

    runtime = RuntimeClient("http://runtime", "owner-token")
    config = {
        "_v2_projects": ["project"],
        "_v2_owner_token": "owner-token",
        "_v2_chief_token": "chief-token",
        "_chief_projects": [{"project_id": "project", "directory": str(tmp_path), "name": "Project"}],
        "_operator_db": str(tmp_path / "operator.db"),
    }
    state = DashboardState("live", runtime, session_config=config)
    calls = []
    monkeypatch.setattr(state.v2_owner, "rpc", lambda operation, params: {"result": {"project": {"metadata": {}}}})

    def chief_mutate(operation, params):
        calls.append((state.v2_chief.token, operation, params))
        return {"result": {"activation": {"activation_id": "act-1", "role": "chief_engineer", "status": "claimed", "origin_id": params["request_id"], "session_id": "session-1", "model": "fixture/model"}}}

    monkeypatch.setattr(state.v2_chief, "mutate", chief_mutate)
    result = state.v2_start_chief_turn("project", "define the milestone", "request-1", "now")
    assert result["accepted"] is True
    assert calls == [("chief-token", "v2_start_chief_turn", {"project_id": "project", "request_id": "request-1", "instruction": "define the milestone"})]
    assert state.operator_store.sessions_for_project("project", "chief_engineer") == set()


def test_scoped_chief_turn_http_does_not_stat_runtime_repository(tmp_path, monkeypatch):
    import json
    from pathlib import Path

    from agent_bridge_dashboard.app import RuntimeClient

    repo = tmp_path / "runtime-private" / "repo"
    original_stat = Path.stat

    def confined_stat(path, *args, **kwargs):
        if path == repo:
            raise PermissionError(13, "Permission denied", str(path))
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", confined_stat)
    state = DashboardState("live", RuntimeClient("http://runtime", ""), session_config={
        "_v2_projects": ["project"], "_v2_scoped": True,
        "_v2_owner_token": "owner-token", "_v2_chief_token": "chief-token",
    })
    calls = []

    def owner_rpc(op, params=None):
        if op == "v2_visible_projects":
            return {"result": {"projects": [{"project_id": "project", "repo_path": str(repo)}]}}
        assert (op, params["project_id"]) == ("v2_project_projection", "project")
        return {"result": {"project": {"metadata": {}}}}

    def chief_mutate(op, params):
        calls.append((state.v2_chief.token, op, params))
        return {"result": {"activation": {"activation_id": "act-1"}}}

    monkeypatch.setattr(state.v2_owner, "rpc", owner_rpc)
    monkeypatch.setattr(state.v2_chief, "mutate", chief_mutate)
    config = {"mode": "live", "username": "operator", "password": "secret", "token": "",
              "secret": "test-secret", "auth_disabled": False}
    with DashboardServer(("127.0.0.1", 0), state, config) as instance:
        thread = threading.Thread(target=instance.serve_forever, daemon=True)
        thread.start()
        client = HTTPConnection("127.0.0.1", instance.server_port, timeout=3)
        try:
            client.request("POST", "/api/login", json.dumps({"username": "operator", "password": "secret"}))
            login = client.getresponse()
            assert login.status == 200
            cookie = login.getheader("Set-Cookie").split(";", 1)[0]
            login.read()
            client.request("GET", "/api/session-mutation-token", headers={"Cookie": cookie})
            token = json.loads(client.getresponse().read())["csrf_token"]
            body = {"project_id": "project", "instruction": "Disposable test instruction"}
            client.request("POST", "/api/v2/chief-turn", json.dumps(body), {
                "Cookie": cookie, "X-CSRF-Token": token, "Idempotency-Key": "request-1",
                "Origin": f"http://127.0.0.1:{instance.server_port}", "Content-Type": "application/json",
            })
            response = client.getresponse()
            assert response.status == 200
            payload = json.loads(response.read())
            assert payload["accepted"] is True
            assert payload["activation"]["activation_id"] == "act-1"
            assert calls == [("chief-token", "v2_start_chief_turn", {**body, "request_id": "request-1"})]
        finally:
            client.close()
            instance.shutdown()
            thread.join()


def test_scoped_snapshot_routes_health_and_projects_through_owner_client_only(monkeypatch):
    from agent_bridge_dashboard.app import RuntimeClient

    state = DashboardState("live", RuntimeClient("http://runtime", ""), session_config={
        "_v2_projects": ["confined"], "_v2_owner_token": "owner-token", "_v2_scoped": True,
    })
    owner_paths = []

    def owner_transport(method, path, body=None):
        owner_paths.append(path)
        if path == "/health":
            return {"status": "ok", "ready": True}
        assert path == "/v1/rpc"
        return {"result": {"projects": [{"project_id": "confined"}]}}

    monkeypatch.setattr(state.v2_owner, "_request", owner_transport)
    legacy_paths = []
    monkeypatch.setattr(state.runtime, "_request",
                        lambda method, path, body=None: legacy_paths.append(path) or {"result": {}})

    snapshot = state.snapshot()

    assert snapshot["health"] == {"status": "ok", "ready": True}
    assert snapshot["projects"] == [{"project_id": "confined"}]
    assert owner_paths == ["/health", "/v1/rpc"]
    assert legacy_paths == []


def test_confined_overview_uses_only_project_runtime_roles_and_activations(tmp_path, monkeypatch):
    from agent_bridge_dashboard.app import RuntimeClient, RuntimeRejection

    state = DashboardState("live", RuntimeClient("http://runtime", "read-token"), session_config={
        "_v2_projects": ["confined"], "_v2_owner_token": "owner-token",
        "_chief_projects": [{"project_id": "confined", "directory": str(tmp_path)}],
        "chief_engineer": {"url": "http://shared", "credentials_file": "unused"},
    })
    class ForbiddenSessionClient:
        def __getattr__(self, method):
            __import__("pytest").fail(f"Confined project called legacy OpenCode {method}")

    state.session_clients["chief_engineer"] = ForbiddenSessionClient()
    state.operator_store.save_session("chief_engineer", "confined", str(tmp_path), "legacy/model", "old-id", "now")
    activation = {"activation_id": "turn-1", "project_id": "confined", "principal_id": "chief-1",
                  "role": "chief_engineer", "endpoint_key": "systemd-s1-opencode-a", "status": "completed",
                  "model": "runtime/model", "session_id": "runtime-session", "responsibility_id": "r1",
                  "instruction": "Report progress", "outcome": '{"result":{"reply":"Exact <reply>\\nsecond line"}}'}

    def transport(method, path, body):
        request = __import__("json").loads(body)
        if request["op"] == "v2_execution_roles":
            assert request["params"] == {"project_id": "confined"}
            return {"result": {"roles": [
                {"principal_id": "chief-1", "role": "chief_engineer", "worker_slot": None,
                 "model": "configured/model", "endpoint_key": "systemd-s1-opencode-a", "inference_host": None},
                {"principal_id": "impl-2", "role": "worker", "worker_slot": "b",
                 "model": "worker/model", "endpoint_key": "systemd-s1-opencode-b", "inference_host": "thor-b"},
            ]}}
        assert request["op"] == "v2_activation_list"
        assert request["params"] == {"project_id": "confined", "limit": 100}
        return {"result": {"activations": [activation, {**activation, "project_id": "other"}, {
            **activation, "activation_id": "turn-2", "role": "worker", "principal_id": "impl-2",
            "session_id": None, "status": "sending",
        }]}}

    monkeypatch.setattr(state.v2_owner, "_request", transport)
    overview = state.session_overview("confined")
    agents = {agent["role"]: agent for agent in overview["agents"]}
    assert overview["isolated"] is True
    assert agents["chief_engineer"]["configured_model"] == "configured/model"
    assert agents["chief_engineer"]["activations"] == [activation]
    assert agents["worker_b"]["inference_host"] == "thor-b"
    assert agents["worker_b"]["activations"][0]["activation_id"] == "turn-2"
    assert all(not agent["sessions"] for agent in agents.values())
    for action in (
        lambda: state.session_monitor("chief_engineer", "old-id", project_id="confined"),
        lambda: state.session_monitor("chief_engineer", "old-id"),
        lambda: state.chief_preflight("confined", "legacy/model"),
        lambda: state.stop_agent("chief_engineer", "confined", "old-id", "stop", "now"),
    ):
        with __import__("pytest").raises(RuntimeRejection, match="runtime activation"):
            action()

    def missing_role_rpc(method, path, body):
        if __import__("json").loads(body)["op"] == "v2_execution_roles":
            raise RuntimeRejection(404, "unknown operation")
        return transport(method, path, body)

    monkeypatch.setattr(state.v2_owner, "_request", missing_role_rpc)
    fallback = state.session_overview("confined")
    assert fallback["execution_roles_unavailable"] is True
    assert next(agent for agent in fallback["agents"] if agent["role"] == "chief_engineer")["activations"] == [activation]


def test_v2_unknown_turn_reconciles_without_resubmission(tmp_path, monkeypatch):
    from agent_bridge_dashboard.app import RuntimeClient
    runtime = RuntimeClient("http://runtime", "owner-token")
    config = {
        "_v2_projects": ["project"], "_v2_owner_token": "owner-token", "_v2_chief_token": "chief-token",
        "_chief_projects": [{"project_id": "project", "directory": str(tmp_path)}],
        "_operator_db": str(tmp_path / "operator.db"),
    }
    state = DashboardState("live", runtime, session_config=config)
    calls = []
    monkeypatch.setattr(state.v2_owner, "rpc", lambda operation, params: {"result": {"project": {"metadata": {}}}})
    monkeypatch.setattr(state.v2_chief, "mutate", lambda *args: (_ for _ in ()).throw(RuntimeErrorState("runtime did not confirm")))
    monkeypatch.setattr(state, "v2_activation_list", lambda project: [{"activation_id": "act-2", "origin_id": "request-2", "status": "completed"}])
    first = state.v2_start_chief_turn("project", "start", "request-2", "now")
    assert first["delivery"] == "unknown"
    monkeypatch.setattr(state.v2_chief, "mutate", lambda *args: calls.append(args))
    second = state.v2_start_chief_turn("project", "start", "request-2", "later")
    assert second["activation"]["activation_id"] == "act-2"
    assert calls == []


def test_runtime_project_identity_and_model_preflight_are_canonical(tmp_path):
    class Runtime:
        def rpc(self, operation, params=None):
            assert operation == "project_list"
            return {"result": {"projects": [{"project_id": "proj-forgecad", "name": "ForgeCAD", "repo_path": str(tmp_path)}]}}

    class Client:
        def available_models(self):
            return [{"id": "openai/gpt-5.6-luna", "name": "Luna"}]

    state = DashboardState("live", Runtime(), session_config={"_registration_roots": [str(tmp_path)], "chief_engineer": {"url": "http://session", "credentials_file": "secret"}})
    state.session_clients["chief_engineer"] = Client()
    result = state.chief_preflight("proj-forgecad", "openai/gpt-5.6-luna")
    assert result["authorized"] is True
    with __import__("pytest").raises(RuntimeErrorState, match="project_not_registered"):
        state.chief_preflight("forgecad", "openai/gpt-5.6-luna")
    with pytest.raises(RuntimeErrorState, match="model_not_authorized"):
        state.chief_preflight("proj-forgecad", "openai/not-authorized")


@pytest.mark.parametrize("registration_mode", ["new", "existing"])
def test_project_registration_uses_authenticated_narrow_runtime_mutation(monkeypatch, tmp_path, registration_mode):
    managed = registration_mode == "new"
    directory = tmp_path / "repository"
    directory.mkdir()  # No dashboard-side Git check should run.
    alias = tmp_path / "selected"
    alias.symlink_to(directory, target_is_directory=True)
    selected = "" if managed else str(alias)
    branch = "refs/heads/delivery" if managed else "refs/heads/releases/trial"
    repository = "/server-managed/project" if managed else selected
    readiness = {"ready": True, "repository": repository, "delivery_branch": branch, "revision": "runtime-tip"}
    project = {"project_id": "proj-new", "repo_path": repository, "metadata": {"repository_readiness": readiness}}
    calls = []

    def rpc(request, **kwargs):
        assert request.get_header("Authorization") == "Bearer scoped-owner"
        calls.append(json.loads(request.data))
        return io.BytesIO(json.dumps({"result": project}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", rpc)
    state = DashboardState("live", RuntimeClient("http://runtime", "legacy"), session_config={
        "_v2_owner_token": "scoped-owner", "_registration_roots": [] if managed else [str(tmp_path)],
    })
    args = ("Example", selected, "hierarchical", "req-1")
    kwargs = {"registration_mode": registration_mode, "delivery_branch": "releases/trial"}
    result = state.register_project(*args, "now", **kwargs)
    assert result["project"] == project
    assert state.register_project(*args, "later", **kwargs) == result
    assert calls == [{"protocol_version": 1, "op": "project_register", "params": {
        "name": "Example", "repo_path": selected, "mode": "hierarchical", "delivery_branch": branch,
        "verification_command": "", "registration_mode": registration_mode, "managed_repository": managed,
    }}]
    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["repository", "selected"]


def test_registration_reports_runtime_readiness_rejection(monkeypatch, tmp_path):
    calls = []
    message = "Delivery branch refs/heads/delivery has no committed revision"

    def rpc(request, **kwargs):
        calls.append(json.loads(request.data))
        raise urllib.error.HTTPError(request.full_url, 409, "Conflict", {},
                                     io.BytesIO(json.dumps({"error": {"message": message}}).encode()))

    monkeypatch.setattr(urllib.request, "urlopen", rpc)
    state = DashboardState("live", RuntimeClient("http://runtime", "owner"), session_config={"_registration_roots": [str(tmp_path)]})
    with pytest.raises(RuntimeRejection, match="named delivery branch"):
        state.register_project("Example", str(tmp_path), "hierarchical", "req-1", "now")
    assert not calls
    with pytest.raises(RuntimeRejection, match=message) as error:
        state.register_project("Example", str(tmp_path), "hierarchical", "req-1", "now", delivery_branch="delivery")
    assert error.value.status == 409
    assert [call["op"] for call in calls] == ["project_register"]


def test_readiness_recheck_uses_scoped_runtime_and_only_project_and_request_ids(monkeypatch):
    calls = []
    outcome = {"ready": False, "repository": "/runtime/repo", "delivery_branch": "refs/heads/delivery",
               "revision": None, "prerequisite": "delivery_branch", "reason": "Branch is missing",
               "recommendation": "Create the delivery branch", "dispatch_requested": False}

    def rpc(request, **kwargs):
        assert request.get_header("Authorization") == "Bearer scoped-owner"
        calls.append(json.loads(request.data))
        return io.BytesIO(json.dumps({"result": outcome}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", rpc)
    state = DashboardState("live", RuntimeClient("http://runtime", "legacy"), session_config={
        "_v2_owner_token": "scoped-owner", "_v2_projects": ["allowed"],
    })
    with pytest.raises(RuntimeRejection, match="not configured"):
        state.organization_action("readiness", {"project_id": "other"}, "request")
    with pytest.raises(ValueError, match="Invalid fields"):
        state.organization_action("readiness", {"project_id": "allowed", "repo_path": "/override"}, "request")
    assert not calls
    assert state.organization_action("readiness", {"project_id": "allowed"}, "request") == outcome
    assert calls == [{"protocol_version": 1, "op": "v2_recheck_repository",
                      "params": {"project_id": "allowed", "request_id": "request"}}]


def test_usage_totals_deduplicate_cumulative_session_snapshots():
    class Client:
        calls = 0

        def list_sessions(self):
            self.calls += 1
            total = 100 if self.calls == 1 else 150
            updated = "2026-01-01T00:00:01Z" if self.calls == 1 else "2026-01-01T00:00:02Z"
            return [{"id": "ses-1", "updated_at": updated, "model": "m", "provider": "p", "tokens": {"input": total, "output": 20}}]

    with tempfile.NamedTemporaryFile() as database:
        state = DashboardState("live", None, {"_operator_db": database.name})
        client = Client()
        state.session_clients["chief_engineer"] = client
        first = state.usage()
        second = state.usage()
        assert first["totals"]["input_tokens"] == 100
        assert second["totals"]["input_tokens"] == 150
        assert len(second["samples"]) == 2


def test_jobs_events_uses_independent_authoritative_sources_and_filters_projects():
    class Runtime:
        def rpc(self, operation, params=None):
            if operation == "job_list":
                return {"result": {"jobs": [{"job_id": "j1", "project_id": "p1"}, {"job_id": "j2", "project_id": "p2"}]}}
            if operation == "worker_events":
                return {"result": {"events": [{"id": 1, "project_id": "p1"}, {"id": 2, "project_id": "p2"}]}}
            raise AssertionError(operation)

    result = DashboardState("live", Runtime()).jobs_events("p1")
    assert [item["job_id"] for item in result["jobs"]] == ["j1"]
    assert [item["id"] for item in result["events"]] == [1]
    assert result["unavailable"] == []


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
