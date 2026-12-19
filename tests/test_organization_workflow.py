"""Deterministic vertical workflow through the daemon's real HTTP boundary."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import sqlite3
import subprocess
import sys
import threading

import httpx2
import pytest

from agent_bridge.models import Integration, Project, Review, Task, TaskState
from agent_bridge.integration import IntegrationPrecheckError
from agent_bridge.organization import Organization, OrganizationConflict, ReviewDeliverable
from agent_bridge.runtime.daemon import RuntimeDaemon
from agent_bridge.runtime.identity import EngineeringPrincipal
from agent_bridge.storage import JobStore
from agent_bridge.taskstore import TaskStore
from agent_bridge.verified_git import VerifiedGit


def key(item, request_id):
    return {"responsibility_id": item["responsibility_id"], "expected_revision": item["revision"], "request_id": request_id}


TARGET = "refs/heads/delivery"


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def commit_file(repo, name, text):
    (repo / name).write_text(text)
    git(repo, "add", "--", name)
    git(repo, "commit", "-qm", text.strip())
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
async def runtime(tmp_path):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "work", str(repo)], check=True)
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.invalid")
    commit_file(repo, "README", "fixture\n")
    git(repo, "branch", "delivery")
    config = tmp_path / "workers.yaml"
    config.write_text("workers: []\n")
    db = tmp_path / "runtime.db"
    store = JobStore(db)
    TaskStore(store).insert_project(Project(project_id="p", name="isolated", repo_path=str(repo), metadata={
        "integration_target_branch": TARGET,
        "verification_command": "git ls-files --error-unmatch README alice.txt",
    }))
    TaskStore(store).insert_project(Project(project_id="q", name="other", repo_path=str(repo)))
    store.close()
    roles = {"chief": "chief_engineer", "manager": "engineering_manager", "second": "engineering_manager",
             "alice": "worker", "bob": "worker", "outsider": "worker", "owner": "product_owner",
             "other-chief": "chief_engineer", "operator": "runtime_service"}
    principals = {name: EngineeringPrincipal(name, role, frozenset({"q" if name == "outsider" else "p"}))
                  for name, role in roles.items()}
    daemons = []

    async def start():
        daemon = RuntimeDaemon(db_path=str(db), config_path=str(config), port=0,
                               token="legacy-test", principal_tokens=principals)
        daemons.append(daemon)
        await daemon.start()
        return daemon

    async def call(daemon, actor, op, expected=200, project_id="p", **params):
        async with httpx2.AsyncClient(base_url=f"http://127.0.0.1:{daemon.bound_port}") as client:
            response = await client.post("/v1/rpc", headers={"Authorization": f"Bearer {actor}"}, json={
                "protocol_version": 1, "op": op,
                "params": ({"project_id": project_id} if project_id is not None else {}) | params,
            })
        assert response.status_code == expected, response.text
        return response.json().get("result") if expected == 200 else response.json()["error"]

    try:
        yield start, call, db, principals
    finally:
        for daemon in daemons:
            await daemon.stop()


@pytest.mark.asyncio
async def test_runtime_service_can_prepare_delivery_for_opted_in_project_before_first_milestone(runtime):
    start, call, _, _ = runtime
    daemon = await start()
    params = {"target_branch": TARGET, "verification_command": "/usr/bin/python3 -B -m unittest discover -s tests"}
    await call(daemon, "operator", "v2_configure_integration", 409, request_id="no-v2-opt-in", **params)
    daemon.service.task_store.update_project_metadata("p", {"activation_enabled": True})
    await call(daemon, "owner", "v2_configure_integration", 403, request_id="no-runtime-authority", **params)
    await call(daemon, "operator", "v2_configure_integration", 400, request_id="missing-ref",
               **(params | {"target_branch": "refs/heads/missing"}))
    result = await call(daemon, "operator", "v2_configure_integration", request_id="trusted-config", **params)
    assert result["metadata"]["integration_target_branch"] == TARGET
    assert result["metadata"]["verification_command"] == params["verification_command"]
    assert not daemon.service.store.connection.execute("SELECT 1 FROM milestones").fetchone()


async def test_repository_recheck_is_scoped_and_preserves_ready_assignments(runtime):
    start, call, db, _ = runtime
    daemon = await start()
    _, work = await begin(daemon, call)
    repo = db.parent / "repo"
    tip = git(repo, "rev-parse", TARGET)
    git(repo, "update-ref", "-d", TARGET)
    await call(daemon, "manager", "v2_recheck_repository", 403, request_id="not-owner")
    await call(daemon, "owner", "v2_recheck_repository", 403, project_id="q", request_id="wrong-project")
    blocked = await call(daemon, "owner", "v2_recheck_repository", request_id="blocked")
    assert blocked["prerequisite"] == "delivery_revision" and not blocked["dispatch_requested"]
    tasks = (await call(daemon, "owner", "v2_project_projection", section="tasks"))["items"]
    assert all(row["scheduling"]["code"] == "repository_readiness" for row in tasks)
    git(repo, "update-ref", TARGET, tip)
    ready = await call(daemon, "owner", "v2_recheck_repository", request_id="ready")
    assert ready["ready"] and ready["revision"] == tip and not ready["dispatch_requested"]
    assert ready == await call(daemon, "owner", "v2_recheck_repository", request_id="ready")
    tasks = (await call(daemon, "owner", "v2_project_projection", section="tasks"))["items"]
    assert {row["responsibility"]["responsibility_id"] for row in tasks} == {row["responsibility_id"] for row in work}
    assert all(row["task"]["state"] == "READY" and row["activation"] is None for row in tasks)


def assignment(worker):
    return {"worker_id": worker, "title": f"Change {worker}.txt", "spec": "Create the bounded fixture",
            "acceptance_criteria": ["fixture has one line"], "authorized_files": [f"{worker}.txt"]}


async def begin(daemon, call, **create_extra):
    create = dict(request_id="create", title="Test milestone", objective="Verify review", scope=["fixtures"], **create_extra)
    await call(daemon, "legacy-test", "v2_create_milestone", 403, **create)
    await call(daemon, "alice", "v2_create_milestone", 400, role="chief_engineer", **create)
    await call(daemon, "alice", "v2_create_milestone", 403, **create)
    await call(daemon, "chief", "v2_create_milestone", 403, project_id="q", **create)
    m = (await call(daemon, "chief", "v2_create_milestone", **create))["milestone"]
    milestone_id = m["milestone_id"]
    await call(daemon, "chief", "v2_advance_milestone", 400, milestone_id=milestone_id, target="accepted",
               request_id="unimplemented", expected_revision=1, reason="cannot skip")
    ready = (await call(daemon, "chief", "v2_advance_milestone", milestone_id=milestone_id, target="ready",
                        request_id="ready", expected_revision=1, reason="scope approved"))["milestone"]
    initiated = await call(daemon, "chief", "v2_advance_milestone", milestone_id=milestone_id, target="planning",
                           request_id="planning", expected_revision=ready["revision"], reason="start", manager_id="manager")
    assert (await call(daemon, "manager", "v2_responsibility_queue"))["items"][0]["responsibility"] == initiated["planning"]
    p = await call(daemon, "manager", "v2_acknowledge_responsibility", **key(initiated["planning"], "ack-plan"))
    params = dict(**key(p, "execute"), expected_milestone_revision=initiated["milestone"]["revision"])
    await call(daemon, "manager", "v2_start_execution", 403, assignments=[assignment("alice"), assignment("outsider")], **params)
    assert daemon.service.task_store.list_tasks("p") == []
    assert not any(event.kind == "v2.task.created" for event in daemon.service.store.list_events())
    result = await call(daemon, "manager", "v2_start_execution", assignments=[assignment("alice"), assignment("bob")], **params)
    assert result["planning"]["state"] == "completed" and result["milestone"]["status"] == "executing"
    chief_context = await call(daemon, "chief", "v2_role_context", milestone_id=milestone_id, budget_bytes=1024)
    assert chief_context["role"] == "chief_engineer"
    assert milestone_id in chief_context["content"]
    assert len(chief_context["content"]) <= 1024
    assert any(ref["kind"] == "document" for ref in chief_context["references"])
    manager_context = await call(daemon, "manager", "v2_role_context", milestone_id=milestone_id)
    assert "configured worker principal" in manager_context["content"]
    worker_context = await call(daemon, "alice", "v2_role_context",
                                responsibility_id=result["assignments"][0]["responsibility_id"], budget_bytes=512)
    assert worker_context["task_id"] == result["assignments"][0]["task_id"]
    assert worker_context["critical_requirements"]
    assert len(worker_context["content"]) <= 512
    await call(daemon, "bob", "v2_role_context", 403,
               responsibility_id=result["assignments"][0]["responsibility_id"])
    return milestone_id, result["assignments"]


async def test_two_worker_workflow_restarts_and_concurrent_review(runtime):
    start, call, db, principals = runtime
    daemon = await start()
    milestone_id, (alice, bob) = await begin(
        daemon, call, required_deliverables=["fixtures"],
        verification_requirements=["run fixture regression suite"],
    )
    await call(daemon, "legacy-test", "task_create", 403, title="unscoped bypass", spec="none", repo_path="/tmp")
    await call(daemon, "legacy-test", "task_submit", 403, project_id=None, task_id=alice["task_id"])
    await call(daemon, "legacy-test", "task_cancel", 403, project_id=None, task_id=alice["task_id"])
    # Task submit takes only task_id; no caller-controlled actor can grant legacy authority.
    with pytest.raises(PermissionError):
        daemon.service.tasks.submit_attempt(alice["task_id"])
    await call(daemon, "alice", "v2_acknowledge_responsibility", 403, **key(bob, "steal"))
    await call(daemon, "alice", "v2_transfer_responsibility", 403, **key(alice, "move"), owner_id="bob", reason="no authority")
    await call(daemon, "outsider", "v2_responsibility_queue", 403)
    await call(daemon, "outsider", "v2_project_projection", 403)
    await call(daemon, "worker", "v2_project_projection", 401)
    await call(daemon, "alice", "v2_project_projection", 403)
    roadmap = await call(daemon, "owner", "v2_project_projection", section="roadmap")
    assert roadmap["active_milestone"]["milestone"]["milestone_id"] == milestone_id
    page = await call(daemon, "owner", "v2_project_projection", section="tasks", limit=1)
    page2 = await call(daemon, "owner", "v2_project_projection", section="tasks", limit=1, after=page["next_cursor"])
    assert {page["items"][0]["task"]["task_id"], page2["items"][0]["task"]["task_id"]} == {alice["task_id"], bob["task_id"]}
    assert page2["next_cursor"] is None
    assert (await call(daemon, "alice", "v2_responsibility_queue"))["items"][0]["task"]["task_id"] == alice["task_id"]
    assert await call(daemon, "manager", "v2_responsibility_queue") == {"items": [], "next_cursor": None}

    repo = db.parent / "repo"
    base = git(repo, "rev-parse", TARGET)

    async def submit(actor, item, suffix):
        acknowledged = await call(daemon, actor, "v2_acknowledge_responsibility", **key(item, f"ack-{suffix}"))
        git(repo, "switch", "-qc", suffix, base)
        artifact = commit_file(repo, f"{actor}.txt", suffix + "\n")
        args = dict(**key(acknowledged, f"submit-{suffix}"), artifact_ref=f"git:{artifact}", git_base=base, summary=suffix)
        result = await call(daemon, actor, "v2_submit_deliverable", **args)
        assert await call(daemon, actor, "v2_submit_deliverable", **args) == result
        return result

    a = await submit("alice", alice, "alice-one")
    b = await submit("bob", bob, "bob-one")
    tasks = (await call(daemon, "owner", "v2_project_projection", section="tasks"))["items"]
    assert {item["submissions"][0]["summary"] for item in tasks} == {"alice-one", "bob-one"}
    assert a["submission"]["revision"] == b["submission"]["revision"] == 1
    await call(daemon, "manager", "v2_accepted_deliverables", 409, milestone_id=milestone_id)
    page = await call(daemon, "manager", "v2_responsibility_queue", limit=1)
    other_page = await call(daemon, "manager", "v2_responsibility_queue", limit=1, after=page["next_cursor"])
    assert {page["items"][0]["submission"]["summary"], other_page["items"][0]["submission"]["summary"]} == {"alice-one", "bob-one"}
    assert other_page["next_cursor"] is None
    ra = await call(daemon, "manager", "v2_acknowledge_responsibility", **key(a["review"], "ack-ra"))
    rb = await call(daemon, "manager", "v2_acknowledge_responsibility", **key(b["review"], "ack-rb"))
    accept_a = dict(**key(ra, "accept-a"), submission_id=a["submission"]["submission_id"], verdict="accept", feedback="meets scope")
    await call(daemon, "alice", "v2_review_deliverable", 403, **accept_a)
    await call(daemon, "second", "v2_review_deliverable", 403, **accept_a)

    barrier = threading.Barrier(2)
    def race(index):
        store = JobStore(db)
        try:
            barrier.wait(timeout=5)
            args = {**accept_a, "request_id": f"concurrent-{index}"}
            return Organization(store, principals.values()).review_deliverable(
                principals["manager"], ReviewDeliverable(project_id="p", **args),
            )
        except OrganizationConflict as exc:
            return str(exc)
        finally:
            store.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        loop = asyncio.get_running_loop()
        cases = await asyncio.gather(*(loop.run_in_executor(pool, race, i) for i in range(2)))
    assert sum(isinstance(result, dict) for result in cases) == 1
    assert "stale responsibility revision" in cases
    correct_b = dict(**key(rb, "correct-b"), submission_id=b["submission"]["submission_id"], verdict="correct", feedback="Add a regression")
    # Fail after review insertion and audit but before correction handoff.
    conn = daemon.service.store.connection
    conn.execute("""CREATE TRIGGER fail_correction BEFORE INSERT ON engineering_responsibilities
                    WHEN NEW.kind = 'work' BEGIN SELECT RAISE(ABORT, 'fixture rollback'); END""")
    await call(daemon, "manager", "v2_review_deliverable", 500, **correct_b)
    assert conn.execute("SELECT count(*) FROM deliverable_decisions").fetchone()[0] == 1
    assert daemon.service.task_store.get_task(bob["task_id"]).state == TaskState.AWAITING_REVIEW
    assert (await call(daemon, "manager", "v2_responsibility_queue"))["items"][0]["responsibility"] == rb
    assert not any(e.payload.get("request_id") == "correct-b" for e in daemon.service.store.list_events())
    conn.execute("DROP TRIGGER fail_correction")
    correction = await call(daemon, "manager", "v2_review_deliverable", **correct_b)
    await daemon.stop()
    daemon = await start()
    assert await call(daemon, "manager", "v2_review_deliverable", **correct_b) == correction
    waiting = (await call(daemon, "bob", "v2_responsibility_queue"))["items"][0]
    assert waiting["feedback"]["feedback"] == "Add a regression"
    assert waiting["responsibility"] == correction["next_responsibility"]
    c = await submit("bob", waiting["responsibility"], "bob-two")
    assert c["submission"]["revision"] == 2
    assert c["submission"]["supersedes"] == b["submission"]["submission_id"]
    rc = await call(daemon, "manager", "v2_acknowledge_responsibility", **key(c["review"], "ack-rc"))
    grant = dict(task_id=bob["task_id"], submission_id=c["submission"]["submission_id"], reason="Regression follow-up")
    await call(daemon, "manager", "v2_grant_correction_revision", 403, request_id="unauthorized-grant", **grant)
    task = daemon.service.task_store.get_task(bob["task_id"])
    if task.metadata["max_deliverable_revisions"] == 2:
        extended = await call(daemon, "owner", "v2_grant_correction_revision", request_id="grant", **grant)
        assert extended["metadata"]["max_deliverable_revisions"] == 3
        assert await call(daemon, "owner", "v2_grant_correction_revision", request_id="grant", **grant) == extended
        await call(daemon, "owner", "v2_grant_correction_revision", 409, request_id="duplicate-grant", **grant)
    decision = dict(**key(rc, "accept-c"), verdict="accept", feedback="regression now covered")
    await call(daemon, "manager", "v2_review_deliverable", 409, submission_id=b["submission"]["submission_id"], **decision)
    last = await call(daemon, "manager", "v2_review_deliverable", submission_id=c["submission"]["submission_id"], **decision)
    assert last["next_responsibility"]["kind"] == "consolidation"
    await call(daemon, "second", "v2_accepted_deliverables", 403, milestone_id=milestone_id)
    output = await call(daemon, "manager", "v2_accepted_deliverables", milestone_id=milestone_id)
    assert {item["submission"]["submission_id"] for item in output["accepted"]} == {
        c["submission"]["submission_id"], a["submission"]["submission_id"],
    }
    assert output["cancelled_task_ids"] == []
    consolidation = last["next_responsibility"]
    consolidation = await call(daemon, "manager", "v2_acknowledge_responsibility",
                               **key(consolidation, "ack-consolidation"))
    accepted_submission_ids = [item["submission"]["submission_id"] for item in output["accepted"]]
    await call(daemon, "manager", "v2_consolidate_deliverables", 409,
               **key(consolidation, "missing-scope"), accepted_submission_ids=accepted_submission_ids,
               accepted_decision_ids=accepted_submission_ids, scope_coverage={})
    await call(daemon, "manager", "v2_consolidate_deliverables", 409,
               **key(consolidation, "duplicate-set"), accepted_submission_ids=accepted_submission_ids + [accepted_submission_ids[0]],
               accepted_decision_ids=accepted_submission_ids, scope_coverage={"fixtures": accepted_submission_ids})
    await call(daemon, "manager", "v2_consolidate_deliverables", 409,
               **key(consolidation, "foreign-set"), accepted_submission_ids=accepted_submission_ids + ["sub-foreign"],
               accepted_decision_ids=accepted_submission_ids + ["sub-foreign"],
               scope_coverage={"fixtures": accepted_submission_ids + ["sub-foreign"]})
    stale_submission_ids = [b["submission"]["submission_id"], a["submission"]["submission_id"]]
    await call(daemon, "manager", "v2_consolidate_deliverables", 409,
               **key(consolidation, "stale-set"), accepted_submission_ids=stale_submission_ids,
               accepted_decision_ids=stale_submission_ids, scope_coverage={"fixtures": stale_submission_ids})
    conn = daemon.service.store.connection
    conn.execute("""CREATE TRIGGER fail_consolidation_handoff BEFORE INSERT ON engineering_responsibilities
                    WHEN NEW.owner_role = 'chief_engineer' AND NEW.kind = 'consolidation'
                    BEGIN SELECT RAISE(ABORT, 'fixture consolidation rollback'); END""")
    await call(
        daemon, "manager", "v2_consolidate_deliverables", 500,
        **key(consolidation, "rollback-package"), accepted_submission_ids=accepted_submission_ids,
        accepted_decision_ids=accepted_submission_ids, scope_coverage={"fixtures": accepted_submission_ids},
    )
    assert conn.execute("SELECT count(*) FROM consolidated_packages").fetchone()[0] == 0
    assert daemon.service.task_store.get_milestone(milestone_id).status == "executing"
    assert (await call(daemon, "manager", "v2_responsibility_queue"))["items"][0]["responsibility"] == consolidation
    conn.execute("DROP TRIGGER fail_consolidation_handoff")
    committed = await call(
        daemon, "manager", "v2_consolidate_deliverables",
        **key(consolidation, "commit-package"), accepted_submission_ids=accepted_submission_ids,
        accepted_decision_ids=accepted_submission_ids, scope_coverage={"fixtures": accepted_submission_ids},
        known_limitations=["fixture verification only"],
        proposed_verification=["run fixture regression suite"],
    )
    assert committed["package"]["package_revision"] == 1
    assert set(committed["package"]["submission_ids"]) == {c["submission"]["submission_id"], a["submission"]["submission_id"]}
    assert committed["handoff"]["owner_id"] == "chief"
    assert committed["handoff"]["owner_role"] == "chief_engineer"
    assert committed["handoff"]["state"] == "assigned"
    assert committed["package"]["cancelled_task_ids"] == []
    package_read = await call(daemon, "chief", "v2_chief_review_package",
                              responsibility_id=committed["handoff"]["responsibility_id"],
                              expected_revision=committed["handoff"]["revision"])
    assert package_read["package"] == committed["package"]
    chief_review = await call(daemon, "chief", "v2_acknowledge_responsibility",
                              **key(committed["handoff"], "ack-chief-package"))
    await call(daemon, "chief", "v2_review_consolidation", 409,
               **key(chief_review, "stale-package"), package_id=committed["package"]["package_id"],
               package_revision=999,
               verdict="approve", feedback="stale package")
    assert committed == await call(
        daemon, "manager", "v2_consolidate_deliverables",
        **key(consolidation, "commit-package"), accepted_submission_ids=accepted_submission_ids,
        accepted_decision_ids=accepted_submission_ids, scope_coverage={"fixtures": accepted_submission_ids},
        known_limitations=["fixture verification only"],
        proposed_verification=["run fixture regression suite"],
    )
    assert chief_review["state"] == "acknowledged"
    conn.execute("""CREATE TRIGGER fail_chief_correction BEFORE INSERT ON engineering_responsibilities
                    WHEN NEW.owner_role = 'engineering_manager' AND NEW.kind = 'consolidation'
                    BEGIN SELECT RAISE(ABORT, 'fixture Chief correction rollback'); END""")
    await call(
        daemon, "chief", "v2_review_consolidation", 500,
        **key(chief_review, "rollback-correction"), package_id=committed["package"]["package_id"],
        package_revision=committed["package"]["package_revision"], verdict="correct",
        feedback="Bind each required scope item to an accepted submission",
    )
    assert conn.execute("SELECT count(*) FROM package_review_decisions").fetchone()[0] == 0
    assert daemon.service.task_store.get_milestone(milestone_id).status == "engineering_review"
    conn.execute("DROP TRIGGER fail_chief_correction")
    corrected = await call(
        daemon, "chief", "v2_review_consolidation",
        **key(chief_review, "correct-package"), package_id=committed["package"]["package_id"],
        package_revision=committed["package"]["package_revision"], verdict="correct",
        feedback="Bind each required scope item to an accepted submission",
    )
    assert corrected["milestone"]["status"] == "executing"
    manager_revision = corrected["next_responsibility"]
    manager_revision = await call(daemon, "manager", "v2_acknowledge_responsibility",
                                  **key(manager_revision, "ack-reconsolidation"))
    revised = await call(
        daemon, "manager", "v2_consolidate_deliverables",
        **key(manager_revision, "reconsolidate"), accepted_submission_ids=accepted_submission_ids,
        accepted_decision_ids=accepted_submission_ids, scope_coverage={"fixtures": accepted_submission_ids},
        known_limitations=["fixture verification only", "revised package"],
        proposed_verification=["run fixture regression suite"],
    )
    assert revised["package"]["package_revision"] == 2
    assert revised["package"]["package_id"] != committed["package"]["package_id"]
    assert daemon.service.store.connection.execute(
        "SELECT count(*) FROM consolidated_packages WHERE milestone_id = ?", (milestone_id,)
    ).fetchone()[0] == 2
    chief_revision = await call(daemon, "chief", "v2_acknowledge_responsibility",
                                **key(revised["handoff"], "ack-revised-package"))
    approved = await call(
        daemon, "chief", "v2_review_consolidation",
        **key(chief_revision, "approve-package"), package_id=revised["package"]["package_id"],
        package_revision=2, verdict="approve", feedback="package meets the revised review contract",
    )
    assert approved["decision"]["verdict"] == "approve"
    assert approved["milestone"]["status"] == "verification"
    assert approved == await call(
        daemon, "chief", "v2_review_consolidation",
        **key(chief_revision, "approve-package"), package_id=revised["package"]["package_id"],
        package_revision=2, verdict="approve", feedback="package meets the revised review contract",
    )
    store = daemon.service.store
    assert store.connection.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0
    assert store.connection.execute("SELECT count(*) FROM deliverable_submissions").fetchone()[0] == 3
    assert store.connection.execute("SELECT count(*) FROM deliverable_decisions").fetchone()[0] == 3
    with pytest.raises(sqlite3.IntegrityError, match="immutable"), store.connection:
        store.connection.execute("UPDATE deliverable_submissions SET summary = 'rewritten'")
    with pytest.raises(sqlite3.IntegrityError, match="immutable"), store.connection:
        store.connection.execute("DELETE FROM deliverable_decisions")
    with pytest.raises(sqlite3.IntegrityError, match="consolidated evidence is immutable"), store.connection:
        store.connection.execute("UPDATE consolidated_packages SET known_limitations = 'rewritten'")
    with pytest.raises(sqlite3.IntegrityError, match="consolidated evidence is immutable"), store.connection:
        store.connection.execute("DELETE FROM consolidated_packages")
    assert store.connection.execute("SELECT count(*) FROM package_review_decisions").fetchone()[0] == 2
    with pytest.raises(sqlite3.IntegrityError, match="consolidated evidence is immutable"), store.connection:
        store.connection.execute("UPDATE package_review_decisions SET feedback = 'rewritten'")
    assert len(store.list_events(kinds=["v2.deliverable.reviewed"])) == 3
    assert {t.state for t in daemon.service.task_store.list_tasks("p")} == {TaskState.AWAITING_INTEGRATION}
    request = dict(milestone_id=milestone_id, expected_revision=approved["milestone"]["revision"],
                   package_id=revised["package"]["package_id"], package_revision=2,
                   package_decision_id=approved["decision"]["decision_id"])
    await call(daemon, "chief", "v2_request_integration", 409, **(request | {
        "package_id": committed["package"]["package_id"], "package_revision": 1,
        "package_decision_id": corrected["decision"]["decision_id"],
    }), submission_id=a["submission"]["submission_id"], target_tip=base, request_id="corrected-package")
    await call(daemon, "chief", "v2_request_integration", 409, **request,
               submission_id=b["submission"]["submission_id"], target_tip=base, request_id="corrected-submission")
    prev_tip = base
    for worker, item, delivered in [("alice", alice, a), ("bob", bob, c)]:
        args = dict(**request, submission_id=delivered["submission"]["submission_id"], target_tip=prev_tip)
        await call(daemon, "other-chief", "v2_request_integration", 403, **args, request_id=f"other-{worker}")
        await call(daemon, "legacy-test", "task_integrate", 403, project_id=None, task_id=item["task_id"], decided_by="chief")
        intent = await call(daemon, "chief", "v2_request_integration", **args, request_id=f"intent-{worker}")
        assert intent["integration"]["status"] == "v2_requested"
        assert intent == await call(daemon, "chief", "v2_request_integration", **args, request_id=f"intent-{worker}")
        await call(daemon, "chief", "v2_request_integration", 409, **args, request_id=f"duplicate-{worker}")
        iid = intent["integration"]["integration_id"]
        await call(daemon, "manager", "v2_run_integration", 403, integration_id=iid)
        await call(daemon, "other-chief", "v2_run_integration", 403, integration_id=iid)
        result = await call(daemon, "chief", "v2_run_integration", integration_id=iid)
        merged = result["integration"]
        assert merged["status"] == "merged", result
        landed = git(repo, "rev-parse", TARGET)
        assert landed == result["observed_tip"] == result["observed_marker"] == merged["merged_commit"]
        assert git(repo, "rev-list", "--parents", "-1", landed).split() == [
            landed, prev_tip, delivered["submission"]["artifact_ref"][4:],
        ]
        assert merged["verification"]["merge_commit"] == landed
        assert merged["verification"]["landed_paths"] == [f"{worker}.txt"]
        assert merged["verification"]["exit_code"] == 0
        assert git(repo, "show", f"{TARGET}:{worker}.txt") == delivered["submission"]["summary"]
        assert daemon.service.task_store.get_task(item["task_id"]).state == TaskState.COMPLETED
        assert result == await call(daemon, "owner", "v2_integration_status", integration_id=iid)
        assert result == await call(daemon, "chief", "v2_run_integration", integration_id=iid)
        prev_tip = landed
    assert daemon.service.task_store.get_milestone(milestone_id).status == "verification"

    await call(
        daemon, "chief", "v2_verify_milestone", 409, milestone_id=milestone_id,
        expected_revision=daemon.service.task_store.get_milestone(milestone_id).revision,
        package_id=revised["package"]["package_id"], package_revision=2,
        package_decision_id=approved["decision"]["decision_id"], product_owner_id="owner",
        checks=[{"requirement": "run fixture regression suite", "source": "chief_reported",
                 "status": "passed", "revision": git(repo, "rev-parse", TARGET),
                 "command": "git diff --check HEAD"}], request_id="reported-only")
    evidence = await call(
        daemon, "chief", "v2_verify_milestone", milestone_id=milestone_id,
        expected_revision=daemon.service.task_store.get_milestone(milestone_id).revision,
        package_id=revised["package"]["package_id"], package_revision=2,
        package_decision_id=approved["decision"]["decision_id"], product_owner_id="owner",
        checks=[{"requirement": "run fixture regression suite", "status": "passed",
                 "revision": git(repo, "rev-parse", TARGET), "command": "git diff --check HEAD",
                 "result": "fixture suite passed"}],
        request_id="verify-milestone",
    )
    acceptance = evidence["responsibility"]
    assert evidence["milestone"]["status"] == "awaiting_operator_acceptance"
    projected = (await call(daemon, "owner", "v2_project_projection", section="evidence", milestone_id=milestone_id))["items"][0]
    assert projected["evidence"] == evidence["evidence"]
    assert projected["responsibility"] == acceptance
    await call(daemon, "chief", "v2_accept_milestone", 403, **key(acceptance, "not-owner"),
               evidence_id=evidence["evidence"]["evidence_id"],
               evidence_revision=evidence["evidence"]["evidence_revision"], verdict="accept", feedback="no")
    await call(daemon, "owner", "v2_accept_milestone", 409, **key(acceptance, "stale"),
               evidence_id=evidence["evidence"]["evidence_id"], evidence_revision=999,
               verdict="accept", feedback="stale")
    acceptance = await call(daemon, "owner", "v2_acknowledge_responsibility", **key(acceptance, "ack-accept"))
    assert daemon.service.store.connection.execute(
        "SELECT count(*) FROM milestone_verification_evidence").fetchone()[0] == 1
    await call(daemon, "owner", "v2_correct_milestone", 409, **key(acceptance, "correct-empty"),
               evidence_id=evidence["evidence"]["evidence_id"],
               evidence_revision=evidence["evidence"]["evidence_revision"],
               verdict="correct", feedback="missing task scope")
    await call(daemon, "owner", "v2_correct_milestone", 409, **key(acceptance, "correct-foreign"),
               evidence_id=evidence["evidence"]["evidence_id"],
               evidence_revision=evidence["evidence"]["evidence_revision"],
               verdict="correct", feedback="foreign task scope", reopen_task_ids=["task-foreign"])
    subprocess.run(["git", "-C", str(repo), "update-ref", TARGET, base], check=True)
    await call(daemon, "owner", "v2_accept_milestone", 409, **key(acceptance, "stale-target"),
               evidence_id=evidence["evidence"]["evidence_id"],
               evidence_revision=evidence["evidence"]["evidence_revision"],
               verdict="accept", feedback="target moved")
    subprocess.run(["git", "-C", str(repo), "update-ref", TARGET, git(repo, "rev-parse", "HEAD")], check=True)
    # Restore the exact evidence target, which is the last integrated tip.
    subprocess.run(["git", "-C", str(repo), "update-ref", TARGET, evidence["evidence"]["target_tip"]], check=True)
    accepted = await call(daemon, "owner", "v2_accept_milestone", **key(acceptance, "accept-milestone"),
                          evidence_id=evidence["evidence"]["evidence_id"],
                          evidence_revision=evidence["evidence"]["evidence_revision"],
                          verdict="accept", feedback="manual acceptance complete")
    assert accepted["milestone"]["status"] == "accepted"
    assert accepted == await call(
        daemon, "owner", "v2_accept_milestone", **key(acceptance, "accept-milestone"),
        evidence_id=evidence["evidence"]["evidence_id"],
        evidence_revision=evidence["evidence"]["evidence_revision"],
        verdict="accept", feedback="manual acceptance complete")
    dependent = await call(
        daemon, "chief", "v2_create_milestone", request_id="dependent-create", title="Dependent",
        objective="Use the accepted fixture milestone", scope=["follow-up"], depends_on=[milestone_id])
    ready_dependent = await call(
        daemon, "chief", "v2_advance_milestone", request_id="dependent-ready",
        milestone_id=dependent["milestone"]["milestone_id"], expected_revision=1,
        target="ready", reason="dependency is accepted")
    started_dependent = await call(
        daemon, "chief", "v2_advance_milestone", request_id="dependent-planning",
        milestone_id=dependent["milestone"]["milestone_id"], expected_revision=ready_dependent["milestone"]["revision"],
        target="planning", manager_id="manager", reason="dependency gate passed")
    assert started_dependent["milestone"]["status"] == "planning"
    related_event = daemon.service.store.list_events(project_id="p")[-1].id
    communication = await call(
        daemon, "chief", "v2_send_communication", request_id="comm-1", recipient_id="manager",
        communication_type="assignment", content="The dependent milestone is ready for planning.",
        related_event_id=related_event, idempotency_key="outbox-1",
        milestone_id=dependent["milestone"]["milestone_id"])
    assert communication["delivery_state"] == "pending"
    assert communication == await call(
        daemon, "chief", "v2_send_communication", request_id="comm-1", recipient_id="manager",
        communication_type="assignment", content="The dependent milestone is ready for planning.",
        related_event_id=related_event, idempotency_key="outbox-1",
        milestone_id=dependent["milestone"]["milestone_id"])
    await call(daemon, "alice", "v2_deliver_communication", 403,
               request_id="deliver-unauthorized", communication_id=communication["communication_id"], outcome="delivered")
    unknown = await call(daemon, "operator", "v2_deliver_communication",
                         request_id="deliver-unknown", communication_id=communication["communication_id"], outcome="unknown", error="transport lost")
    assert unknown["delivery_state"] == "unknown"
    await call(daemon, "manager", "v2_acknowledge_communication", 409,
               request_id="ack-before-delivery", communication_id=communication["communication_id"])
    delivered = await call(daemon, "operator", "v2_deliver_communication",
                           request_id="deliver-success", communication_id=communication["communication_id"], outcome="delivered")
    assert delivered["delivery_state"] == "delivered"
    acknowledged = await call(daemon, "manager", "v2_acknowledge_communication",
                              request_id="ack-communication", communication_id=communication["communication_id"])
    assert acknowledged["receipt_acknowledged_by"] == "manager"
    assert (await call(daemon, "manager", "v2_communication_list"))["communications"][0]["communication_id"] == communication["communication_id"]
    projected = (await call(daemon, "owner", "v2_project_projection", section="communications"))["items"][0]
    assert projected["content"] == "The dependent milestone is ready for planning."
    assert projected["delivery_state"] == "delivered"
    assert projected["receipt_acknowledged_by"] == "manager"


async def approved_intent(runtime, case, *, command="git diff --check HEAD^ HEAD", autonomous=None):
    start, call, db, _ = runtime
    daemon = await start()
    repo = db.parent / "repo"
    milestone_id, (alice, bob) = await begin(daemon, call)
    await call(daemon, "chief", "v2_configure_integration", 403, request_id="config-no", target_branch=TARGET,
               verification_command=command)
    await call(daemon, "operator", "v2_configure_integration", request_id="config-yes", target_branch=TARGET,
               verification_command=command, autonomous_integration=autonomous)
    await call(daemon, "chief", "v2_cancel_responsibility", **key(bob, "cancel-bob"), reason="fixture single task")
    base = git(repo, "rev-parse", TARGET)
    if case == "foreign":
        foreign = db.parent / "foreign"
        git(repo, "clone", "-q", "--no-hardlinks", str(repo), str(foreign))
        git(foreign, "config", "user.name", "Fixture")
        git(foreign, "config", "user.email", "fixture@example.invalid")
        oid = commit_file(foreign, "alice.txt", "foreign\n")
    elif case == "missing":
        oid = "0" * 40
    elif case == "blob":
        oid = git(repo, "rev-parse", "HEAD:README")
    elif case == "digest":
        oid = None
    else:
        oid = commit_file(repo, "unapproved.txt" if case == "scope" else "alice.txt", "approved\n")
    target = base
    if case == "conflict":
        git(repo, "switch", "-qc", "independent", base)
        target = commit_file(repo, "alice.txt", "conflicting\n")
        git(repo, "update-ref", TARGET, target, base)
    work = await call(daemon, "alice", "v2_acknowledge_responsibility", **key(alice, "ack-work"))
    artifact = {"artifact_ref": f"git:{oid}", "git_base": oid if case == "wrong-base" else base} if oid else {
        "artifact_ref": "sha256:" + "a" * 64,
    }
    delivered = await call(daemon, "alice", "v2_submit_deliverable", **key(work, "submit"), **artifact, summary="fixture")
    sub = delivered["submission"]["submission_id"]
    review = await call(daemon, "manager", "v2_acknowledge_responsibility", **key(delivered["review"], "ack-review"))
    accepted = await call(daemon, "manager", "v2_review_deliverable", **key(review, "accept"), submission_id=sub,
                          verdict="accept", feedback="fixture review")
    manager = await call(daemon, "manager", "v2_acknowledge_responsibility", **key(accepted["next_responsibility"], "ack-package"))
    package = await call(daemon, "manager", "v2_consolidate_deliverables", **key(manager, "package"),
                         accepted_submission_ids=[sub], accepted_decision_ids=[sub], scope_coverage={"fixtures": [sub]})
    chief = await call(daemon, "chief", "v2_acknowledge_responsibility", **key(package["handoff"], "ack-chief"))
    package_ref = {k: package["package"][k] for k in ("package_id", "package_revision")}
    approved = await call(daemon, "chief", "v2_review_consolidation", **key(chief, "approve"), **package_ref,
                          verdict="approve", feedback="fixture approval")
    args = dict(**package_ref, milestone_id=milestone_id, expected_revision=approved["milestone"]["revision"],
                package_decision_id=approved["decision"]["decision_id"], submission_id=sub, target_tip=target)
    if autonomous:
        for _ in range(80):
            records = daemon.service.task_store.list_integrations()
            if records and records[0].status == "verification_failed":
                break
            await asyncio.sleep(.025)
        assert records and records[0].status == "verification_failed"
        intent = await call(daemon, "chief", "v2_integration_status", integration_id=records[0].integration_id)
    else:
        intent = await call(daemon, "chief", "v2_request_integration", 409 if case == "digest" else 200,
                            **args, request_id="intent")
    return daemon, repo, target, args, intent, alice["task_id"]


@pytest.mark.parametrize("case,status,failure", [
    ("missing", "failed", "artifact"), ("foreign", "failed", "artifact"), ("blob", "failed", "artifact"),
    ("wrong-base", "failed", "artifact"), ("scope", "failed", "file_scope"),
    ("conflict", "conflict", "conflict"), ("verify", "verification_failed", "verification"),
    ("dirty-verifier", "verification_failed", "verification"), ("checked-out", "failed", "target_checked_out"),
    ("swapped-repo", "failed", "precheck"),
])
async def test_verified_integration_refuses_invalid_git(runtime, case, status, failure):
    _, call, _, _ = runtime
    commands = {"verify": "git ls-files --error-unmatch missing.txt",
                "dirty-verifier": "sh -c 'printf changed > alice.txt'"}
    daemon, repo, target, _, intent, task = await approved_intent(
        runtime, case, command=commands.get(case, "git diff --check HEAD^ HEAD"),
    )
    if case == "checked-out":
        git(repo, "switch", "-q", "delivery")
    if case == "swapped-repo":
        old = repo.with_name("old-repo")
        repo.rename(old)
        git(old, "clone", "-q", "--no-hardlinks", str(old), str(repo))
        git(repo, "branch", "delivery", target)
    iid = intent["integration"]["integration_id"]
    result = await call(daemon, "chief", "v2_run_integration", integration_id=iid)
    assert result["integration"]["status"] == status, result
    assert result["integration"]["failure_class"] == failure
    assert git(repo, "rev-parse", TARGET) == target
    assert not git(repo, "for-each-ref", "refs/agent-bridge/verified")
    assert daemon.service.task_store.get_task(task).state == TaskState.AWAITING_INTEGRATION


async def test_digest_is_not_an_integrable_artifact(runtime):
    daemon, repo, target, _, _, _ = await approved_intent(runtime, "digest")
    assert git(repo, "rev-parse", TARGET) == target
    assert daemon.service.task_store.list_integrations() == []


async def test_operator_referral_preserves_both_assignments_and_is_idempotent(runtime):
    start, call, _, _ = runtime
    daemon = await start()
    _, (work, _) = await begin(daemon, call)
    payload = {**key(work, "owner-referral"), "intent": "escalation", "instructions": "Clarify the output contract."}
    await call(daemon, "alice", "v2_refer_responsibility", 403, **payload)
    await call(daemon, "owner", "v2_refer_responsibility", 403, project_id="q", **payload)
    before = await call(daemon, "owner", "v2_project_projection", section="tasks")
    result = await call(daemon, "owner", "v2_refer_responsibility", **payload)
    assert result["recipient_id"] == "manager" and result["content"] == payload["instructions"]
    assert result == await call(daemon, "owner", "v2_refer_responsibility", **payload)
    await call(daemon, "owner", "v2_refer_responsibility", 409, **(payload | {"instructions": "Different"}))
    assert before == await call(daemon, "owner", "v2_project_projection", section="tasks")


async def test_failed_delivery_waits_for_owner_and_reuses_approved_intent(runtime, monkeypatch):
    _, call, _, _ = runtime
    def fail_once(*args, **kwargs):
        return {"status": "failed", "exit_code": 1, "output_tail": "controlled failure"}

    with monkeypatch.context() as patch:
        patch.setattr(VerifiedGit, "verify", fail_once)
        daemon, repo, target, args, intent, task_id = await approved_intent(runtime, "owner-delivery-retry", autonomous=True)
        iid = intent["integration"]["integration_id"]
        handoffs = daemon.service.handoffs
        approval = next(e for e in daemon.service.store.list_events() if e.kind == "v2.package.reviewed")
        await handoffs.reconcile()
    failed = await call(daemon, "chief", "v2_integration_status", integration_id=iid)
    assert failed["integration"]["status"] == "verification_failed"
    assert git(repo, "rev-parse", TARGET) == target
    await handoffs._deliver_event(approval)
    assert git(repo, "rev-parse", TARGET) == target
    projection = await call(daemon, "owner", "v2_project_projection", section="roadmap")
    failure = projection["active_milestone"]["delivery_failure"]
    assert failure["retry_available"]
    payload = dict(milestone_id=args["milestone_id"], expected_revision=args["expected_revision"],
                   failure_event_id=failure["failure_event_id"], reason="Transient fixture verifier failure")
    await call(daemon, "chief", "v2_retry_delivery", 403, request_id="unauthorized", **payload)
    receipt = await call(daemon, "owner", "v2_retry_delivery", request_id="retry-exact-package", **payload)
    assert receipt == await call(daemon, "owner", "v2_retry_delivery", request_id="retry-exact-package", **payload)
    await call(daemon, "owner", "v2_retry_delivery", 409, request_id="duplicate-delivery", **payload)
    for _ in range(80):
        state = await call(daemon, "owner", "v2_project_projection", section="roadmap")
        if daemon.service.task_store.get_task(task_id).state == TaskState.COMPLETED:
            break
        await asyncio.sleep(.025)
    assert state["active_milestone"]["milestone"]["status"] in {"verification", "awaiting_operator_acceptance"}, state
    assert daemon.service.task_store.get_task(task_id).state == TaskState.COMPLETED
    assert [x.integration_id for x in daemon.service.task_store.list_integrations()] == [iid]


@pytest.mark.parametrize("crash", ["before-checkpoint", "before-landing", "after-landing", "ambiguous-return"])
async def test_verified_integration_restart(runtime, monkeypatch, crash):
    start, call, _, _ = runtime
    daemon, repo, target, args, intent, task = await approved_intent(runtime, crash)
    iid = intent["integration"]["integration_id"]
    original_land = VerifiedGit.land

    def interrupted(*args, **kwargs):
        if crash in {"after-landing", "ambiguous-return"}:
            assert original_land(*args, **kwargs).returncode == 0
        if crash == "ambiguous-return":
            raise IntegrationPrecheckError("reply lost after update-ref", "infrastructure")
        raise RuntimeError("fixture interruption")

    with monkeypatch.context() as patch:
        patch.setattr(VerifiedGit, "verify" if crash == "before-checkpoint" else "land", interrupted)
        await call(daemon, "chief", "v2_run_integration", 200 if crash == "ambiguous-return" else 500, integration_id=iid)
    checkpoint = await call(daemon, "chief", "v2_integration_status", integration_id=iid)
    assert checkpoint["integration"]["status"] == {
        "before-checkpoint": "v2_requested", "before-landing": "v2_landing",
        "after-landing": "v2_landing", "ambiguous-return": "merged",
    }[crash]
    if crash != "ambiguous-return":
        assert daemon.service.task_store.get_task(task).state == TaskState.AWAITING_INTEGRATION
    await daemon.stop()
    daemon = await start()
    if crash != "before-checkpoint":
        def unexpected_landing(*args, **kwargs):
            pytest.fail("recovery attempted a second landing")
        monkeypatch.setattr(VerifiedGit, "land", unexpected_landing)
    if crash == "after-landing":
        # Show that recovery proves the exact candidate, not the latest tip.
        git(repo, "switch", "-qc", "after-land", TARGET)
        advanced = commit_file(repo, "other.txt", "independent advance\n")
        git(repo, "update-ref", TARGET, advanced, checkpoint["candidate_commit"])
        await call(daemon, "owner", "v2_set_suspension", request_id="suspend-recovery", suspended=True,
                   expected_revision=0, reason="recover read-only during suspension")
    result = await call(daemon, "chief", "v2_run_integration", integration_id=iid)
    if crash == "before-landing":
        assert result["integration"]["status"] == "v2_unknown"
        assert result["observed_tip"] == target == git(repo, "rev-parse", TARGET)
        assert result["observed_marker"] is None
        await call(daemon, "chief", "v2_request_integration", 409, **args, request_id="still-unknown")
        abandoned = await call(daemon, "chief", "v2_run_integration", integration_id=iid, abandon_unobserved=True)
        assert abandoned["integration"]["failure_class"] == "abandoned_unobserved"
        assert daemon.service.task_store.get_task(task).state == TaskState.AWAITING_INTEGRATION
        await call(daemon, "chief", "v2_request_integration", **args, request_id="fresh-explicit-intent")
    else:
        assert result["integration"]["status"] == "merged"
        assert result["observed_marker"] == result["integration"]["merged_commit"]
        assert result["observed_tip"] == git(repo, "rev-parse", TARGET)
        if crash == "after-landing":
            assert result["integration"]["merged_commit"] == checkpoint["candidate_commit"] != advanced
        assert daemon.service.task_store.get_task(task).state == TaskState.COMPLETED


async def test_verified_landing_cas_and_suspension(runtime, monkeypatch):
    _, call, _, _ = runtime
    daemon, repo, target, args, intent, task = await approved_intent(runtime, "race")
    iid = intent["integration"]["integration_id"]
    await call(daemon, "owner", "v2_set_suspension", request_id="hold", suspended=True, expected_revision=0, reason="hold")
    await call(daemon, "chief", "v2_run_integration", 409, integration_id=iid)
    await call(daemon, "owner", "v2_set_suspension", request_id="resume", suspended=False, expected_revision=1, reason="resume")
    git(repo, "switch", "-qc", "race", target)
    advanced = commit_file(repo, "other.txt", "racing change\n")
    original_land = VerifiedGit.land

    def competing_update(self, *args, **kwargs):
        git(repo, "update-ref", TARGET, advanced, target)
        assert original_land(self, *args, **kwargs).returncode != 0
        raise IntegrationPrecheckError("ambiguous return", "infrastructure")

    monkeypatch.setattr(VerifiedGit, "land", competing_update)
    result = await call(daemon, "chief", "v2_run_integration", integration_id=iid)
    assert result["integration"]["status"] == "v2_unknown"
    assert result["observed_tip"] == git(repo, "rev-parse", TARGET) == advanced
    assert result["observed_marker"] is None
    assert daemon.service.task_store.get_task(task).state == TaskState.AWAITING_INTEGRATION
    await call(daemon, "chief", "v2_request_integration", 409, **(args | {"target_tip": advanced}), request_id="blocked-new")


@pytest.mark.parametrize("after_update", [False, True])
async def test_reconcile_after_executor_process_exit(runtime, after_update):
    start, call, db, _ = runtime
    daemon, repo, target, _, intent, task = await approved_intent(runtime, "process-exit")
    iid = intent["integration"]["integration_id"]
    await daemon.stop()
    script = """
