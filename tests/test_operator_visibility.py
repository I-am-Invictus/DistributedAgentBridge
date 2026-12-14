"""Phase 4F.2: operator-visibility tools and the integration execution path
through the MCP surface (legacy mode), plus daemon-transport parity checks.

Covers the five Phase 4F.2 additions: ``project_list``,
``project_update_metadata``, ``escalation_list``, ``integration_list``, and
``task_integrate`` — tool registration, schemas, behavior, error contracts,
and the closed project-metadata key set.
"""

from __future__ import annotations

import os
import subprocess

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from agent_bridge.models import Integration
from agent_bridge.server import create_server
from agent_bridge.service import BridgeService
from agent_bridge.worktrees import WorktreeManager

CONFIG = """
mock:
  delay_seconds: 0.05
workers:
  - worker_id: w1
    machine: local
    adapter: mock
    available: true
"""


@pytest.fixture()
async def service(tmp_path):
    config_path = tmp_path / "workers.yaml"
    config_path.write_text(CONFIG)
    svc = BridgeService(str(tmp_path / "jobs.db"), str(config_path))
    yield svc
    await svc.shutdown()


@pytest.fixture()
async def server(service):
    return create_server(service)


async def call(server, tool_name, **arguments):
    result = await server.call_tool(tool_name, arguments)
    return result.structured_content


# --------------------------------------------------------------------- git


