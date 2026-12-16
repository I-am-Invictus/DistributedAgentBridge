import json

import pytest

from agent_bridge.runtime.identity import EngineeringPrincipal, authorize, load_principal_tokens


def test_project_role_and_assignment_are_independent():
    worker = EngineeringPrincipal("worker-a", "worker", frozenset({"project-a"}))
    authorize(worker, roles=frozenset({"worker"}), project_id="project-a", assignment_owner="worker-a")
    for args in (
        {"roles": frozenset({"engineering_manager"}), "project_id": "project-a"},
        {"roles": frozenset({"worker"}), "project_id": "project-b"},
        {"roles": frozenset({"worker"}), "project_id": "project-a", "assignment_owner": "worker-b"},
    ):
        with pytest.raises(PermissionError):
            authorize(worker, **args)


def test_credentials_file_requires_private_permissions_and_valid_bindings(tmp_path):
    path = tmp_path / "principals.json"
    entry = {"token": "secret", "principal_id": "chief", "role": "chief_engineer", "projects": ["p"]}
    path.write_text(json.dumps([entry]))
    path.chmod(0o600)
    assert load_principal_tokens(str(path))["secret"].principal_id == "chief"
    path.chmod(0o644)
    with pytest.raises(ValueError, match="owner-only"):
        load_principal_tokens(str(path))
    path.chmod(0o600)
    path.write_text(json.dumps([entry, {**entry, "token": "other", "role": "worker"}]))
    with pytest.raises(ValueError, match="unique"):
        load_principal_tokens(str(path))
    path.write_text(json.dumps([{**entry, "projects": [[]]}]))
    with pytest.raises(ValueError):
        load_principal_tokens(str(path))


def test_credential_file_rejects_symlinks(tmp_path):
    path = tmp_path / "real"
    path.write_text("[]")
    path.chmod(0o600)
    link = tmp_path / "link"
    link.symlink_to(path)
    with pytest.raises(OSError):
        load_principal_tokens(str(link))
