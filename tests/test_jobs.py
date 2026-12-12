import pytest

from agent_bridge.jobs import JobManager, JobNotFoundError
from agent_bridge.models import JobResult, JobState
from agent_bridge.storage import InvalidTransitionError


def test_create_job_assigns_id_and_logs(manager):
    job = manager.create_job("task", "/repo")
    assert job.job_id.startswith("job-")
    assert job.state is JobState.QUEUED
    logs = manager.get_logs(job.job_id)
    assert len(logs) == 1
    assert "created" in logs[0].message


def test_create_job_with_worker_records_hint(manager):
    job = manager.create_job("task", "/repo", worker_id="w1")
    assert job.worker_id == "w1"


def test_get_unknown_job_raises(manager):
    with pytest.raises(JobNotFoundError) as exc_info:
        manager.get_job("nope")
    assert exc_info.value.job_id == "nope"


def test_list_jobs(manager):
    manager.create_job("a", "/r")
    manager.create_job("b", "/r")
    assert len(manager.list_jobs()) == 2


def test_assign_and_run_flow(manager):
    job = manager.create_job("t", "/r")
    job = manager.assign_worker(job.job_id, "w1")
    assert job.state is JobState.ASSIGNED
    assert job.worker_id == "w1"
    job = manager.mark_running(job.job_id)
    assert job.state is JobState.RUNNING
    assert job.started_at is not None


def test_complete_job_with_dict(manager):
    job = manager.create_job("t", "/r")
    manager.assign_worker(job.job_id, "w1")
    manager.mark_running(job.job_id)
    done = manager.complete_job(job.job_id, {"summary": "ok"})
    assert done.state is JobState.COMPLETED
    assert done.result["summary"] == "ok"
    assert done.completed_at is not None


def test_complete_job_with_model(manager):
    job = manager.create_job("t", "/r")
    manager.assign_worker(job.job_id, "w1")
    manager.mark_running(job.job_id)
    done = manager.complete_job(job.job_id, JobResult(summary="ok", log_ref="db:x"))
    assert done.result["summary"] == "ok"


def test_fail_job(manager):
    job = manager.create_job("t", "/r")
    failed = manager.fail_job(job.job_id, "boom")
    assert failed.state is JobState.FAILED
    assert failed.error == "boom"


def test_complete_from_queued_is_invalid(manager):
    job = manager.create_job("t", "/r")
    with pytest.raises(InvalidTransitionError):
        manager.complete_job(job.job_id, {"summary": "x"})


def test_request_cancel_running(manager):
    job = manager.create_job("t", "/r")
    manager.assign_worker(job.job_id, "w1")
    manager.mark_running(job.job_id)
    accepted, updated = manager.request_cancel(job.job_id)
    assert accepted is True
    assert updated.state is JobState.CANCEL_REQUESTED


def test_request_cancel_queued_is_immediate(manager):
    job = manager.create_job("t", "/r")
    accepted, updated = manager.request_cancel(job.job_id)
    assert accepted is True
    assert updated.state is JobState.CANCELLED


def test_request_cancel_terminal_is_noop(manager):
    job = manager.create_job("t", "/r")
    manager.fail_job(job.job_id, "x")
    accepted, updated = manager.request_cancel(job.job_id)
    assert accepted is False
    assert updated.state is JobState.FAILED


def test_confirm_cancel(manager):
    job = manager.create_job("t", "/r")
    manager.assign_worker(job.job_id, "w1")
    manager.mark_running(job.job_id)
    manager.request_cancel(job.job_id)
    cancelled = manager.confirm_cancel(job.job_id)
    assert cancelled.state is JobState.CANCELLED


def test_recover_interrupted(manager):
    running = manager.create_job("t", "/r")
    manager.assign_worker(running.job_id, "w1")
    manager.mark_running(running.job_id)
    assigned = manager.create_job("t2", "/r")
    manager.assign_worker(assigned.job_id, "w1")

    counts = manager.recover_interrupted()
    assert counts == {"requeued": 1, "failed": 1}
    assert manager.get_job(running.job_id).state is JobState.FAILED
    assert manager.get_job(assigned.job_id).state is JobState.QUEUED


def test_update_status(manager):
    job = manager.create_job("t", "/r")
    manager.update_status(job.job_id, "hello")
    assert manager.get_job(job.job_id).status_message == "hello"


def test_get_logs_requires_existing_job(manager):
    with pytest.raises(JobNotFoundError):
        manager.get_logs("nope")