"""Tests for the Phase 3B R3 worker pool: inference groups, group caps,
least-loaded selection, and event-driven dispatch sweeps.

Covers registry parsing/validation of the ``inference:`` section, scheduler
selection semantics (per-worker caps, aggregate group caps, least-loaded with
registry-order tie-breaks, backward compatibility), and end-to-end service
behaviour (a group cap holds jobs in QUEUED until a terminal transition frees
capacity, and the sweep drains them without further submits).
"""

import asyncio
import logging
import time

import pytest

from agent_bridge.adapters.base import WorkerAdapter
from agent_bridge.adapters.opencode import OpenCodeAdapter
from agent_bridge.config import ConfigError, load_workers
from agent_bridge.jobs import JobState
from agent_bridge.models import InferenceGroupConfig, WorkerConfig
from agent_bridge.scheduler import Scheduler
from agent_bridge.service import BridgeService

from fake_opencode import FakeOpenCode


class StubAdapter(WorkerAdapter):
    """Minimal adapter for scheduler tests; records calls, runs nothing."""

    def __init__(self, worker_id, available=True):
        self.worker_id = worker_id
        self._available = available
        self.submitted = []
        self.shutdown_called = False

    def is_available(self):
        return self._available

    async def submit(self, job):
        self.submitted.append(job.job_id)

    async def status(self, job_id):
        return {}

    async def get_result(self, job_id):
        return None

    async def cancel(self, job_id):
        return True

    async def shutdown(self):
        self.shutdown_called = True


def make_scheduler(manager, workers, groups=None):
    """``workers``: list of (worker_id, max_concurrent_jobs, inference_group)."""
    sched = Scheduler(manager, inference_groups=groups)
    for worker_id, cap, group in workers:
        config = WorkerConfig(
            worker_id=worker_id,
            machine="m",
            max_concurrent_jobs=cap,
            inference_group=group,
        )
        sched.register(config, StubAdapter(worker_id))
    return sched


def write_registry(tmp_path, body):
    path = tmp_path / "workers.yaml"
    path.write_text(body, encoding="utf-8")
    return str(path)


async def wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not met within timeout")


# ------------------------------------------------- registry: inference section


def test_inference_section_parses(tmp_path):
    path = write_registry(
        tmp_path,
        """
        inference:
          - group: g1
            max_concurrent_jobs: 2
          - group: g2
            max_concurrent_jobs: 5
        workers:
          - worker_id: w1
            machine: m
            inference_group: g1
        """,
    )
    config = load_workers(path)
    assert [(g.group, g.max_concurrent_jobs) for g in config.inference_groups] == [
        ("g1", 2),
        ("g2", 5),
    ]
    assert config.workers[0].inference_group == "g1"


def test_no_inference_section_is_backward_compatible(tmp_path):
    path = write_registry(
        tmp_path,
        """
        workers:
          - worker_id: w1
            machine: m
        """,
    )
    config = load_workers(path)
    assert config.inference_groups == []
    assert config.workers[0].inference_group is None


@pytest.mark.parametrize(
    "body,match",
    [
        ("inference: {}\nworkers: []\n", "'inference' must be a list"),
        ("inference: ['x']\nworkers: []\n", "must be a mapping"),
        (
            "inference:\n  - max_concurrent_jobs: 2\nworkers: []\n",
            "non-empty 'group'",
        ),
        (
            "inference:\n  - group: g\nworkers: []\n",
            "max_concurrent_jobs",
        ),
        (
            "inference:\n  - group: g\n    max_concurrent_jobs: 0\nworkers: []\n",
            ">= 1",
        ),
        (
            'inference:\n  - group: g\n    max_concurrent_jobs: "2"\nworkers: []\n',
            ">= 1",
        ),
        (
            "inference:\n  - group: g\n    max_concurrent_jobs: true\nworkers: []\n",
            ">= 1",
        ),
        (
            "inference:\n  - group: g\n    max_concurrent_jobs: 2\n"
            "  - group: g\n    max_concurrent_jobs: 3\nworkers: []\n",
            "duplicate inference group",
        ),
    ],
)
def test_inference_section_invalid(tmp_path, body, match):
    path = write_registry(tmp_path, body)
    with pytest.raises(ConfigError, match=match):
        load_workers(path)


