"""OpenCode worker adapter (local execution).

Provisions a per-job git worktree from the target repository's clean HEAD and
delegates the OpenCode session lifecycle to
:class:`~agent_bridge.adapters.session_driver.OpenCodeSessionDriver`. The
driver holds all session/prompt/watch/collect/abort/reconcile logic and the
empirical OpenCode 1.18.27 findings; this adapter only adds workspace
provisioning and surfaces the worktree in the collected result summary.

For driving sessions on a *remote* host (no shared filesystem) the worker
service reuses the driver directly with an explicit directory instead of this
adapter; see docs/phase-3a-remote-workers.md §4.

Authentication is HTTP Basic from environment variables named by
``username_env``/``password_env``; credentials are never stored in the worker
registry or logged. The adapter sends no ``model``/``agent`` fields — model
choice lives entirely in the worker server's own config.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Optional

from ..models import Job, WorktreeInfo
from ..worktrees import WorktreeManager
from .base import WorkerUnavailableError
from .session_driver import (
    DEFAULT_PASSWORD_ENV,
    DEFAULT_USERNAME_ENV,
    OpenCodeSessionDriver,
)

logger = logging.getLogger(__name__)

__all__ = [
    "OpenCodeAdapter",
    "DEFAULT_USERNAME_ENV",
    "DEFAULT_PASSWORD_ENV",
]


class OpenCodeAdapter(OpenCodeSessionDriver):
    """Local OpenCode worker: per-job worktree isolation + session driver.

    Inherits the full :class:`WorkerAdapter` contract from
    :class:`OpenCodeSessionDriver`; overrides :meth:`submit` to provision the
    job's git worktree before the session starts, and :meth:`workspace_note`
    to append the worktree path/branch to the collected summary.
    """

    def __init__(
        self,
        worker_id: str,
        *,
        url: str,
        username_env: str = DEFAULT_USERNAME_ENV,
        password_env: str = DEFAULT_PASSWORD_ENV,
        worktrees: Optional[WorktreeManager] = None,
        on_event=None,
        on_telemetry=None,
        on_finish=None,
        **driver_kwargs,
    ) -> None:
        super().__init__(
            worker_id,
            url=url,
            username_env=username_env,
            password_env=password_env,
            on_event=on_event,
            on_telemetry=on_telemetry,
            on_finish=on_finish,
            **driver_kwargs,
        )
        self._worktrees = worktrees
        self._worktree_info: dict[str, WorktreeInfo] = {}

    async def submit(self, job: Job) -> None:
        if job.job_id in self._sessions:
            raise WorkerUnavailableError(
                self.worker_id, f"job {job.job_id} already submitted"
            )
        await self._ensure_started()

        directory = job.repo_path
        if self._worktrees is not None:
            # Worktree creation is synchronous git plumbing; keep the event
            # loop responsive on large repositories.
            info = await asyncio.to_thread(
                self._worktrees.create, job.repo_path, job.job_id
            )
            self._worktree_info[job.job_id] = info
            directory = info.path
            self._emit(
                job.job_id,
                "INFO",
                f"worktree ready at {info.path} (branch {info.branch})",
            )

        await self.start_session(job, directory)

    def workspace_note(self, job_id: str) -> Optional[str]:
        info = self._worktree_info.get(job_id)
        if info is not None:
            return f"worktree: {info.path} (branch {info.branch})"
        return None