import os
import sys
from agent_bridge.organization import Organization, RunIntegration
from agent_bridge.runtime.identity import EngineeringPrincipal
from agent_bridge.storage import JobStore
from agent_bridge.verified_git import VerifiedGit

original = VerifiedGit.land
def exit_mid_landing(self, *args):
    if sys.argv[3] == 'True':
        assert original(self, *args).returncode == 0
    os._exit(91)
VerifiedGit.land = exit_mid_landing
p = EngineeringPrincipal('chief', 'chief_engineer', frozenset({'p'}))
Organization(JobStore(sys.argv[1]), [p]).run_integration(p, RunIntegration(project_id='p', integration_id=sys.argv[2]))
"""
    child = subprocess.run([sys.executable, "-c", script, str(db), iid, str(after_update)], timeout=20, capture_output=True)
    assert child.returncode == 91, child.stderr.decode()
    daemon = await start()
    status = await call(daemon, "chief", "v2_integration_status", integration_id=iid)
    assert status["integration"]["status"] == "v2_landing"
    assert daemon.service.task_store.get_task(task).state == TaskState.AWAITING_INTEGRATION
    assert git(repo, "rev-parse", TARGET) == (status["candidate_commit"] if after_update else target)
    result = await call(daemon, "chief", "v2_run_integration", integration_id=iid)
    assert result["integration"]["status"] == ("merged" if after_update else "v2_unknown")
    assert daemon.service.task_store.get_task(task).state == (
        TaskState.COMPLETED if after_update else TaskState.AWAITING_INTEGRATION
    )
    # A hard stop leaves only a detached worktree. Clean this fixture's entry
    # without pruning any worktrees outside its disposable repository.
    for entry in git(repo, "worktree", "list", "--porcelain").split("\n\n"):
        lines = entry.splitlines()
        if "detached" in lines:
            staging = lines[0].removeprefix("worktree ")
            git(repo, "worktree", "remove", "--force", staging)
            from pathlib import Path
            Path(staging).parent.rmdir()


async def test_consolidation_rejects_all_cancelled_fixture(runtime):
    start, call, _, _ = runtime
    daemon = await start()
    _, (alice, bob) = await begin(daemon, call)
    await call(daemon, "chief", "v2_cancel_responsibility", **key(alice, "cancel-alice"), reason="scope removed")
    cancelled = await call(daemon, "chief", "v2_cancel_responsibility", **key(bob, "cancel-bob"), reason="scope removed")
    queue = await call(daemon, "manager", "v2_responsibility_queue")
    assert len(queue["items"]) == 1
    consolidation = await call(daemon, "manager", "v2_acknowledge_responsibility",
                               **key(queue["items"][0]["responsibility"], "ack-empty"))
    await call(daemon, "manager", "v2_consolidate_deliverables", 409,
               **key(consolidation, "commit-empty"), accepted_submission_ids=["missing"],
               accepted_decision_ids=["missing"], scope_coverage={"fixtures": ["missing"]})
    assert cancelled["state"] == "cancelled"


async def test_transfer_cancellation_and_direct_store_bypasses(runtime):
    start, call, _, _ = runtime
    daemon = await start()
    milestone_id, (alice, bob) = await begin(daemon, call)
    store = daemon.service.task_store
    task_id = alice["task_id"]
    with pytest.raises(PermissionError):
        store.set_task_state(task_id, TaskState.COMPLETED)
    with pytest.raises(PermissionError):
        store.insert_review(Review(review_id="forged", task_id=task_id, reviewer="manager", verdict="approve"))
    with pytest.raises(PermissionError):
        store.insert_integration(Integration(integration_id="forged", task_id=task_id, status="merged", decided_by="manager"))
    with pytest.raises(PermissionError):
        store.insert_task(Task(task_id="forged", project_id="p", milestone_id=milestone_id, title="x", spec="x", repo_path="/tmp"))
    with pytest.raises(PermissionError):
        daemon.service.store.set_task_id("unknown", task_id)
    with pytest.raises(PermissionError):
        store.add_dependency(task_id, bob["task_id"])
    a = await call(daemon, "alice", "v2_acknowledge_responsibility", **key(alice, "ack"))
    move = dict(**key(a, "transfer"), reason="handoff")
    await call(daemon, "chief", "v2_transfer_responsibility", 403, owner_id="outsider", **move)
    replacement = await call(daemon, "chief", "v2_transfer_responsibility", owner_id="bob", **move)
    assert replacement["owner_id"] == "bob" and replacement["state"] == "assigned"
    assert store.get_task(task_id).state == TaskState.READY
    await call(daemon, "alice", "v2_submit_deliverable", 403, **key(a, "former-owner"), artifact_ref="sha256:" + "0" * 64, summary="no")
    await call(daemon, "owner", "v2_set_suspension", request_id="suspend", suspended=True, expected_revision=0, reason="pause")
    await call(daemon, "bob", "v2_acknowledge_responsibility", 409, **key(replacement, "ack-suspended"))
    await call(daemon, "owner", "v2_set_suspension", request_id="resume", suspended=False, expected_revision=1, reason="resume")
    cancelled = await call(daemon, "chief", "v2_cancel_responsibility", **key(replacement, "cancel"), reason="scope cut")
    assert cancelled["state"] == "cancelled" and store.get_task(task_id).state == TaskState.CANCELLED
    assert (await call(daemon, "bob", "v2_responsibility_queue"))["items"][0]["responsibility"] == bob
    changes = daemon.service.store.list_events(kinds=["v2.responsibility.changed"])
    assert any(e.payload.get("previous_owner") == "alice" and e.payload.get("owner_id") == "bob" for e in changes)
