"""Run the live dashboard against an isolated, populated V2 runtime on loopback.

From the dashboard checkout: .venv/bin/python -IB scripts/control_center_fixture.py
Use --check to seed and probe the HTTP APIs, then exit. Without it, the fixture
prints connection details (no secrets) and serves until SIGINT or SIGTERM.
Both modes delete their private state directory on normal shutdown.
"""

from __future__ import annotations

import argparse
import asyncio
from itertools import count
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
TEMP_ROOT = Path("/tmp/opencode")
HOST = "127.0.0.1"
PROJECT = "control-center-fixture"
EMPTY_PROJECT = "control-center-empty"
TARGET = "refs/heads/delivery"
ROLES = {"chief": "chief_engineer", "manager": "engineering_manager", "alice": "worker",
         "bob": "worker", "owner": "product_owner", "operator": "runtime_service"}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True, timeout=15).strip()


def artifact(repo, path, content, parent=None):
    # The V2 verifier requires real commit objects. Build them only in the
    # throwaway repo, without invoking git commit or touching a checkout branch.
    (repo / path).write_text(content, encoding="utf-8")
    git(repo, "add", "--", path)
    parents = ["-p", parent] if parent else []
    return git(repo, "commit-tree", git(repo, "write-tree"), *parents, "-m", content.strip())


async def seed(rpc, repo, latest_event_id):
    serial = count(1)

    async def change(actor, op, **params):
        return await rpc(actor, op, request_id=f"fixture-{next(serial)}", **params)

    async def act(actor, op, item, **params):
        return await change(actor, op, responsibility_id=item["responsibility_id"],
                            expected_revision=item["revision"], **params)

    async def acknowledge(actor, item):
        return await act(actor, "acknowledge_responsibility", item)

    async def create(title, objective, *deps, **params):
        return (await change("chief", "create_milestone", title=title, objective=objective,
                             scope=["fixture documents"], depends_on=list(deps), **params))["milestone"]

    async def advance(item, target, reason, **params):
        return await change("chief", "advance_milestone", milestone_id=item["milestone_id"],
                            expected_revision=item["revision"], target=target, reason=reason, **params)

    async def workflow(title, objective, files, *, predecessor=(), corrections=False, accept=False):
        requirement = "Check the landed fixture documents"
        scope = "fixture documents"
        milestone = await create(title, objective, *predecessor, required_deliverables=[scope],
                                 verification_requirements=[requirement])
        if not predecessor:
            await change("operator", "configure_integration", target_branch=TARGET,
                         verification_command="git diff --check HEAD^ HEAD")
        mid = milestone["milestone_id"]
        ready = await advance(milestone, "ready", "Scope and dependencies reviewed")
        planning = await advance(ready["milestone"], "planning", "Delegate document work", manager_id="manager")
        plan = await acknowledge("manager", planning["planning"])
        assigned = await act("manager", "start_execution", plan,
                             expected_milestone_revision=planning["milestone"]["revision"], assignments=[
                                 {"worker_id": worker, "title": f"Write {path}",
                                  "spec": f"Add a bounded fixture document at {path}.",
                                  "acceptance_criteria": ["Documents the expected check"], "authorized_files": [path]}
                                 for worker, path in files])
        base = git(repo, "rev-parse", TARGET)

        async def deliver(worker, path, work, summary):
            work = await acknowledge(worker, work)
            git(repo, "switch", "--quiet", "--detach", base)
            oid = artifact(repo, path, summary + "\n", base)
            # Keep source objects reachable for the lifetime of the fixture.
            git(repo, "update-ref", f"refs/fixture/artifacts/{next(serial)}", oid)
            git(repo, "restore", "--staged", "--worktree", "--", path)
            return await act(worker, "submit_deliverable", work, artifact_ref=f"git:{oid}",
                             git_base=base, summary=summary)

        async def review(delivery, verdict, feedback):
            review_work = await acknowledge("manager", delivery["review"])
            return await act("manager", "review_deliverable", review_work, verdict=verdict,
                             feedback=feedback, submission_id=delivery["submission"]["submission_id"])

        submissions = []
        for (worker, path), work in zip(files, assigned["assignments"]):
            delivery = await deliver(worker, path, work, f"{path}: initial check notes")
            if corrections and worker == "bob":
                revision = await review(delivery, "correct", "Document the regression check and expected result.")
                delivery = await deliver(worker, path, revision["next_responsibility"],
                                         f"{path}: regression check expects all fixture documents to be tracked")
            reviewed = await review(delivery, "accept", "The document covers the assigned scope.")
            submissions.append(delivery["submission"]["submission_id"])

        async def package(work, limitation, verdict, feedback):
            work = await acknowledge("manager", work)
            result = await act("manager", "consolidate_deliverables", work,
                               accepted_submission_ids=submissions, accepted_decision_ids=submissions,
                               scope_coverage={scope: submissions}, known_limitations=[limitation],
                               proposed_verification=[requirement])
            ref = {key: result["package"][key] for key in ("package_id", "package_revision")}
            review_work = await acknowledge("chief", result["handoff"])
            return ref, await act("chief", "review_consolidation", review_work, **ref,
                                  verdict=verdict, feedback=feedback)

        work = reviewed["next_responsibility"]
        if corrections:
            _, corrected = await package(work, "Coverage note needs clarification", "correct",
                                         "Clarify what the Git verification proves.")
            work = corrected["next_responsibility"]
        package_ref, approved = await package(work, "Checks track fixture content, not production behavior",
                                              "approve", "Package is ready for verified integration.")
        binding = dict(**package_ref, milestone_id=mid, expected_revision=approved["milestone"]["revision"],
                       package_decision_id=approved["decision"]["decision_id"])
        for sid in submissions:
            intent = await change("chief", "request_integration", **binding, submission_id=sid,
                                  target_tip=git(repo, "rev-parse", TARGET))
            result = await rpc("chief", "run_integration", integration_id=intent["integration"]["integration_id"])
            landed = result["integration"]
            require(landed["status"] == "merged" and landed["verification"]["exit_code"] == 0
                    and result["observed_marker"] == git(repo, "rev-parse", TARGET), "Git landing was not verified")
        evidence = await change("chief", "verify_milestone", **binding, product_owner_id="owner", checks=[{
            "requirement": requirement, "status": "passed", "revision": git(repo, "rev-parse", TARGET),
            "command": "git ls-files --error-unmatch README.md " + " ".join(path for _, path in files),
        }])
        if not accept:
            require(evidence["milestone"]["status"] == "awaiting_operator_acceptance", "Missing acceptance handoff")
            return mid
        owner_work = await acknowledge("owner", evidence["responsibility"])
        accepted = await act("owner", "accept_milestone", owner_work, verdict="accept",
                             evidence_id=evidence["evidence"]["evidence_id"],
                             evidence_revision=evidence["evidence"]["evidence_revision"],
                             feedback="Verified fixture documentation accepted.")
        require(accepted["milestone"]["status"] == "accepted", "Missing acceptance decision")
        return mid

    accepted = await workflow("Document the baseline", "Make the fixture workflow reproducible.",
                              [("alice", "baseline.txt"), ("bob", "regression.txt")], corrections=True, accept=True)
    pending = await workflow("Submit the operator checklist", "Review the exact landed checklist evidence.",
                             [("alice", "checklist.txt")], predecessor=(accepted,))
    sent = await change("chief", "send_communication", recipient_id="manager", communication_type="assignment",
                        content="The checklist is awaiting Product Owner acceptance.", milestone_id=pending,
                        related_event_id=latest_event_id(), idempotency_key="fixture-checklist-handoff")
    cid = sent["communication_id"]
    await change("operator", "deliver_communication", communication_id=cid, outcome="delivered")
    await change("manager", "acknowledge_communication", communication_id=cid)
    follow_up = await create("Review follow-up scope", "Start after the operator accepts the checklist.", pending)
    return {"accepted": accepted, "pending_acceptance": pending, "follow_up": follow_up["milestone_id"]}