def _git(cwd, *args):
    result = subprocess.run(
        ["git", "-C", cwd, *args],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, f"git {' '.join(args)} failed: {result.stderr}"
    return result.stdout.strip()


@pytest.fixture()
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    _git(str(path), "init", "-b", "main")
    _git(str(path), "config", "user.email", "bridge@test")
    _git(str(path), "config", "user.name", "bridge test")
    (path / "README.md").write_text("# repo\n")
    _git(str(path), "add", "README.md")
    _git(str(path), "commit", "-m", "initial")
    return str(path)


# ------------------------------------------------------------- tool surface


async def test_new_tools_registered_with_schemas(server):
    tools = {t.name: t for t in await server.list_tools()}
    for name in (
        "project_list",
        "project_update_metadata",
        "escalation_list",
        "integration_list",
        "task_integrate",
    ):
        assert name in tools
        assert tools[name].input_schema is not None
    # task_integrate takes task_id and an optional decided_by.
    props = tools["task_integrate"].input_schema["properties"]
    assert "task_id" in props
    assert "decided_by" in props
    # project_update_metadata exposes the two closed keys as parameters.
    props = tools["project_update_metadata"].input_schema["properties"]
    assert "project_id" in props
    assert "autonomous_integration" in props
    assert "verification_command" in props


# ---------------------------------------------------------- project_list


async def test_project_list_tool(service, server, repo):
    project = service.tasks.create_project("demo", repo)
    listing = await call(server, "project_list")
    assert listing["count"] == 1
    row = listing["projects"][0]
    assert row["project_id"] == project.project_id
    assert row["name"] == "demo"
    assert row["repo_path"] == repo
    # Metadata is visible for operator discovery (defaults present/absent).
    assert row["metadata"] == {}


# ------------------------------------------------- project_update_metadata


async def test_project_update_metadata_tool(service, server, repo):
    project = service.tasks.create_project("demo", repo)

    updated = await call(
        server,
        "project_update_metadata",
        project_id=project.project_id,
        autonomous_integration=True,
        verification_command="make test",
    )
    assert updated["metadata"]["autonomous_integration"] is True
    assert updated["metadata"]["verification_command"] == "make test"

    listing = await call(server, "project_list")
    assert listing["projects"][0]["metadata"]["autonomous_integration"] is True

    # An empty verification_command clears it.
    cleared = await call(
        server,
        "project_update_metadata",
        project_id=project.project_id,
        verification_command="",
    )
    assert cleared["metadata"]["verification_command"] == ""


async def test_project_update_metadata_rejects_unknown_keys(service, server, repo):
    project = service.tasks.create_project("demo", repo)
    # The closed key set is enforced at the service boundary: orchestration
    # mode keeps its dedicated tool and is not a metadata-update key.
    with pytest.raises(ValueError):
        service.update_project_metadata(
            project.project_id, {"orchestration_mode": "hierarchical"}
        )
    with pytest.raises(ValueError):
        service.update_project_metadata(project.project_id, {"bogus_key": 1})
    # Value types are enforced at the service boundary.
    with pytest.raises(ValueError):
        service.update_project_metadata(
            project.project_id, {"autonomous_integration": "yes"}
        )
    with pytest.raises(ValueError):
        service.update_project_metadata(
            project.project_id, {"verification_command": 42}
        )
    # The tool layer rejects unknown projects and empty updates.
    with pytest.raises(ToolError):
        await call(
            server,
            "project_update_metadata",
            project_id="proj-nonexistent",
            autonomous_integration=True,
        )
    with pytest.raises(ToolError):
        await call(server, "project_update_metadata", project_id=project.project_id)


# ---------------------------------------------------------- escalation_list


async def test_escalation_list_tool(service, server):
    empty = await call(server, "escalation_list")
    assert empty == {"escalations": [], "count": 0}

    project = service.tasks.create_project("demo", "/nonexistent")
    record, created = service._manager_store.upsert_open_escalation(
        project_id=project.project_id,
        fingerprint="fp-1",
        severity="warning",
        detail={"reason": "test escalation"},
    )
    assert created

    listing = await call(server, "escalation_list")
    assert listing["count"] == 1
    assert listing["escalations"][0]["escalation_id"] == record.escalation_id
    assert listing["escalations"][0]["status"] == "open"

    filtered = await call(
        server, "escalation_list", project_id=project.project_id, status="open"
    )
    assert filtered["count"] == 1
    other = await call(
        server, "escalation_list", project_id="proj-other", status="open"
    )
    assert other["count"] == 0


# --------------------------------------------------------- integration_list


async def test_integration_list_tool(service, server, repo):
    project = service.tasks.create_project("demo", repo)
    task = service.tasks.create_task(
        title="t", spec="s", repo_path=repo, project_id=project.project_id
    )
    assert await call(server, "integration_list") == {
        "integrations": [],
        "count": 0,
    }

    # A durable request row (the list tool is a read surface; the request
    # lifecycle itself is covered by the executor tests).
    service.task_store.insert_integration(
        Integration(
            integration_id="int-test000001",
            task_id=task.task_id,
            status="requested",
            decided_by="operator",
        )
    )
    listing = await call(server, "integration_list")
    assert listing["count"] == 1
    row = listing["integrations"][0]
    assert row["task_id"] == task.task_id
    assert row["status"] == "requested"
    assert row["decided_by"] == "operator"

    by_task = await call(server, "integration_list", task_id=task.task_id)
    assert by_task["count"] == 1
    by_status = await call(server, "integration_list", status="requested")
    assert by_status["count"] == 1
    by_project = await call(
        server, "integration_list", project_id=project.project_id
    )
    assert by_project["count"] == 1
    missing = await call(server, "integration_list", status="merged")
    assert missing["count"] == 0


# ------------------------------------------------------------ task_integrate


async def test_task_integrate_tool_full_flow(service, server, repo, tmp_path):
    """The tool drives the executor end-to-end over the service surface."""
    tm = service.tasks
    jm = service.manager
    project = tm.create_project("demo", repo, metadata={})
    task = tm.create_task(
        title="t", spec="s", repo_path=repo, project_id=project.project_id
    )
    claimed, att, job = tm.submit_attempt(task.task_id, "w1")
    jm.assign_worker(job.job_id, "w1")
    jm.mark_running(job.job_id)
    worktrees = WorktreeManager(
        worktree_root=str(tmp_path / "wt"), store=service.store
    )
    wt = worktrees.create(repo, job.job_id)
    with open(os.path.join(wt.path, "result.txt"), "w") as fh:
        fh.write("worker result\n")
    _git(wt.path, "add", "result.txt")
    _git(wt.path, "commit", "-m", "worker result")
    jm.complete_job(
        job.job_id, {"summary": "done", "files_changed": ["result.txt"]}
    )
    tm.on_job_finished(job.job_id)
    tm.record_review(
        task.task_id,
        reviewer="operator",
        verdict="approve",
        attempt_id=att.attempt_id,
    )
    assert (
        service.task_store.get_task_or_raise(task.task_id).state.value
        == "AWAITING_INTEGRATION"
    )

    result = await call(server, "task_integrate", task_id=task.task_id)

    assert result["status"] == "merged"
    assert result["target_branch"] == "main"
    assert os.path.isfile(os.path.join(repo, "result.txt"))
    assert (
        service.task_store.get_task_or_raise(task.task_id).state.value
        == "COMPLETED"
    )
    # The integration is visible through the operator tool.
    listing = await call(server, "integration_list", task_id=task.task_id)
    assert listing["count"] == 1
    assert listing["integrations"][0]["status"] == "merged"


async def test_task_integrate_tool_unknown_task(service, server):
    with pytest.raises(ToolError):
        await call(server, "task_integrate", task_id="task-nonexistent")


async def test_task_integrate_tool_wrong_state(service, server, repo):
    project = service.tasks.create_project("demo", repo)
    task = service.tasks.create_task(
        title="t", spec="s", repo_path=repo, project_id=project.project_id
    )
    # The task is READY (never ran): integration is refused, not forced.
    with pytest.raises(ToolError):
        await call(server, "task_integrate", task_id=task.task_id)


async def test_task_integrate_tool_worker_self_approval(service, server, repo, tmp_path):
    tm = service.tasks
    jm = service.manager
    project = tm.create_project("demo", repo)
    task = tm.create_task(title="t", spec="s", repo_path=repo, project_id=project.project_id)
    claimed, att, job = tm.submit_attempt(task.task_id, "w1")
    jm.assign_worker(job.job_id, "w1")
    jm.mark_running(job.job_id)
    worktrees = WorktreeManager(worktree_root=str(tmp_path / "wt"), store=service.store)
    wt = worktrees.create(repo, job.job_id)
    with open(os.path.join(wt.path, "result.txt"), "w") as fh:
        fh.write("worker result\n")
    _git(wt.path, "add", "result.txt")
    _git(wt.path, "commit", "-m", "worker result")
    jm.complete_job(job.job_id, {"summary": "done"})
    tm.on_job_finished(job.job_id)
    tm.record_review(
        task.task_id, reviewer="w1", verdict="approve", attempt_id=att.attempt_id
    )

    # Worker self-approval is refused at execution time: the failure is
    # recorded on the integration row and the task escalates — it is never
    # silently resolved, and the tool returns the recorded outcome.
    result = await call(
        server, "task_integrate", task_id=task.task_id, decided_by="w1"
    )
    assert result["status"] == "failed"
    assert result["failure_class"] == "authorization"
    assert (
        service.task_store.get_task_or_raise(task.task_id).state.value
        == "ESCALATED"
    )