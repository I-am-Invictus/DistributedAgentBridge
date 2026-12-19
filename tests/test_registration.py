import pytest

from agent_bridge_dashboard.app import DashboardState, RuntimeRejection


class FakeRuntime:
    def mutate(self, operation, params=None):
        pytest.fail(f"Unexpected runtime mutation: {operation}")


@pytest.fixture()
def state(tmp_path):
    return DashboardState("live", FakeRuntime(), session_config={"_registration_roots": [str(tmp_path)], "_operator_db": ":memory:"})


def test_registration_browse_rejects_escape(state, tmp_path):
    with pytest.raises(RuntimeRejection):
        state.browse_registration(str(tmp_path.parent))


def test_existing_registration_rejects_unapproved_symlink(state, tmp_path):
    alias = tmp_path / "outside"
    alias.symlink_to(tmp_path.parent, target_is_directory=True)
    with pytest.raises(RuntimeRejection, match="outside the operator-approved directories"):
        state.register_project("Existing", str(alias), "direct", "request-2", "now", delivery_branch="delivery")
