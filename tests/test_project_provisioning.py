from agent_bridge.runtime.identity import EngineeringPrincipal
from agent_bridge.service import BridgeService


CONFIG = """
workers: []
secure_execution:
  backend: systemd-s1
  quarantine_root: {root}
  worker_command: [/usr/bin/false]
  worker_principals: [worker-a, worker-b]
  opencode_roles:
    - principal_id: chief
      route: a
      model: local
    - principal_id: manager
      route: b
      model: local
    - principal_id: worker-a
      route: a
      model: local
      worker_slot: a
    - principal_id: worker-b
      route: b
      model: local
      worker_slot: b
"""


def principals():
    return (
        EngineeringPrincipal("chief", "chief_engineer", frozenset({"operator"})),
        EngineeringPrincipal("manager", "engineering_manager", frozenset({"operator"})),
        EngineeringPrincipal("worker-a", "worker", frozenset({"operator"})),
        EngineeringPrincipal("worker-b", "worker", frozenset({"operator"})),
    )


def test_registration_rejects_unborn_delivery_without_creating_project(tmp_path):
    config = tmp_path / "workers.yaml"
    config.write_text(CONFIG.format(root=tmp_path / "quarantine"))
    owner = EngineeringPrincipal("owner", "product_owner", frozenset({"operator"}))
    service = BridgeService(str(tmp_path / "runtime.sqlite3"), str(config), engineering_principals=(*principals(), owner))
    repo = tmp_path / "external"
    subprocess.run(["git", "init", "-qb", "main", str(repo)], check=True)
    try:
        with pytest.raises(ValueError, match="delivery branch.*committed"):
            service.register_project(name="External", repo_path=str(repo), mode="hierarchical",
                delivery_branch="refs/heads/main", owner_principal_id="owner", verification_command="")
        assert service.task_store.list_projects() == []
        assert owner.projects == frozenset({"operator"})
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                        "commit", "-qm", "Approved base", "--allow-empty"], check=True)
        subprocess.run(["git", "-C", str(repo), "branch", "delivery"], check=True)
        registered = service.register_project(name="External", repo_path=str(repo), mode="hierarchical",
            delivery_branch="refs/heads/delivery", owner_principal_id="owner", verification_command="")
        assert not registered.metadata["managed_repository"]
        assert registered.metadata["repository_readiness"]["ready"]
    finally:
        service.store.close()


def test_provisioning_grants_all_roles_and_restores(tmp_path):
    config = tmp_path / "workers.yaml"
    config.write_text(CONFIG.format(root=tmp_path / "quarantine"))
    db = tmp_path / "runtime.sqlite3"
    service = BridgeService(str(db), str(config), engineering_principals=principals())
    try:
        project = service.create_project("Disposable", str(tmp_path))
        provisioned = service.provision_project(
            project.project_id, delivery_branch="refs/heads/main", verification_command="pytest"
        )
        assert set(provisioned.metadata["engineering_bindings"]) == {
            "chief_engineer", "engineering_manager", "worker_a", "worker_b"
        }
        assert all(project.project_id in principal.projects for principal in service.organization._principals.values())
    finally:
        service.store.close()

    restored = BridgeService(str(db), str(config), engineering_principals=principals())
    try:
        assert all(project.project_id in principal.projects for principal in restored.organization._principals.values())
        assert restored.provision_project(project.project_id, delivery_branch="refs/heads/main").project_id == project.project_id
    finally:
        restored.store.close()


def test_project_lifecycle_unregisters_reregisters_and_deletes_managed_repo(tmp_path, monkeypatch):
    config = tmp_path / "workers.yaml"
    config.write_text(CONFIG.format(root=tmp_path / "quarantine"))
    db = tmp_path / "runtime.sqlite3"
    owner = EngineeringPrincipal("owner", "product_owner", frozenset({"operator"}))
    service = BridgeService(str(db), str(config), engineering_principals=(*principals(), owner))
    root = tmp_path / "repositories"
    root.mkdir(mode=0o700)
    monkeypatch.setenv("DAB_MANAGED_REPOSITORY_ROOT", str(root))
    repository = root / "Managed"
    try:
        project = service.register_project(
            name="Managed", repo_path="", mode="hierarchical",
            delivery_branch="refs/heads/main", verification_command="",
            owner_principal_id="owner", registration_mode="new", managed_repository=True,
        )
        ready = project.metadata["repository_readiness"]
        assert ready["ready"] and ready["repository"] == str(repository)
        assert subprocess.check_output(["git", "-C", str(repository), "rev-parse", "refs/heads/main"], text=True).strip() == ready["revision"]
        service.unregister_project(project.project_id, "owner")
        assert project.project_id not in service.organization._principals["chief"].projects
        assert project.project_id in service.organization._principals["owner"].projects
        service.register_project(
            name="Managed", repo_path="", mode="hierarchical",
            delivery_branch="refs/heads/main", verification_command="",
            owner_principal_id="owner", registration_mode="new", managed_repository=True,
        )
        service.unregister_project(project.project_id, "owner")
        service.delete_project(project.project_id, remove_history=True, remove_artifacts=True,
                               remove_repository=True, owner_principal_id="owner")
        assert not repository.exists()
        assert service.store.connection.execute("SELECT 1 FROM projects WHERE project_id = ?", (project.project_id,)).fetchone() is None
    finally:
        service.store.close()
import subprocess

import pytest
