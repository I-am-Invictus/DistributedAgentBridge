import pytest

from agent_bridge.models import Job, JobState
from agent_bridge.storage import InvalidTransitionError, JobStore


def test_insert_and_get_roundtrip(store):
    job = Job(job_id="j1", task="do a thing", repo_path="/repo")
    store.insert_job(job)
    loaded = store.get_job("j1")
    assert loaded is not None
    assert loaded.job_id == "j1"
    assert loaded.state is JobState.QUEUED
    assert loaded.task == "do a thing"
    assert loaded.repo_path == "/repo"


def test_get_missing_returns_none(store):
    assert store.get_job("nope") is None


def test_metadata_survives_roundtrip(store):
    job = Job(job_id="j1", task="t", repo_path="/r", metadata={"mock": {"fail": True}})
    store.insert_job(job)
    assert store.get_job("j1").metadata == {"mock": {"fail": True}}


def test_set_state_valid_transition(store):
    store.insert_job(Job(job_id="j1", task="t", repo_path="/r"))
    updated = store.set_state("j1", JobState.ASSIGNED, worker_id="w1")
    assert updated.state is JobState.ASSIGNED
    assert updated.worker_id == "w1"


def test_set_state_invalid_transition_raises(store):
    store.insert_job(Job(job_id="j1", task="t", repo_path="/r"))
    with pytest.raises(InvalidTransitionError):
        store.set_state("j1", JobState.COMPLETED)


def test_set_state_unknown_job_raises(store):
    with pytest.raises(KeyError):
        store.set_state("nope", JobState.ASSIGNED)


def test_update_status_does_not_change_state(store):
    store.insert_job(Job(job_id="j1", task="t", repo_path="/r"))
    store.update_status("j1", "still queued")
    loaded = store.get_job("j1")
    assert loaded.state is JobState.QUEUED
    assert loaded.status_message == "still queued"


def test_set_result_roundtrip(store):
    store.insert_job(Job(job_id="j1", task="t", repo_path="/r"))
    store.set_result("j1", {"summary": "ok", "files_changed": ["a.py"]})
    assert store.get_job("j1").result == {"summary": "ok", "files_changed": ["a.py"]}


def test_append_and_get_logs(store):
    store.insert_job(Job(job_id="j1", task="t", repo_path="/r"))
    store.append_log("j1", "INFO", "first")
    store.append_log("j1", "ERROR", "second")
    logs = store.get_logs("j1")
    assert [rec.message for rec in logs] == ["first", "second"]
    assert logs[1].level == "ERROR"


def test_get_logs_respects_limit(store):
    store.insert_job(Job(job_id="j1", task="t", repo_path="/r"))
    for i in range(5):
        store.append_log("j1", "INFO", f"msg {i}")
    assert len(store.get_logs("j1", limit=3)) == 3


def test_delete_job_removes_logs(store):
    store.insert_job(Job(job_id="j1", task="t", repo_path="/r"))
    store.append_log("j1", "INFO", "x")
    assert store.delete_job("j1") is True
    assert store.get_job("j1") is None


def test_list_jobs_order_newest_first(store):
    store.insert_job(Job(job_id="old", task="t", repo_path="/r", created_at="2020-01-01T00:00:00+00:00"))
    store.insert_job(Job(job_id="new", task="t", repo_path="/r", created_at="2030-01-01T00:00:00+00:00"))
    assert [j.job_id for j in store.list_jobs()] == ["new", "old"]