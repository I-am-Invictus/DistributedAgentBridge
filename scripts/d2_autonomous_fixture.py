"""Serve a browser-driven V2 autonomous workflow in disposable state.

The runtime and dashboard are real HTTP services.  The runtime uses the
verified R5 deterministic WorkflowAdapter, which creates real disposable Git
commits but never contacts a model endpoint.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import tempfile
import threading

DASHBOARD = Path(__file__).resolve().parents[1]
RUNTIME = Path(os.getenv("DAB_RUNTIME_CHECKOUT", "/tmp/opencode/dab-d2-runtime"))
ROOT = Path("/tmp/opencode")
HOST = "127.0.0.1"
PROJECT = "p"


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


async def serve(root: Path, port: int) -> None:
    os.environ.clear()
    os.environ.update(PATH=os.defpath, HOME=str(root), TMPDIR=str(root), LANG="C.UTF-8",
                      XDG_CONFIG_HOME=str(root), XDG_DATA_HOME=str(root), XDG_STATE_HOME=str(root),
                      GIT_CONFIG_NOSYSTEM="1", GIT_TEMPLATE_DIR="/dev/null")
    tempfile.tempdir = str(root)
    os.chdir(root)
    sys.dont_write_bytecode = True
    sys.path[:0] = [str(RUNTIME / "src"), str(DASHBOARD / "src"), str(RUNTIME / "tests")]

    from agent_bridge.models import Project
    from agent_bridge.runtime.daemon import RuntimeDaemon
    from agent_bridge.runtime.identity import EngineeringPrincipal
    from agent_bridge.organization_live import LiveRoleBinding
    from test_v2_autonomous_workflow import WorkflowAdapter
    from agent_bridge_dashboard.app import DashboardServer, DashboardState, RuntimeClient

    repo = root / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    git(repo, "config", "user.name", "D2 Fixture")
    git(repo, "config", "user.email", "fixture@example.invalid")
    (repo / "README.md").write_text("# D2 autonomous fixture\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "base"], check=True)
    subprocess.run(["git", "-C", str(repo), "branch", "delivery"], check=True)

    actors = {"chief": "chief_engineer", "manager": "engineering_manager", "alice": "worker",
              "bob": "worker", "owner": "product_owner"}
    tokens = {actor: secrets.token_urlsafe(32) for actor in actors}
    principals = {tokens[actor]: EngineeringPrincipal(actor, role, frozenset({PROJECT}))
                  for actor, role in actors.items()}
    config = root / "workers.yaml"
    config.write_text("workers: []\n", encoding="utf-8")
    legacy_token = secrets.token_urlsafe(32)
    daemon = RuntimeDaemon(db_path=str(root / "runtime.sqlite3"), config_path=str(config),
                           host=HOST, port=0, token=legacy_token,
                           principal_tokens=principals)
    daemon.service.task_store.insert_project(Project(
        project_id=PROJECT, name="D2 Autonomous Fixture", repo_path=str(repo),
        metadata={"activation_enabled": True, "autonomous_integration": True,
                  "integration_target_branch": "refs/heads/delivery",
                  "verification_command": "git diff --check HEAD^ HEAD"},
    ))
    adapters = {}
    for actor, role in (("chief", "chief_engineer"), ("manager", "engineering_manager"),
                        ("alice", "worker"), ("bob", "worker")):
        adapter = WorkflowAdapter(daemon.service, actor)
        adapters[actor] = adapter
        daemon.service.register_live_binding(LiveRoleBinding(actor, role, actor, str(repo), frozenset()), adapter)

    await daemon.start()
    async def reconcile_handoffs() -> None:
        while True:
            await daemon.service.handoffs.reconcile()
            await asyncio.sleep(0.05)
    handoff_task = asyncio.create_task(reconcile_handoffs())
    runtime_url = f"http://{HOST}:{daemon.bound_port}"
    credential = {"username": "operator", "password": secrets.token_urlsafe(32)}
    (root / "operator.json").write_text(json.dumps(credential), encoding="utf-8")
    state = DashboardState("live", RuntimeClient(runtime_url, legacy_token), session_config={
        "_operator_db": str(root / "operator.sqlite3"), "_v2_projects": [PROJECT],
        "_v2_owner_token": tokens["owner"], "_v2_chief_token": tokens["chief"],
        "_chief_projects": [{"project_id": PROJECT, "name": "D2 Autonomous Fixture", "directory": str(repo)}],
        "_bound_sessions_only": True,
    })
    server = DashboardServer((HOST, port), state, {**credential, "mode": "live", "auth_disabled": False,
                                                   "secret": secrets.token_urlsafe(32), "token": secrets.token_urlsafe(32)})
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    print(json.dumps({"url": f"http://{HOST}:{server.server_port}", "project_id": PROJECT,
                      "credential_path": str(root / "operator.json"),
                      "runtime_commit": git(RUNTIME, "rev-parse", "HEAD"),
                      "fixture_root": str(root)}), flush=True)
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    try:
        await stop.wait()
    finally:
        handoff_task.cancel()
        await asyncio.gather(handoff_task, return_exceptions=True)
        server.shutdown()
        thread.join()
        state.operator_store.connection.close()
        await daemon.stop()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=46191)
    parser.add_argument("--directory", default="")
    args = parser.parse_args()
    directory = Path(args.directory) if args.directory else Path(tempfile.mkdtemp(prefix="d2-autonomous-", dir=ROOT))
    asyncio.run(serve(directory, args.port))


if __name__ == "__main__":
    main()
