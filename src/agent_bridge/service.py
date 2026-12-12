"""Application service layer: wires storage, job management, scheduler, and
worker adapters into the operations exposed by the MCP server.

Deployment details (hostnames, endpoints, model names) enter only through the
YAML registry loaded in the constructor; this module never resolves anything
network-related itself.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from .adapters.base import WorkerAdapter
from .adapters.opencode import (
    DEFAULT_PASSWORD_ENV,
    DEFAULT_USERNAME_ENV,
    OpenCodeAdapter,
)
from .config import BridgeConfig, ConfigError, load_workers
from .jobs import JobManager
from .models import (
    TERMINAL_STATES,
    CancelResponse,
    JobLogRecord,
    JobResult,
    JobResultResponse,
    JobStartedResponse,
    JobState,
    JobStatusResponse,
    WorkerConfig,
    WorkerListResponse,
)
from .scheduler import Scheduler
from .storage import JobStore
from .worker import MockWorker
from .worktrees import WorktreeManager

logger = logging.getLogger(__name__)


class BridgeService:
    """Owns the job store and scheduler; exposes coarse-grained operations."""

    def __init__(self, db_path: str, config_path: str) -> None:
        self._store = JobStore(db_path)
        self._manager = JobManager(self._store)
        self._scheduler = Scheduler(self._manager)
        self._config: BridgeConfig = load_workers(config_path)
        for worker in self._config.workers:
            adapter = self._build_adapter(worker)
            self._scheduler.register(worker, adapter)

    # ------------------------------------------------------------ accessors

    @property
    def manager(self) -> JobManager:
        return self._manager

    @property
    def scheduler(self) -> Scheduler:
        return self._scheduler

    @property
    def config(self) -> BridgeConfig:
        return self._config

    # ------------------------------------------------------------- lifecycle

    async def startup(self) -> dict[str, Any]:
        """Reconcile orphans, apply crash recovery, dispatch QUEUED jobs."""
        stale = {
            job.job_id
            for job in self._manager.list_jobs()
            if job.state in (JobState.RUNNING, JobState.ASSIGNED)
        }
        reconciled = 0
        for worker_id, adapter in self._scheduler.adapters.items():
            try:
                reconciled += await adapter.reconcile(stale)
            except Exception:
                logger.exception(
                    "orphan reconciliation failed for worker %s", worker_id
                )
        recovered = self._manager.recover_interrupted()
        dispatched = await self._scheduler.dispatch_queued()
        return {
            "reconciled": reconciled,
            "recovered": recovered["requeued"] + recovered["failed"],
            "dispatched": dispatched,
        }

    async def shutdown(self) -> None:
        await self._scheduler.shutdown()
        self._store.close()

    # ------------------------------------------------------------- operations

    def list_workers(self) -> WorkerListResponse:
        statuses = self._scheduler.list_workers()
        return WorkerListResponse(workers=statuses, count=len(statuses))

    async def start_job(
        self,
        task: str,
        repo_path: str,
        worker_id: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> JobStartedResponse:
        """Create a job, validate the target worker, and dispatch it."""
        if not isinstance(task, str) or not task.strip():
            raise ValueError("task must be a non-empty string")
        if not isinstance(repo_path, str) or not repo_path.strip():
            raise ValueError("repo_path must be a non-empty string")
        if worker_id is not None and worker_id not in self._scheduler.adapters:
            known = ", ".join(sorted(self._scheduler.adapters)) or "(none)"
            raise ValueError(
                f"unknown worker_id {worker_id!r}; known workers: {known}"
            )

        job = self._manager.create_job(
            task=task,
            repo_path=repo_path,
            worker_id=worker_id,
            metadata=metadata,
        )
        dispatched = await self._scheduler.dispatch_job(job)
        return JobStartedResponse(
            job_id=dispatched.job_id,
            state=dispatched.state,
            worker_id=dispatched.worker_id,
            status_message=dispatched.status_message or "",
            created_at=dispatched.created_at,
        )

    async def job_status(self, job_id: str) -> JobStatusResponse:
        job = self._manager.get_job(job_id)
        return JobStatusResponse(
            job_id=job.job_id,
            state=job.state,
            worker_id=job.worker_id,
            task=job.task,
            repo_path=job.repo_path,
            created_at=job.created_at,
            started_at=job.started_at,
            completed_at=job.completed_at,
            error=job.error,
            status_message=job.status_message,
            is_terminal=job.state in TERMINAL_STATES,
        )

    async def job_result(self, job_id: str) -> JobResultResponse:
        job = self._manager.get_job(job_id)
        result = JobResult.model_validate(job.result) if job.result else None
        return JobResultResponse(
            job_id=job.job_id,
            state=job.state,
            result=result,
            error=job.error,
            status_message=job.status_message,
        )

    async def cancel_job(self, job_id: str) -> CancelResponse:
        accepted, job, message = await self._scheduler.cancel(job_id)
        return CancelResponse(
            job_id=job_id,
            accepted=accepted,
            state=job.state,
            message=message,
        )

    async def get_job_logs(self, job_id: str, limit: int = 200) -> list[JobLogRecord]:
        """Detailed log records for a job; kept out of status responses."""
        return self._manager.get_logs(job_id, limit=limit)

    # --------------------------------------------------------------- adapters

    def _build_adapter(self, worker: WorkerConfig) -> WorkerAdapter:
        if worker.adapter == "mock":
            return MockWorker(
                worker.worker_id,
                delay_seconds=self._config.mock_defaults.delay_seconds,
                on_event=self._on_event,
                on_finish=self._on_finish,
            )
        if worker.adapter == "opencode":
            return self._build_opencode_adapter(worker)
        raise ConfigError(
            f"unsupported adapter {worker.adapter!r} for worker {worker.worker_id!r}"
        )

    def _build_opencode_adapter(self, worker: WorkerConfig) -> WorkerAdapter:
        opts = (worker.metadata or {}).get("opencode") or {}
        url = opts.get("url")
        if not isinstance(url, str) or not url.strip():
            raise ConfigError(
                f"worker {worker.worker_id!r}: adapter 'opencode' requires "
                "metadata.opencode.url (the OpenCode server base URL)"
            )
        worktrees = self._build_worktree_manager(worker)
        tuning: dict[str, Any] = {}
        for key in ("poll_seconds", "quiet_seconds", "stall_timeout"):
            if key not in opts:
                continue
            try:
                tuning[key] = float(opts[key])
            except (TypeError, ValueError) as exc:
                raise ConfigError(
                    f"worker {worker.worker_id!r}: metadata.opencode.{key} "
                    f"must be a number"
                ) from exc
        return OpenCodeAdapter(
            worker.worker_id,
            url=url,
            username_env=opts.get("username_env", DEFAULT_USERNAME_ENV),
            password_env=opts.get("password_env", DEFAULT_PASSWORD_ENV),
            worktrees=worktrees,
            on_event=self._on_event,
            on_finish=self._on_finish,
            **tuning,
        )

    def _build_worktree_manager(self, worker: WorkerConfig) -> Optional[WorktreeManager]:
        opts = (worker.metadata or {}).get("worktree")
        if opts is None:
            return None
        if not isinstance(opts, dict):
            raise ConfigError(
                f"worker {worker.worker_id!r}: metadata.worktree must be a mapping"
            )
        root = opts.get("root")
        if not isinstance(root, str) or not root.strip():
            raise ConfigError(
                f"worker {worker.worker_id!r}: metadata.worktree.root is required "
                "when worktree isolation is configured"
            )
        base = opts.get("base")
        if base is not None and not isinstance(base, str):
            raise ConfigError(
                f"worker {worker.worker_id!r}: metadata.worktree.base must be a string"
            )
        return WorktreeManager(worktree_root=root, store=self._store, base=base)

    # -------------------------------------------------------------- callbacks

    def _on_event(self, job_id: str, level: str, message: str) -> None:
        try:
            self._manager.append_log(job_id, level, message)
        except Exception:
            logger.exception("failed to persist worker event for job %s", job_id)

    def _on_finish(
        self,
        job_id: str,
        result: Optional[dict[str, Any]],
        error: Optional[str],
        cancelled: bool,
    ) -> None:
        try:
            if cancelled:
                self._manager.confirm_cancel(job_id)
            elif error is not None:
                self._manager.fail_job(job_id, error)
            else:
                self._manager.complete_job(job_id, result or {})
        except Exception:
            logger.exception("failed to finalize job %s", job_id)