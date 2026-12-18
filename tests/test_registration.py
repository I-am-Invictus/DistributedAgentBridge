import subprocess

import pytest

from agent_bridge_dashboard.app import DashboardState, RuntimeRejection


class FakeRuntime:
    url = "http://runtime"

    def __init__(self):
        self.projects = []

    def rpc(self, operation, params=None):
        if operation == "project_list":
            return {"result": {"projects": self.projects}}
        raise AssertionError(operation)

    def mutate(self, operation, params=None):
        params = params or {}
        if operation == "project_create":
            project = {"project_id": "proj-test", "name": params["name"], "repo_path": params["repo_path"], "metadata": {}}
            self.projects.append(project)
            return {"result": project}
        if operation == "project_set_mode":
            return {"result": self.projects[0]}
        if operation == "project_update_metadata":
            self.projects[0]["metadata"].update(params["updates"])
            return {"result": self.projects[0]}
        if operation == "project_provision":
            self.projects[0]["metadata"]["engineering_bindings"] = {
                "chief_engineer": "chief", "engineering_manager": "manager",
                "worker_a": "worker-a", "worker_b": "worker-b",
            }
            return {"result": self.projects[0]}
        raise AssertionError(operation)


@pytest.fixture()
def state(tmp_path):
    return DashboardState("live", FakeRuntime(), session_config={"_registration_roots": [str(tmp_path)], "_operator_db": ":memory:"})


def test_registration_browse_rejects_escape(state, tmp_path):
    with pytest.raises(RuntimeRejection):
        state.browse_registration(str(tmp_path.parent))


def test_new_registration_initializes_and_provisions(state, tmp_path):
    result = state.register_project("SceneForgeGallery", "", "hierarchical", "request-1", "now", "new", str(tmp_path))
    repository = tmp_path / "SceneForgeGallery"
    assert (repository / ".git").is_dir()
    assert result["project"]["metadata"]["integration_target_branch"] == "refs/heads/main"
    assert result["readiness"].startswith("registered")


def test_existing_registration_reports_dirty_state(state, tmp_path):
    repository = tmp_path / "existing"
    repository.mkdir()
    subprocess.run(["git", "init", "--initial-branch=main"], cwd=repository, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=repository, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repository, check=True)
    (repository / "README.md").write_text("committed\n")
    subprocess.run(["git", "add", "README.md"], cwd=repository, check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repository, check=True, capture_output=True)
    (repository / "README.md").write_text("uncommitted\n")
    result = state.register_project("Existing", str(repository), "direct", "request-2", "now", "existing", "")
    assert result["repository"]["dirty"] is True
    assert result["project"]["repo_path"] == str(repository.resolve())