def test_worker_unknown_group_raises(tmp_path):
    path = write_registry(
        tmp_path,
        """
        inference:
          - group: g1
            max_concurrent_jobs: 2
        workers:
          - worker_id: w1
            machine: m
            inference_group: nope
        """,
    )
    with pytest.raises(ConfigError, match="not declared under 'inference'"):
        load_workers(path)


def test_worker_empty_group_raises(tmp_path):
    path = write_registry(
        tmp_path,
        """
        workers:
          - worker_id: w1
            machine: m
            inference_group: "  "
        """,
    )
    with pytest.raises(ConfigError, match="non-empty string"):
        load_workers(path)


def test_unused_declared_group_warns(tmp_path, caplog):
    path = write_registry(
        tmp_path,
        """
        inference:
          - group: ghost
            max_concurrent_jobs: 2
        workers:
          - worker_id: w1
            machine: m
        """,
    )
    with caplog.at_level(logging.WARNING, logger="agent_bridge.config"):
        config = load_workers(path)
    assert config.inference_groups[0].group == "ghost"
    assert "ghost" in caplog.text


# ------------------------------------------------- scheduler: selection


async def test_least_loaded_selection(manager):
    """A loaded worker is passed over for an idle one (old first-fit would
    have re-picked the first registry entry)."""
    sched = make_scheduler(manager, [("w1", None, None), ("w2", None, None)])
    j1 = await sched.dispatch_job(manager.create_job("t1", "/r"))
    assert j1.worker_id == "w1"
    j2 = await sched.dispatch_job(manager.create_job("t2", "/r"))
    assert j2.worker_id == "w2"


async def test_tie_breaks_by_registry_order(manager):
    sched = make_scheduler(manager, [("w1", None, None), ("w2", None, None)])
    j1 = await sched.dispatch_job(manager.create_job("t1", "/r"))
    assert j1.worker_id == "w1"


async def test_worker_cap_enforced(manager):
    sched = make_scheduler(manager, [("w1", 1, None)])
    j1 = await sched.dispatch_job(manager.create_job("t1", "/r"))
    j2 = await sched.dispatch_job(manager.create_job("t2", "/r"))
    assert j1.state is JobState.RUNNING
    assert j1.worker_id == "w1"
    assert j2.state is JobState.QUEUED


async def test_no_caps_is_backward_compatible(manager):
    sched = make_scheduler(
        manager, [("w1", None, None), ("w2", None, None), ("w3", None, None)]
    )
    states = []
    for i in range(3):
        job = await sched.dispatch_job(manager.create_job(f"t{i}", "/r"))
        states.append((job.state, job.worker_id))
    assert all(s is JobState.RUNNING for s, _ in states)
    assert [w for _, w in states] == ["w1", "w2", "w3"]


async def test_group_cap_enforced_across_workers(manager):
    groups = [InferenceGroupConfig(group="g", max_concurrent_jobs=2)]
    sched = make_scheduler(
        manager,
        [("w1", None, "g"), ("w2", None, "g"), ("w3", None, "g")],
        groups=groups,
    )
    j1 = await sched.dispatch_job(manager.create_job("t1", "/r"))
    j2 = await sched.dispatch_job(manager.create_job("t2", "/r"))
    j3 = await sched.dispatch_job(manager.create_job("t3", "/r"))
    assert (j1.state, j1.worker_id) == (JobState.RUNNING, "w1")
    assert (j2.state, j2.worker_id) == (JobState.RUNNING, "w2")
    # Group is at its cap of 2: the third job must stay QUEUED.
    assert j3.state is JobState.QUEUED


