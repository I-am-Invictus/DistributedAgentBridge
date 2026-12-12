"""MCP stdio server exposing the bridge's five tools.

Tool handlers are thin: they validate inputs, delegate to
:class:`~agent_bridge.service.BridgeService`, and translate domain errors into
:class:`~mcp.server.mcpserver.exceptions.ToolError` so MCP clients receive a
clean error message instead of a stack trace.

Deliberately no ``from __future__ import annotations`` here: tool signatures
are introspected by the SDK to build JSON input schemas, and eagerly evaluated
annotations avoid any forward-reference resolution surprises inside closures.
"""

import logging
from contextlib import asynccontextmanager
from typing import Any, Optional

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import __version__
from .adapters.base import WorkerUnavailableError
from .jobs import JobNotFoundError
from .models import (
    CancelResponse,
    JobResultResponse,
    JobStartedResponse,
    JobStatusResponse,
    WorkerListResponse,
)
from .service import BridgeService

logger = logging.getLogger(__name__)


def create_server(service: BridgeService) -> MCPServer:
    """Build the MCPServer wired to ``service`` with lifespan-managed startup."""

    @asynccontextmanager
    async def lifespan(server: MCPServer):
        try:
            summary = await service.startup()
            logger.info("bridge startup: %s", summary)
        except Exception:
            logger.exception("bridge startup failed")
        yield
        await service.shutdown()

    server: MCPServer = MCPServer(
        name="agent-bridge",
        version=__version__,
        description=(
            "Delegates coding tasks to remote worker agents asynchronously. "
            "Jobs are persisted and survive server restarts; results are "
            "fetched by job id."
        ),
        lifespan=lifespan,
    )

    @server.tool()
    async def worker_list() -> WorkerListResponse:
        """List configured workers with availability and active job counts."""
        return service.list_workers()

    @server.tool()
    async def worker_start(
        task: str,
        repo_path: str,
        worker_id: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> JobStartedResponse:
        """Submit a coding task to a worker and return immediately.

        The job runs asynchronously; poll worker_status and fetch the outcome
        with worker_result once it reaches a terminal state.
        """
        try:
            return await service.start_job(
                task=task,
                repo_path=repo_path,
                worker_id=worker_id,
                metadata=metadata,
            )
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        except WorkerUnavailableError as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    async def worker_status(job_id: str) -> JobStatusResponse:
        """Return compact status for a job (no raw logs)."""
        try:
            return await service.job_status(job_id)
        except JobNotFoundError:
            raise ToolError(f"unknown job: {job_id}") from None

    @server.tool()
    async def worker_result(job_id: str) -> JobResultResponse:
        """Return the stored result (or error) for a job."""
        try:
            return await service.job_result(job_id)
        except JobNotFoundError:
            raise ToolError(f"unknown job: {job_id}") from None

    @server.tool()
    async def worker_cancel(job_id: str) -> CancelResponse:
        """Request cancellation of a job; running work is confirmed by its worker."""
        try:
            return await service.cancel_job(job_id)
        except JobNotFoundError:
            raise ToolError(f"unknown job: {job_id}") from None

    return server