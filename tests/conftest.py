import pytest

from agent_bridge.jobs import JobManager
from agent_bridge.models import WorkerConfig
from agent_bridge.scheduler import Scheduler
from agent_bridge.storage import JobStore
from agent_bridge.worker import MockWorker


@pytest.fixture()
def store(tmp_path):
    s = JobStore(tmp_path / "jobs.db")
    yield s
    s.close()


@pytest.fixture()
def manager(store):
    return JobManager(store)


@pytest.fixture()
def events():
    return []


@pytest.fixture()
def finishes():
    return []


@pytest.fixture()
def mock_worker(events, finishes):
    return MockWorker(
        "w1",
        delay_seconds=0.05,
        on_event=lambda job_id, level, message: events.append((job_id, level, message)),
        on_finish=lambda job_id, result, error, cancelled: finishes.append(
            (job_id, result, error, cancelled)
        ),
    )


@pytest.fixture()
def scheduler(manager, mock_worker):
    sched = Scheduler(manager)
    sched.register(WorkerConfig(worker_id="w1", machine="local"), mock_worker)
    return sched