async def test_group_cap_frees_and_queued_job_dispatches(manager):
    groups = [InferenceGroupConfig(group="g", max_concurrent_jobs=2)]
    sched = make_scheduler(
        manager,
        [("w1", None, "g"), ("w2", None, "g"), ("w3", None, "g")],
        groups=groups,
    )
    j1 = await sched.dispatch_job(manager.create_job("t1", "/r"))
    await sched.dispatch_job(manager.create_job("t2", "/r"))
    j3 = await sched.dispatch_job(manager.create_job("t3", "/r"))
    assert j3.state is JobState.QUEUED

    manager.complete_job(j1.job_id, {"summary": "s", "log_ref": "stub"})
    dispatched = await sched.dispatch_queued()
    assert dispatched == 1
    after = manager.get_job(j3.job_id)
    assert after.state is JobState.RUNNING
    # Least loaded with registry-order tie-break: w1 (0 active) beats w3 (0).
    assert after.worker_id == "w1"


async def test_group_saturation_does_not_block_ungrouped_workers(manager):
    groups = [InferenceGroupConfig(group="g", max_concurrent_jobs=2)]
    sched = Scheduler(manager, inference_groups=groups)
    sched.register(
        WorkerConfig(worker_id="w1", machine="m", inference_group="g"),
        StubAdapter("w1"),
    )
    w2_adapter = StubAdapter("w2", available=False)
    sched.register(WorkerConfig(worker_id="w2", machine="m"), w2_adapter)

    await sched.dispatch_job(manager.create_job("t1", "/r"))  # w1 (only eligible)
    await sched.dispatch_job(manager.create_job("t2", "/r"))  # w1 (group has room: 1 < 2)
    j3 = await sched.dispatch_job(manager.create_job("t3", "/r"))
    # Group g is saturated at its cap and w2 is unavailable: t3 stays queued.
    assert j3.state is JobState.QUEUED

    # The ungrouped worker recovers: group saturation must not block it.
    w2_adapter._available = True
    dispatched = await sched.dispatch_queued()
    assert dispatched == 1
    after = manager.get_job(j3.job_id)
    assert (after.state, after.worker_id) == (JobState.RUNNING, "w2")


# ------------------------------------------- explicit pins respect the caps


async def test_pinned_job_at_worker_cap_stays_queued(manager):
    # Decision D5 / plan §10.1 test 5: caps are hard limits — a job pinned
    # to a worker at its cap must queue, not run.
    sched = make_scheduler(manager, [("w1", 1, None)])
    j1 = await sched.dispatch_job(manager.create_job("t1", "/r", worker_id="w1"))
    j2 = await sched.dispatch_job(manager.create_job("t2", "/r", worker_id="w1"))
    assert j1.state is JobState.RUNNING
    assert j2.state is JobState.QUEUED
    logs = manager.get_logs(j2.job_id)
    assert any("cap" in log.message for log in logs)


async def test_pinned_job_dispatches_when_worker_cap_frees(manager):
    sched = make_scheduler(manager, [("w1", 1, None)])
    j1 = await sched.dispatch_job(manager.create_job("t1", "/r", worker_id="w1"))
    j2 = await sched.dispatch_job(manager.create_job("t2", "/r", worker_id="w1"))
    assert j2.state is JobState.QUEUED
    manager.complete_job(j1.job_id, {"summary": "s", "log_ref": "stub"})
    dispatched = await sched.dispatch_queued()
    assert dispatched == 1
    after = manager.get_job(j2.job_id)
    assert (after.state, after.worker_id) == (JobState.RUNNING, "w1")


async def test_pinned_job_respects_group_cap(manager):
    groups = [InferenceGroupConfig(group="g", max_concurrent_jobs=2)]
    sched = make_scheduler(
        manager,
        [("w1", 5, "g"), ("w2", 5, "g")],
        groups=groups,
    )
    j1 = await sched.dispatch_job(manager.create_job("t1", "/r", worker_id="w1"))
    j2 = await sched.dispatch_job(manager.create_job("t2", "/r", worker_id="w2"))
    assert (j1.state, j2.state) == (JobState.RUNNING, JobState.RUNNING)
    # Group g is at cap 2: pinning to w1 — which has room under its own cap
    # of 5 — must still queue.
    j3 = await sched.dispatch_job(manager.create_job("t3", "/r", worker_id="w1"))
    assert j3.state is JobState.QUEUED
    manager.complete_job(j1.job_id, {"summary": "s", "log_ref": "stub"})
    dispatched = await sched.dispatch_queued()
    assert dispatched == 1
    after = manager.get_job(j3.job_id)
    assert (after.state, after.worker_id) == (JobState.RUNNING, "w1")