async def serve(root, port, check):
    # Ignore inherited service endpoints/credentials, user Git config and proxies.
    os.environ.clear()
    os.environ.update(PATH=os.defpath, HOME=str(root), TMPDIR=str(root), LANG="C.UTF-8",
                      XDG_CONFIG_HOME=str(root), XDG_DATA_HOME=str(root), XDG_STATE_HOME=str(root),
                      GIT_CONFIG_NOSYSTEM="1", GIT_TEMPLATE_DIR="/dev/null")
    tempfile.tempdir = str(root)
    os.chdir(root)
    sys.dont_write_bytecode = True
    sys.path[:0] = [str(RUNTIME / "src"), str(DASHBOARD / "src")]

    import agent_bridge.runtime.daemon as deployed
    from agent_bridge.models import Project
    from agent_bridge.runtime.identity import EngineeringPrincipal
    from agent_bridge.runtime.protocol import PROTOCOL_VERSION
    from agent_bridge_dashboard.app import DashboardServer, DashboardState, RuntimeClient
    import httpx2

    require(Path(deployed.__file__).resolve().is_relative_to(RUNTIME.resolve()), "Wrong runtime import origin")
    revision = git(RUNTIME, "rev-parse", "HEAD")
    repo = root / "repo"
    repo.mkdir()
    git(repo, "init", "--quiet", "--initial-branch=fixture", "--template=")
    git(repo, "config", "user.name", "Control Center Fixture")
    git(repo, "config", "user.email", "fixture@example.invalid")
    base = artifact(repo, "README.md", "# Control Center Fixture\n\nDisposable engineering workflow.\n")
    git(repo, "update-ref", TARGET, base)
    git(repo, "switch", "--quiet", "--detach", base)

    credentials = {"username": "operator", "password": secrets.token_urlsafe(32)}
    credential_path = root / "operator.json"
    with os.fdopen(os.open(credential_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
        json.dump(credentials, stream)
    workers = root / "workers.yaml"
    workers.write_text("workers: []\n", encoding="utf-8")
    tokens = {actor: secrets.token_urlsafe(32) for actor in ROLES}
    principals = {tokens[actor]: EngineeringPrincipal(actor, role, frozenset({PROJECT, EMPTY_PROJECT}))
                  for actor, role in ROLES.items()}
    legacy = secrets.token_urlsafe(32)
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    daemon = deployed.RuntimeDaemon(db_path=str(root / "runtime.sqlite3"), config_path=str(workers),
                                    host=HOST, port=0, token=legacy, principal_tokens=principals)
    try:
        # The deployed workflow test uses this repository API for project bootstrap.
        daemon.service.task_store.insert_project(Project(project_id=PROJECT, name="Control Center Fixture",
                                                          repo_path=str(repo)))
        daemon.service.task_store.insert_project(Project(project_id=EMPTY_PROJECT, name="Empty Fixture Workspace",
                                                          repo_path=str(repo)))
        await daemon.start()
        runtime_url = f"http://{HOST}:{daemon.bound_port}"
        async with httpx2.AsyncClient(base_url=runtime_url, timeout=25, trust_env=False) as client:
            async def rpc(actor, op, **params):
                response = await client.post("/v1/rpc", headers={"Authorization": f"Bearer {tokens[actor]}"}, json={
                    "protocol_version": PROTOCOL_VERSION, "op": f"v2_{op}",
                    "params": {"project_id": PROJECT, **params},
                })
                require(response.is_success, f"V2 {op} ({actor}): HTTP {response.status_code}: {response.text}")
                return response.json()["result"]

            milestones = await seed(rpc, repo, lambda: daemon.service.store.list_events(project_id=PROJECT)[-1].id)
        git(repo, "switch", "--quiet", "--detach", TARGET)
        require(daemon.manager_dispatcher is None, "Fixture must not run a manager dispatcher")
        require(daemon.service.store.connection.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0,
                "Fixture unexpectedly created worker jobs")

        state = DashboardState("live", RuntimeClient(runtime_url, legacy), session_config={
            "_operator_db": str(root / "operator.sqlite3"), "_v2_projects": [PROJECT, EMPTY_PROJECT],
            "_v2_owner_token": tokens["owner"], "_v2_chief_token": tokens["chief"], "_registration_root": str(root), "_bound_sessions_only": True,
        })
        with DashboardServer((HOST, port), state, {**credentials, "mode": "live", "auth_disabled": False,
                                                   "secret": secrets.token_urlsafe(32), "token": secrets.token_urlsafe(32)}) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            url = f"http://{HOST}:{server.server_port}"
            try:
                async with httpx2.AsyncClient(base_url=url, timeout=10, trust_env=False) as client:
                    response = await client.post("/api/login", json=credentials)
                    require(response.is_success, f"Dashboard login failed: HTTP {response.status_code}")
                    response = await client.get("/api/snapshot")
                    require(response.is_success, f"Dashboard snapshot failed: HTTP {response.status_code}")
                    response = await client.get("/api/document", params={"project_id": PROJECT, "path": "README.md"})
                    require(response.is_success, f"Dashboard fixture document failed: HTTP {response.status_code}")
                    response = await client.get("/api/organization", params={"project_id": PROJECT, "section": "evidence"})
                    require(response.is_success, f"Dashboard evidence projection failed: HTTP {response.status_code}")
                    statuses = {item["milestone"]["status"] for item in response.json()["items"]}
                    require(statuses == {"accepted", "awaiting_operator_acceptance"}, "Dashboard lacks populated acceptance evidence")
                print(json.dumps({"url": url, "credential_path": str(credential_path), "project_id": PROJECT,
                                  "runtime_commit": revision, "milestones": milestones, "pid": os.getpid(),
                                  "check_only": check}), flush=True)
                if not check:
                    await stop.wait()
            finally:
                server.shutdown()
                thread.join()
                state.operator_store.connection.close()
    finally:
        await daemon.stop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0, help="dashboard loopback port (default: allocate a free port)")
    parser.add_argument("--check", action="store_true", help="verify setup over HTTP, then shut down and clean up")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("--port must be in 0..65535")
    with tempfile.TemporaryDirectory(prefix="control-center-fixture-", dir=TEMP_ROOT) as directory:
        asyncio.run(serve(Path(directory), args.port, args.check))


if __name__ == "__main__":
    main()
