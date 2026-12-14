"""Phase 4F.2 (B2): the persistent daemon owns the manager dispatcher.

These hermetic tests verify the daemon lifecycle wiring added in Phase
4F.2: the dispatcher is built and supervised by the daemon when (and only
when) the registry declares a ``manager:`` section; manager failures never
terminate unrelated worker execution; manager startup requires no external
inference credentials; direct-mode projects and routine events trigger zero
manager invocations; and shutdown leaves recoverable state (un-acked batches
redeliver, decisions reuse).

The manager seam is driven by the fake OpenCode server (the same wire
contract the real adapter uses) — no real inference anywhere.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from agent_bridge.models import TaskState
from agent_bridge.runtime.daemon import RuntimeDaemon
from fake_opencode import FakeOpenCode

TOKEN = "manager-lifecycle-token"

BASE_CONFIG = """
mock:
  delay_seconds: 0.05
workers:
  - worker_id: w1
    machine: local
    adapter: mock
    available: true
"""


def _config(manager_url: str | None) -> str:
    text = BASE_CONFIG
    if manager_url is not None:
        text += f"""
manager:
  url: {manager_url}
  worker_id: manager
  poll_interval_seconds: 0.1
  debounce_seconds: 0.0
  event_kinds:
    - task.review_requested
"""
    return text


def _decision_reply(task_id: str, *, verdict="approve", integrate=True) -> str:
    payload: dict = {
        "batch_id": "ignored",
        "rationale": "approve and integrate",
        "review_verdicts": [
            {"task_id": task_id, "verdict": verdict, "findings": "ok"}
        ],
    }
    if integrate:
        payload["integration_directives"] = [
            {"task_id": task_id, "status": "merged", "decided_by": "manager"}
        ]
    return "Decision:\n```json\n" + json.dumps(payload) + "\n```"


@pytest.fixture()
def config_path(tmp_path):
    def _write(text: str) -> str:
        path = tmp_path / "workers.yaml"
        path.write_text(text)
        return str(path)
    return _write


async def _wait_for(predicate, timeout=8.0, interval=0.05):
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return False


async def _make_task(daemon, *, hierarchical=True, repo="/r"):
    metadata = {"orchestration_mode": "hierarchical"} if hierarchical else {}
    project = daemon.service.tasks.create_project("p", repo, metadata=metadata)
    task = daemon.service.tasks.create_task(
        title="t", spec="s", repo_path=repo, project_id=project.project_id
    )
    return project, task


# ---------------------------------------------------------------- lifecycle


async def test_daemon_without_manager_section_runs_dispatcher_free(
    tmp_path, config_path, monkeypatch
):
    for var in ("OPENCODE_MANAGER_USERNAME", "OPENCODE_MANAGER_PASSWORD"):
        monkeypatch.delenv(var, raising=False)
    daemon = RuntimeDaemon(
        db_path=str(tmp_path / "jobs.db"),
        config_path=config_path(_config(None)),
        port=0,
        token=TOKEN,
        integration_poll_seconds=0.2,
    )
    await daemon.start()
    try:
        assert daemon.manager_dispatcher is None
        assert daemon.ready
        # The runtime is fully functional without a manager.
        project, task = await _make_task(daemon, hierarchical=False)
        await daemon.service.submit_task(task.task_id, "w1")
        reached = await _wait_for(
            lambda: daemon.service.task_store.get_task_or_raise(
                task.task_id
            ).state
            is TaskState.AWAITING_REVIEW
        )
        assert reached
    finally:
        await daemon.stop()


async def test_daemon_with_manager_section_starts_dispatcher(
    tmp_path, config_path, monkeypatch
):
    for var in ("OPENCODE_MANAGER_USERNAME", "OPENCODE_MANAGER_PASSWORD"):
        monkeypatch.delenv(var, raising=False)
    fake = FakeOpenCode()
    fake.complete_after = 0.05
    url = fake.start()
    try:
        daemon = RuntimeDaemon(
            db_path=str(tmp_path / "jobs.db"),
            config_path=config_path(_config(url)),
            port=0,
            token=TOKEN,
            integration_poll_seconds=0.2,
        )
        await daemon.start()
        try:
            # No credentials in the environment: the dispatcher still
            # started (credentials are read lazily at invocation time).
            assert daemon.manager_dispatcher is not None
            assert daemon._manager_task is not None
            assert not daemon._manager_task.done()
        finally:
            await daemon.stop()
        # Shutdown stopped the dispatcher task.
        assert daemon._manager_task is None
    finally:
        fake.stop()


async def test_manager_adapter_construction_failure_is_tolerated(
    tmp_path, config_path, monkeypatch
):
    from agent_bridge import config as config_mod

    def _boom(self):
        raise RuntimeError("adapter construction exploded")

    monkeypatch.setattr(config_mod.ManagerConfig, "build_adapter", _boom)
    daemon = RuntimeDaemon(
        db_path=str(tmp_path / "jobs.db"),
        config_path=config_path(_config("http://127.0.0.1:1")),
        port=0,
        token=TOKEN,
        integration_poll_seconds=0.2,
    )
    await daemon.start()
    try:
        # A broken manager never blocks or breaks the runtime.
        assert daemon.manager_dispatcher is None
        assert daemon.ready
        project, task = await _make_task(daemon)
        await daemon.service.submit_task(task.task_id, "w1")
        reached = await _wait_for(
            lambda: daemon.service.task_store.get_task_or_raise(
                task.task_id
            ).state
            is TaskState.AWAITING_REVIEW
        )
        assert reached
    finally:
        await daemon.stop()


# ------------------------------------------------------------- decision flow


async def test_hierarchical_decision_applied_via_daemon(
    tmp_path, config_path, monkeypatch
):
    """The full B2 loop: hierarchical project -> worker result ->
    qualifying event -> daemon-owned dispatcher -> manager decision ->
    review + integration recorded, task COMPLETED."""
    for var in ("OPENCODE_MANAGER_USERNAME", "OPENCODE_MANAGER_PASSWORD"):
        monkeypatch.delenv(var, raising=False)
    fake = FakeOpenCode()
    fake.complete_after = 0.05
    url = fake.start()
    try:
        daemon = RuntimeDaemon(
            db_path=str(tmp_path / "jobs.db"),
            config_path=config_path(_config(url)),
            port=0,
            token=TOKEN,
            integration_poll_seconds=0.2,
        )
        await daemon.start()
        try:
            project, task = await _make_task(daemon)
            # Script the decision once the task id is known (the fake
            # reads reply_text at completion time).
            fake.reply_text = _decision_reply(task.task_id)
            await daemon.service.submit_task(task.task_id, "w1")

            completed = await _wait_for(
                lambda: daemon.service.task_store.get_task_or_raise(
                    task.task_id
                ).state
                is TaskState.COMPLETED
            )
            assert completed, "decision was not applied via the daemon"
            # The manager was invoked at least once for the flow. (A later
            # batch may follow for the integration_pending event the
            # review transition itself emits — the designed two-stage
            # review/integration decision points — so the total is not
            # asserted here; the zero-invocation guarantees are tested
            # separately for direct mode and routine events.)
            assert fake.prompt_count >= 1
            # The record-only integration path landed the decision.
            integration = daemon.service.task_store.get_integration(
                task.task_id
            )
            assert integration is not None
            assert integration.status == "merged"
            assert integration.decided_by == "manager"
        finally:
            await daemon.stop()
    finally:
        fake.stop()


async def test_direct_mode_project_triggers_zero_manager_invocations(
    tmp_path, config_path, monkeypatch
):
    for var in ("OPENCODE_MANAGER_USERNAME", "OPENCODE_MANAGER_PASSWORD"):
        monkeypatch.delenv(var, raising=False)
    fake = FakeOpenCode()
    fake.complete_after = 0.05
    url = fake.start()
    try:
        daemon = RuntimeDaemon(
            db_path=str(tmp_path / "jobs.db"),
            config_path=config_path(_config(url)),
            port=0,
            token=TOKEN,
            integration_poll_seconds=0.2,
        )
        await daemon.start()
        try:
            project, task = await _make_task(daemon, hierarchical=False)
            await daemon.service.submit_task(task.task_id, "w1")
            reached = await _wait_for(
                lambda: daemon.service.task_store.get_task_or_raise(
                    task.task_id
                ).state
                is TaskState.AWAITING_REVIEW
            )
            assert reached
            # Give the dispatcher several poll cycles: a direct-mode
            # project must never be invoked, even with events in the log.
            await asyncio.sleep(0.5)
            assert fake.prompt_count == 0
        finally:
            await daemon.stop()
    finally:
        fake.stop()


async def test_routine_events_trigger_zero_manager_invocations(
    tmp_path, config_path, monkeypatch
):
    for var in ("OPENCODE_MANAGER_USERNAME", "OPENCODE_MANAGER_PASSWORD"):
        monkeypatch.delenv(var, raising=False)
    fake = FakeOpenCode()
    url = fake.start()
    try:
        daemon = RuntimeDaemon(
            db_path=str(tmp_path / "jobs.db"),
            config_path=config_path(_config(url)),
            port=0,
            token=TOKEN,
            integration_poll_seconds=0.2,
        )
        await daemon.start()
        try:
            # A hierarchical project whose task never runs: only routine
            # events (creation/ready) exist — none qualify.
            await _make_task(daemon, hierarchical=True)
            await asyncio.sleep(0.6)
            assert fake.prompt_count == 0
        finally:
            await daemon.stop()
    finally:
        fake.stop()


async def test_manager_outage_does_not_interrupt_worker_execution(
    tmp_path, config_path, monkeypatch
):
    """A dead manager server degrades manager decisions only: the worker
    runtime completes jobs unaffected, and the daemon keeps serving."""
    for var in ("OPENCODE_MANAGER_USERNAME", "OPENCODE_MANAGER_PASSWORD"):
        monkeypatch.delenv(var, raising=False)
    daemon = RuntimeDaemon(
        db_path=str(tmp_path / "jobs.db"),
        config_path=config_path(_config("http://127.0.0.1:1")),
        port=0,
        token=TOKEN,
        integration_poll_seconds=0.2,
    )
    await daemon.start()
    try:
        assert daemon.manager_dispatcher is not None
        project, task = await _make_task(daemon)
        await daemon.service.submit_task(task.task_id, "w1")
        reached = await _wait_for(
            lambda: daemon.service.task_store.get_task_or_raise(
                task.task_id
            ).state
            is TaskState.AWAITING_REVIEW
        )
        assert reached, "worker execution was interrupted by the manager outage"
        assert daemon.ready
        # Let the dispatcher fail a few poll cycles against the dead port.
        await asyncio.sleep(0.4)
        assert daemon.ready
        # The un-acked batch stays recoverable (cursor not advanced past
        # the qualifying event).
        assert daemon.service.task_store.get_task_or_raise(
            task.task_id
        ).state is TaskState.AWAITING_REVIEW
    finally:
        await daemon.stop()


async def test_restart_redelivers_unacked_batch(
    tmp_path, config_path, monkeypatch
):
    """A batch that was never acked (manager down across a restart) is
    redelivered after restart and its decision applied exactly once."""
    for var in ("OPENCODE_MANAGER_USERNAME", "OPENCODE_MANAGER_PASSWORD"):
        monkeypatch.delenv(var, raising=False)
    db_path = str(tmp_path / "jobs.db")
    cfg = config_path(_config("http://127.0.0.1:1"))  # dead manager, first run

    daemon = RuntimeDaemon(
        db_path=db_path, config_path=cfg, port=0, token=TOKEN,
        integration_poll_seconds=0.2,
    )
    await daemon.start()
    project, task = await _make_task(daemon)
    await daemon.service.submit_task(task.task_id, "w1")
    reached = await _wait_for(
        lambda: daemon.service.task_store.get_task_or_raise(
            task.task_id
        ).state
        is TaskState.AWAITING_REVIEW
    )
    assert reached
    await daemon.stop()

    # Restart with a live manager: the qualifying event was never acked,
    # so the batch redelivers and the decision applies.
    fake = FakeOpenCode()
    fake.complete_after = 0.05
    fake.reply_text = _decision_reply(task.task_id)
    url = fake.start()
    try:
        daemon2 = RuntimeDaemon(
            db_path=db_path, config_path=config_path(_config(url)), port=0,
            token=TOKEN, integration_poll_seconds=0.2,
        )
        await daemon2.start()
        try:
            completed = await _wait_for(
                lambda: daemon2.service.task_store.get_task_or_raise(
                    task.task_id
                ).state
                is TaskState.COMPLETED
            )
            assert completed, "un-acked batch was not redelivered after restart"
            # The redelivered batch was invoked (>=1; a follow-up batch may
            # cover the integration_pending event the decision itself emits).
            assert fake.prompt_count >= 1
            # The decision applied exactly once: one integration record.
            integrations = daemon2.service.task_store.list_integrations(
                task_id=task.task_id
            )
            assert len(integrations) == 1
            assert integrations[0].status == "merged"
        finally:
            await daemon2.stop()
    finally:
        fake.stop()