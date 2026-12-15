"""Dispatch and cancellation orchestration between jobs and worker adapters.

The scheduler owns no job state itself; it drives the
:class:`~agent_bridge.jobs.JobManager` state machine through registered
adapters. Hostnames and endpoints live only in :class:`~agent_bridge.models.WorkerConfig`;
this module never resolves anything network-related.
"""

from __future__ import annotations

import logging
from typing import Callable, Optional

from .adapters.base import WorkerAdapter, WorkerUnavailableError
from .jobs import JobManager
from .models import (
    TERMINAL_STATES,
    InferenceGroupConfig,
    Job,
    JobState,
    WorkerConfig,
    WorkerStatus,
    classify_job_error,
)

logger = logging.getLogger(__name__)

#: States in which a job occupies a worker slot.
_ACTIVE_STATES = frozenset({JobState.ASSIGNED, JobState.RUNNING, JobState.CANCEL_REQUESTED})


class Scheduler:
    """Routes jobs to adapters and requests cancellation of running work."""

    def __init__(
        self,
        manager: JobManager,
        inference_groups: Optional[list[InferenceGroupConfig]] = None,
        dispatch_allowed: Optional[Callable[[Job], bool]] = None,
    ) -> None:
        self._manager = manager
        self._adapters: dict[str, WorkerAdapter] = {}
        self._configs: dict[str, WorkerConfig] = {}
        #: Aggregate concurrent-job caps per inference group (Phase 3B R3);
        #: empty when the registry declares no ``inference:`` section.
        self._inference_caps: dict[str, int] = {
            g.group: int(g.max_concurrent_jobs) for g in (inference_groups or [])
        }
        self._dispatch_allowed = dispatch_allowed

    # ----------------------------------------------------------- registry

    def register(self, config: WorkerConfig, adapter: WorkerAdapter) -> None:
        if config.worker_id != adapter.worker_id:
            raise ValueError(
                f"adapter id {adapter.worker_id!r} does not match "
                f"config id {config.worker_id!r}"
            )
        self._configs[config.worker_id] = config
        self._adapters[adapter.worker_id] = adapter

    @property
    def adapters(self) -> dict[str, WorkerAdapter]:
        return dict(self._adapters)

    def list_workers(self) -> list[WorkerStatus]:
        statuses: list[WorkerStatus] = []
        active_counts = self._active_job_counts()
        for worker_id, config in self._configs.items():
            adapter = self._adapters.get(worker_id)
            available = config.available and bool(adapter and adapter.is_available())
            if not config.available:
                message = "marked unavailable in registry"
            elif adapter is None:
                message = "no adapter registered"
            elif not adapter.is_available():
                message = "adapter reports unavailable"
            else:
                message = "ready"
            statuses.append(
                WorkerStatus(
                    worker_id=worker_id,
                    available=available,
                    active_jobs=active_counts.get(worker_id, 0),
                    message=message,
                )
            )
        return statuses

    def _active_job_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for job in self._manager.list_jobs():
            if job.state in _ACTIVE_STATES and job.worker_id:
                counts[job.worker_id] = counts.get(job.worker_id, 0) + 1
        return counts

    # ----------------------------------------------------------- dispatch

    async def dispatch_job(self, job: Job) -> Job:
        """Assign ``job`` to its worker and submit it. No-op if not QUEUED.

        Raises :class:`WorkerUnavailableError` when an explicit worker is
        requested but unknown.
        """
        job = self._manager.get_job(job.job_id)
        if job.state is not JobState.QUEUED:
            return job
        if self._dispatch_allowed is not None and not self._dispatch_allowed(job):
            self._queue_and_log(job, "project execution is suspended; job stays queued")
            return self._manager.get_job(job.job_id)

        worker_id = job.worker_id
        if worker_id is None:
            worker_id = self._pick_worker()
            if worker_id is None:
                self._queue_and_log(job, "no available worker; job stays queued")
                return self._manager.get_job(job.job_id)
        elif worker_id not in self._adapters:
            raise WorkerUnavailableError(worker_id, "not in registry")
        else:
            config = self._configs[worker_id]
            if not config.available:
                self._queue_and_log(
                    job, f"worker {worker_id} marked unavailable; job stays queued"
                )
                return self._manager.get_job(job.job_id)
            blocked = self._capacity_block(worker_id)
            if blocked:
                # Decision D5: caps are hard limits — an explicitly pinned
                # job queues like any other instead of exceeding the cap;
                # the event-driven sweep re-dispatches it when capacity
                # frees (plan §10.1 test 5).
                self._queue_and_log(job, f"{blocked}; job stays queued")
                return self._manager.get_job(job.job_id)

        assert worker_id is not None
        adapter = self._adapters[worker_id]
        self._manager.assign_worker(job.job_id, worker_id)
        try:
            await adapter.submit(job)
        except Exception as exc:
            error = f"dispatch failed: {exc}"
            self._manager.fail_job(
                job.job_id, error, error_class=classify_job_error(error)
            )
            return self._manager.get_job(job.job_id)
        return self._manager.mark_running(job.job_id)

    async def dispatch_queued(self) -> int:
        """Try to dispatch every QUEUED job. Returns the number dispatched."""
        dispatched = 0
        for job in self._manager.list_jobs():
            if job.state is not JobState.QUEUED:
                continue
            try:
                result = await self.dispatch_job(job)
            except WorkerUnavailableError:
                continue
            if result.state in (JobState.ASSIGNED, JobState.RUNNING):
                dispatched += 1
        return dispatched

    def _pick_worker(self) -> Optional[str]:
        """Least-loaded eligible worker, respecting concurrency budgets.

        A worker is eligible when it is available (registry flag + adapter
        health) and has capacity under its own ``max_concurrent_jobs`` cap
        and its inference group's aggregate cap (see ``_capacity_block``;
        group caps count *jobs*, never inference requests). Ties break by
        registry order, so an unloaded registry behaves exactly like the old
        first-fit selection.
        """
        active = self._active_job_counts()
        best: Optional[str] = None
        best_count: Optional[int] = None
        for worker_id, config in self._configs.items():
            adapter = self._adapters.get(worker_id)
            if not (config.available and adapter is not None and adapter.is_available()):
                continue
            if self._capacity_block(worker_id, active) is not None:
                continue
            count = active.get(worker_id, 0)
            if best_count is None or count < best_count:
                best, best_count = worker_id, count
        return best

    def _capacity_block(
        self, worker_id: str, active: Optional[dict[str, int]] = None
    ) -> Optional[str]:
        """Reason string when ``worker_id`` cannot take another job right now.

        Covers the per-worker ``max_concurrent_jobs`` cap and the inference
        group cap (decision D5; plan §10.1 test 5). Returns ``None`` when the
        worker has capacity. Both dispatch paths consult this single source of
        truth, so a job pinned with an explicit ``worker_id`` can never exceed
        either cap — it queues like any other job and the event-driven sweep
        re-dispatches it when capacity frees.
        """
        config = self._configs.get(worker_id)
        if config is None:
            return None
        if active is None:
            active = self._active_job_counts()
        cap = config.max_concurrent_jobs
        if cap is not None and active.get(worker_id, 0) >= cap:
            return f"worker {worker_id} at its concurrency cap ({cap})"
        group = config.inference_group
        if group:
            group_cap = self._inference_caps.get(group)
            if group_cap is not None:
                group_active = 0
                for wid, count in active.items():
                    cfg = self._configs.get(wid)
                    if cfg is not None and cfg.inference_group == group:
                        group_active += count
                if group_active >= group_cap:
                    return f"inference group {group} at its cap ({group_cap})"
        return None

    def _queue_and_log(self, job: Job, reason: str) -> None:
        logger.warning("%s: %s", job.job_id, reason)
        self._manager.append_log(job.job_id, "WARN", reason)
        self._manager.update_status(job.job_id, reason)

    # ----------------------------------------------------------- cancellation

    async def cancel(self, job_id: str) -> tuple[bool, Job, str]:
        """Request cancellation. Returns ``(accepted, job, message)``."""
        job = self._manager.get_job(job_id)
        if job.state in TERMINAL_STATES:
            return (False, job, f"job already in terminal state {job.state.value}")

        accepted, job = self._manager.request_cancel(job_id)
        if job.state is JobState.CANCELLED:
            return (True, job, "cancelled")

        # CANCEL_REQUESTED: notify the worker, which must confirm the cancel.
        adapter = self._adapters.get(job.worker_id or "")
        if adapter is None:
            self._manager.append_log(
                job_id,
                "WARN",
                "cancel requested; no adapter to notify, worker must confirm",
            )
            return (
                True,
                job,
                "cancel requested; waiting for worker confirmation",
            )
        try:
            acknowledged = await adapter.cancel(job_id)
        except Exception as exc:
            logger.exception("adapter cancel failed for job %s", job_id)
            acknowledged = False
        if acknowledged:
            return (
                True,
                job,
                "cancel acknowledged; waiting for worker confirmation",
            )
        return (
            True,
            job,
            "cancel requested but not acknowledged; waiting for worker confirmation",
        )

    # ----------------------------------------------------------- lifecycle

    async def shutdown(self) -> None:
        for adapter in self._adapters.values():
            try:
                await adapter.shutdown()
            except Exception:
                logger.exception("adapter shutdown failed for %s", adapter.worker_id)