# ------------------------------------------------- service: end-to-end sweep


async def test_service_group_cap_and_sweep(tmp_path):
    """Group cap 1 across two mock workers: three submissions run one at a
    time; each terminal transition's sweep drains the queue with no further
    submits, and concurrency never exceeds the cap."""
    path = write_registry(
        tmp_path,
        """
        mock:
          delay_seconds: 0.15
        inference:
          - group: g
            max_concurrent_jobs: 1
        workers:
          - worker_id: w1
            machine: thor128
            adapter: mock
            available: true
            inference_group: g
          - worker_id: w2
            machine: thor128
            adapter: mock
            available: true
            inference_group: g
        """,
    )
    svc = BridgeService(str(tmp_path / "jobs.db"), path)
    try:
        started = [
            await svc.start_job(f"task-{i}", "/repo/x") for i in range(3)
        ]
        active = [s for s in started if s.state in (JobState.ASSIGNED, JobState.RUNNING)]
        queued = [s for s in started if s.state is JobState.QUEUED]
        assert len(active) == 1 and len(queued) == 2

        job_ids = [s.job_id for s in started]
        max_running = 0
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            statuses = [await svc.job_status(jid) for jid in job_ids]
            running = sum(
                1 for s in statuses if s.state is JobState.RUNNING
            )
            max_running = max(max_running, running)
            if all(s.is_terminal for s in statuses):
                break
            await asyncio.sleep(0.03)
        else:
            raise AssertionError("jobs never reached terminal states")

        final = [await svc.job_status(jid) for jid in job_ids]
        assert all(s.state is JobState.COMPLETED for s in final)
        # The group cap held: never more than one job running at a time.
        assert max_running <= 1
        # All three completed without any further start_job calls, proving
        # the terminal-transition sweeps drained the queue.
    finally:
        await svc.shutdown()


# ------------------------------------------------- availability recovery


async def test_availability_callback_fires_on_transitions_only(monkeypatch):
    monkeypatch.delenv("OPENCODE_SERVER_USERNAME", raising=False)
    monkeypatch.delenv("OPENCODE_SERVER_PASSWORD", raising=False)
    fake = FakeOpenCode()
    fake.start()
    transitions = []
    adapter = OpenCodeAdapter(
        "oc1",
        url=fake.url,
        timeout=1.0,
        health_interval=0.05,
        poll_seconds=0.05,
        quiet_seconds=0.2,
        stall_timeout=30.0,
        on_availability_changed=lambda wid, ok: transitions.append(ok),
    )
    try:
        await adapter._ensure_started()
        await asyncio.sleep(0.15)
        # Initially healthy: the cached state matches, no callback fires.
        assert transitions == []

        fake.health_healthy = False
        await wait_until(lambda: transitions == [False])

        fake.health_healthy = True
        await wait_until(lambda: transitions == [False, True])

        # Settled again: no duplicate callbacks.
        await asyncio.sleep(0.15)
        assert transitions == [False, True]
    finally:
        await adapter.shutdown()
        fake.stop()


def test_service_wires_availability_callback(tmp_path):
    """The opencode adapter built by the service carries the recovery hook
    that triggers a dispatch sweep when a worker becomes available again."""
    path = write_registry(
        tmp_path,
        """
        workers:
          - worker_id: oc1
            machine: thor128
            adapter: opencode
            available: true
            metadata:
              opencode:
                url: http://127.0.0.1:1
        """,
    )
    svc = BridgeService(str(tmp_path / "jobs.db"), path)
    try:
        adapter = svc._scheduler._adapters["oc1"]
        assert adapter._on_availability_changed == svc._on_worker_availability
    finally:
        svc._store.close()