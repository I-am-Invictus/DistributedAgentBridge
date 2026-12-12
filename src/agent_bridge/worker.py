"""Mock worker adapter.

Simulates an asynchronous coding agent locally: a job runs as an asyncio
task that sleeps for a configured duration, then reports a compact
:class:`~agent_bridge.models.JobResult`. Cancellation is cooperative via an
asyncio event checked between sleep increments.

Per-job overrides live under ``job.metadata["mock"]``::

    {"mock": {"delay_seconds": 1.0, "fail": true, "error": "...",
              "files_changed": ["a.py"], "tests_executed": 3}}
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Callable, Optional

from .adapters.base import WorkerAdapter, WorkerUnavailableError
from .models import Job, JobResult, TestResult

EventHandler = Callable[[str, str, str], None]
FinishHandler = Callable[[str, Optional[dict[str, Any]], Optional[str], bool], None]

_TICK_SECONDS = 0.05


class MockWorker(WorkerAdapter):
    """Local stand-in for a real coding-agent worker."""

    def __init__(
        self,
        worker_id: str,
        *,
        delay_seconds: float = 2.0,
        fail: bool = False,
        error: Optional[str] = None,
        on_event: Optional[EventHandler] = None,
        on_finish: Optional[FinishHandler] = None,
    ) -> None:
        self.worker_id = worker_id
        self._default_delay = float(delay_seconds)
        self._default_fail = bool(fail)
        self._default_error = error or "mock worker simulated failure"
        self._on_event = on_event
        self._on_finish = on_finish
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._cancel_events: dict[str, asyncio.Event] = {}

    # ------------------------------------------------------------ lifecycle

    def is_available(self) -> bool:
        return True

    async def shutdown(self) -> None:
        for event in self._cancel_events.values():
            event.set()
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._cancel_events.clear()

    # ----------------------------------------------------------- execution

    async def submit(self, job: Job) -> None:
        if job.job_id in self._tasks:
            raise WorkerUnavailableError(self.worker_id, f"job {job.job_id} already submitted")
        spec = self._resolve_spec(job)
        cancel_event = asyncio.Event()
        self._cancel_events[job.job_id] = cancel_event
        task = asyncio.create_task(self._run_job(job, spec, cancel_event))
        self._tasks[job.job_id] = task
        task.add_done_callback(lambda _t, jid=job.job_id: self._tasks.pop(jid, None))

    async def status(self, job_id: str) -> dict[str, Any]:
        task = self._tasks.get(job_id)
        if task is None:
            return {"running": False}
        return {"running": not task.done()}

    async def get_result(self, job_id: str) -> Optional[dict[str, Any]]:
        # Mock results are persisted by the job manager; nothing kept in memory.
        return None

    async def cancel(self, job_id: str) -> bool:
        event = self._cancel_events.get(job_id)
        if event is None or job_id not in self._tasks:
            return False
        event.set()
        return True

    # -------------------------------------------------------------- internal

    def _resolve_spec(self, job: Job) -> dict[str, Any]:
        overrides = job.metadata.get("mock") or {}
        return {
            "delay_seconds": float(overrides.get("delay_seconds", self._default_delay)),
            "fail": bool(overrides.get("fail", self._default_fail)),
            "error": overrides.get("error") or self._default_error,
            "files_changed": list(overrides.get("files_changed") or []),
            "tests_executed": int(overrides.get("tests_executed") or 0),
        }

    def _emit(self, job_id: str, level: str, message: str) -> None:
        if self._on_event is not None:
            self._on_event(job_id, level, message)

    def _finish(
        self,
        job_id: str,
        result: Optional[dict[str, Any]],
        error: Optional[str],
        cancelled: bool,
    ) -> None:
        if self._on_finish is not None:
            self._on_finish(job_id, result, error, cancelled)

    async def _run_job(self, job: Job, spec: dict[str, Any], cancel_event: asyncio.Event) -> None:
        job_id = job.job_id
        started = time.monotonic()
        self._emit(job_id, "INFO", f"mock worker {self.worker_id} started job")

        remaining = spec["delay_seconds"]
        while remaining > 0:
            if cancel_event.is_set():
                self._emit(job_id, "INFO", "cancel observed; aborting job")
                self._finish(job_id, None, None, True)
                return
            step = min(_TICK_SECONDS, remaining)
            await asyncio.sleep(step)
            remaining -= step

        if cancel_event.is_set():
            self._emit(job_id, "INFO", "cancel observed; aborting job")
            self._finish(job_id, None, None, True)
            return

        if spec["fail"]:
            self._emit(job_id, "ERROR", f"job failed: {spec['error']}")
            self._finish(job_id, None, str(spec["error"]), False)
            return

        duration = round(time.monotonic() - started, 3)
        tests = [
            TestResult(name=f"mock-test-{i + 1}", passed=True)
            for i in range(spec["tests_executed"])
        ]
        result = JobResult(
            summary=(
                f"mock worker {self.worker_id} completed task in {duration:.2f}s: "
                f"{job.task[:200]}"
            ),
            files_changed=spec["files_changed"],
            tests_executed=spec["tests_executed"],
            test_results=tests,
            errors=[],
            log_ref=f"db:job_logs/{job_id}",
            duration_seconds=duration,
        )
        self._emit(job_id, "INFO", f"job finished in {duration:.2f}s")
        self._finish(job_id, result.model_dump(mode="json"), None, False)