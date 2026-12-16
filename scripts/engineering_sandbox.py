"""Create/start a disposable, loopback-only V2 preview. Never starts inference."""

import argparse
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time
import urllib.request

from agent_bridge.models import Project
from agent_bridge.storage import JobStore
from agent_bridge.taskstore import TaskStore


RUNTIME = Path(__file__).resolve().parents[1]
PROJECT = "engineering-sandbox"
ROLES = {"po": "product_owner", "chief": "chief_engineer", "manager": "engineering_manager",
         "worker-a": "worker", "worker-b": "worker", "service": "runtime_service"}


def initialize(root):
    root.mkdir(mode=0o700)
    (root / "repositories").mkdir()
    repo = root / "repositories" / "EngineeringSandbox"
    subprocess.run(["git", "init", "-q", "-b", "sandbox", str(repo)], check=True)
    (repo / "README.md").write_text("# EngineeringSandbox\n\nDisposable milestone trial. No production code.\n")
    for args in (["config", "user.name", "Engineering Sandbox"],
                 ["config", "user.email", "sandbox@example.invalid"],
                 ["add", "README.md"], ["commit", "-qm", "Initialize sandbox"], ["branch", "delivery"]):
        subprocess.run(["git", "-C", str(repo), *args], check=True)
    store = JobStore(root / "runtime.sqlite3")
    try:
        TaskStore(store).insert_project(Project(project_id=PROJECT, name="EngineeringSandbox", repo_path=str(repo)))
    finally:
        store.close()
    (root / "workers.yaml").write_text("workers: []\n")
    (root / "principals.json").write_text(json.dumps([
        {"token": secrets.token_urlsafe(32), "principal_id": name, "role": role, "projects": [PROJECT]}
        for name, role in ROLES.items()
    ]))
    (root / "operator.json").write_text(json.dumps({
        name: secrets.token_urlsafe(32) for name in ("runtime_token", "password", "cookie_secret")
    }))


def start(args, root):
    if root.stat().st_uid != os.geteuid() or root.stat().st_mode & 0o077:
        raise ValueError("sandbox root must be owner-only")
    local = json.loads((root / "operator.json").read_text())
    principals = {item["principal_id"]: item for item in json.loads((root / "principals.json").read_text())}
    dashboard = args.dashboard.resolve()
    env = {**os.environ, "AGENT_BRIDGE_RUNTIME_TOKEN": local["runtime_token"]}
    cred = args.credentials.resolve()
    dashboard_env = {**env, "PYTHONPATH": str(dashboard / "src"), "DASHBOARD_MODE": "live",
                     "DASHBOARD_OPERATOR_DB": str(root / "dashboard.sqlite3"),
                     "DASHBOARD_PASSWORD": local["password"], "DASHBOARD_USERNAME": "operator",
                     "DASHBOARD_SESSION_SECRET": local["cookie_secret"], "DASHBOARD_HOST": "127.0.0.1",
                     "DASHBOARD_PORT": str(args.dashboard_port), "DASHBOARD_LOG_LEVEL": "WARNING",
                     "DASHBOARD_DEPLOYMENT_PROVENANCE": "Isolated EngineeringSandbox preview",
                     "DASHBOARD_ALLOWED_NETWORKS": "127.0.0.0/8", "DASHBOARD_TOKEN": "",
                     "DASHBOARD_V2_PROJECTS": PROJECT, "DASHBOARD_V2_OWNER_TOKEN": principals["po"]["token"],
                     "DASHBOARD_REGISTRATION_ROOT": str(root / "repositories"),
                     "DASHBOARD_BOUND_SESSIONS_ONLY": "1",
                     "DASHBOARD_AUTHORIZED_WORKTREE_ROOTS": str(root / "worktrees"),
                     "DASHBOARD_ADDITIONAL_SESSIONS": "", "DASHBOARD_CHIEF_ENGINEER_PROJECTS": ""}
    for role, endpoint, credentials_file in (
        ("CHIEF_ENGINEER", 4100, "manager-serve.env"), ("ENGINEERING_MANAGER", 4100, "manager-serve.env"),
        ("WORKER_A", 4098, "worker-serve.env"), ("WORKER_B", 4099, "worker2-serve.env"),
    ):
        prefix = "DASHBOARD_" + role
        dashboard_env.update({prefix + "_URL": f"http://127.0.0.1:{endpoint}",
                              prefix + "_CREDENTIALS_FILE": str(cred / credentials_file),
                              prefix + "_MODEL": "thor2/qwen4-35b-a3b", prefix + "_PIN_MODEL": "1",
                              prefix + "_SESSION_ID": ""})
    runtime_url = f"http://127.0.0.1:{args.runtime_port}"
    dashboard_env["AGENT_BRIDGE_RUNTIME_URL"] = runtime_url
    processes = []
    try:
        processes.append(subprocess.Popen([sys.executable, "-m", "agent_bridge.runtime", "--host", "127.0.0.1",
                                           "--port", str(args.runtime_port), "--db", str(root / "runtime.sqlite3"),
                                           "--config", str(root / "workers.yaml"), "--principal-credentials",
                                           str(root / "principals.json")], cwd=RUNTIME, env={**env, "PYTHONPATH": str(RUNTIME / "src")}))
        for _ in range(50):
            if processes[0].poll() is not None:
                raise RuntimeError("isolated runtime failed to start")
            try:
                req = urllib.request.Request(runtime_url + "/health", headers={"Authorization": "Bearer " + local["runtime_token"]})
                with urllib.request.urlopen(req, timeout=.25):
                    break
            except OSError:
                time.sleep(.1)
        else:
            raise RuntimeError("isolated runtime did not become healthy")
        processes.append(subprocess.Popen([str(dashboard / ".venv/bin/python"), "-m", "agent_bridge_dashboard.app"],
                                          cwd=dashboard, env=dashboard_env))
        print(f"EngineeringSandbox preview: http://127.0.0.1:{args.dashboard_port} (operator; password in {root / 'operator.json'})", flush=True)
        while all(process.poll() is None for process in processes):
            time.sleep(.5)
        raise RuntimeError("isolated service exited unexpectedly")
    except KeyboardInterrupt:
        pass
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
        for process in processes:
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("init", "start"))
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--dashboard", type=Path, default=Path.home() / "code/DistributedAgentBridge-dashboard")
    parser.add_argument("--credentials", type=Path, default=Path.home() / ".config/agent-bridge")
    parser.add_argument("--runtime-port", type=int, default=14310)
    parser.add_argument("--dashboard-port", type=int, default=14390)
    args = parser.parse_args()
    root = args.root.resolve()
    if root.parent != Path("/tmp/opencode").resolve() or not root.name.startswith("engineering-sandbox-"):
        parser.error("root must be a new /tmp/opencode/engineering-sandbox-* directory")
    os.umask(0o077)
    if args.action == "init":
        initialize(root)
    else:
        start(args, root)


if __name__ == "__main__":
    main()
