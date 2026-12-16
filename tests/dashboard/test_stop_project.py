from agent_bridge_dashboard.app import DashboardState, RuntimeErrorState


def test_stop_project_reports_partial_failures_and_continues(tmp_path):
    class Runtime:
        def __init__(self):
            self.calls = []

        def mutate(self, operation, params):
            self.calls.append((operation, params))
            if operation == "task_cancel":
                if params["task_id"] == "bad":
                    raise RuntimeErrorState("cancel failed")
                return {"result": {"state": "CANCEL_REQUESTED"}}
            return {"result": {"suspended": True}}

        def rpc(self, operation, params):
            return {"result": {"tasks": [
                {"task_id": "bad", "state": "RUNNING"},
                {"task_id": "pending", "state": "RUNNING"},
            ]}}

    class Client:
        def list_sessions(self):
            return [{"id": item, "project_id": "p"} for item in ("bad", "rejected", "pending")]

        def abort(self, session_id):
            if session_id == "bad":
                raise RuntimeErrorState("abort failed")
            return session_id != "rejected"

    class BrokenClient:
        def list_sessions(self):
            raise RuntimeErrorState("listing failed")

    runtime = Runtime()
    state = DashboardState("live", runtime, session_config={"_chief_projects": [{"project_id": "p", "directory": str(tmp_path)}]})
    state.session_clients = {"broken": BrokenClient(), "worker": Client()}
    result = state.stop_project("p", "request", "now")

    assert runtime.calls[0][0] == "project_set_execution"
    assert runtime.calls[0][1]["suspended"] is True
    assert result["outcome"] == "partial_failure"
    assert result["sessions"] == [
        {"role": "worker", "session_id": "bad", "outcome": "stop_failed", "error": "abort failed"},
        {"role": "worker", "session_id": "rejected", "outcome": "stop_unconfirmed"},
        {"role": "worker", "session_id": "pending", "outcome": "stop_requested"},
    ]
    assert result["tasks_cancelled"] == []
    assert result["tasks"] == [
        {"task_id": "bad", "outcome": "cancel_failed", "error": "cancel failed"},
        {"task_id": "pending", "outcome": "cancel_requested"},
    ]
    assert result["errors"] == [{"operation": "list_sessions", "role": "broken", "error": "listing failed"}]
    assert state.stop_project("p", "request", "later") == result
    assert len(runtime.calls) == 3


def test_stop_project_reports_task_listing_failure_after_suspension(tmp_path):
    class Runtime:
        def mutate(self, operation, params):
            assert operation == "project_set_execution"
            assert params["suspended"] is True
            return {}

        def rpc(self, operation, params):
            raise RuntimeErrorState("task list failed")

    state = DashboardState("live", Runtime(), session_config={"_chief_projects": [{"project_id": "p", "directory": str(tmp_path)}]})
    result = state.stop_project("p", "request", "now")
    assert result["outcome"] == "partial_failure"
    assert result["errors"] == [{"operation": "task_list", "error": "task list failed"}]


def test_stop_project_distinguishes_cancelled_and_unconfirmed_tasks(tmp_path):
    class Runtime:
        def mutate(self, operation, params):
            if operation == "task_cancel":
                return {"result": {"state": "CANCELLED" if params["task_id"] == "done" else "COMPLETED"}}
            return {}

        def rpc(self, operation, params):
            return {"result": {"tasks": [
                {"task_id": "done", "state": "QUEUED"},
                {"task_id": "raced", "state": "RUNNING"},
            ]}}

    state = DashboardState("live", Runtime(), session_config={"_chief_projects": [{"project_id": "p", "directory": str(tmp_path)}]})
    result = state.stop_project("p", "request", "now")
    assert result["outcome"] == "partial_failure"
    assert result["tasks_cancelled"] == ["done"]
    assert result["tasks"] == [
        {"task_id": "done", "outcome": "cancelled"},
        {"task_id": "raced", "outcome": "cancel_unconfirmed"},
    ]


def test_stop_project_reports_possibly_truncated_task_list(tmp_path):
    class Runtime:
        def mutate(self, operation, params):
            return {}

        def rpc(self, operation, params):
            return {"result": {"tasks": [{"task_id": str(i), "state": "COMPLETED"} for i in range(200)]}}

    state = DashboardState("live", Runtime(), session_config={"_chief_projects": [{"project_id": "p", "directory": str(tmp_path)}]})
    result = state.stop_project("p", "request", "now")
    assert result["outcome"] == "partial_failure"
    assert result["errors"] == [{"operation": "task_list", "error": "task list may be truncated at 200 entries"}]
