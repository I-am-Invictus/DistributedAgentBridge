"""Deterministic vertical workflow through the daemon's real HTTP boundary."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import sqlite3
import subprocess
import threading

import httpx2
import pytest

from agent_bridge.models import Integration, Project, Review, Task, TaskState
from agent_bridge.organization import Organization, OrganizationConflict, ReviewDeliverable
from agent_bridge.runtime.daemon import RuntimeDaemon
from agent_bridge.runtime.identity import EngineeringPrincipal
from agent_bridge.storage import JobStore
from agent_bridge.taskstore import TaskStore


def key(item, request_id):
    return {"responsibility_id": item["responsibility_id"], "expected_revision": item["revision"], "request_id": request_id}


@pytest.fixture
async def runtime(tmp_path):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    config = tmp_path / "workers.yaml"
    config.write_text("workers: []\n")
    db = tmp_path / "runtime.db"
    store = JobStore(db)
    TaskStore(store).insert_project(Project(project_id="p", name="isolated", repo_path=str(repo)))
    TaskStore(store).insert_project(Project(project_id="q", name="other", repo_path=str(repo)))
    store.close()
    roles = {"chief": "chief_engineer", "manager": "engineering_manager", "second": "engineering_manager",
             "alice": "worker", "bob": "worker", "outsider": "worker", "owner": "product_owner"}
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
    return milestone_id, result["assignments"]


async def test_two_worker_workflow_restarts_and_concurrent_review(runtime):
    start, call, db, principals = runtime
    daemon = await start()
    milestone_id, (alice, bob) = await begin(daemon, call, required_deliverables=["fixtures"])
    await call(daemon, "legacy-test", "task_create", 403, title="unscoped bypass", spec="none", repo_path="/tmp")
    await call(daemon, "legacy-test", "task_submit", 403, project_id=None, task_id=alice["task_id"])
    await call(daemon, "legacy-test", "task_cancel", 403, project_id=None, task_id=alice["task_id"])
    # Task submit takes only task_id; no caller-controlled actor can grant legacy authority.
    with pytest.raises(PermissionError):
        daemon.service.tasks.submit_attempt(alice["task_id"])
    await call(daemon, "alice", "v2_acknowledge_responsibility", 403, **key(bob, "steal"))
    await call(daemon, "alice", "v2_transfer_responsibility", 403, **key(alice, "move"), owner_id="bob", reason="no authority")
    await call(daemon, "outsider", "v2_responsibility_queue", 403)
    assert (await call(daemon, "alice", "v2_responsibility_queue"))["items"][0]["task"]["task_id"] == alice["task_id"]
    assert await call(daemon, "manager", "v2_responsibility_queue") == {"items": [], "next_cursor": None}

    async def submit(actor, item, suffix):
        acknowledged = await call(daemon, actor, "v2_acknowledge_responsibility", **key(item, f"ack-{suffix}"))
        artifact = hashlib.sha256(suffix.encode()).hexdigest()
        args = dict(**key(acknowledged, f"submit-{suffix}"), artifact_ref=f"sha256:{artifact}", summary=suffix)
        result = await call(daemon, actor, "v2_submit_deliverable", **args)
        assert await call(daemon, actor, "v2_submit_deliverable", **args) == result
        return result

    a = await submit("alice", alice, "alice-one")
    b = await submit("bob", bob, "bob-one")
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
        known_limitations=["fixture artifact provenance is not checked"],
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
        known_limitations=["fixture artifact provenance is not checked"],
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
        known_limitations=["fixture artifact provenance is not checked", "revised package"],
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
    assert daemon.service.task_store.get_milestone(milestone_id).status == "verification"
    assert {t.state for t in daemon.service.task_store.list_tasks("p")} == {TaskState.AWAITING_INTEGRATION}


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
