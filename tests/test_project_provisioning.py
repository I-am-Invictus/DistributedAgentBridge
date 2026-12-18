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
