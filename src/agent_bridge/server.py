"""MCP stdio server exposing the bridge's tools.

Direct-orchestration tools (Phase 1-3): ``worker_list``, ``worker_start``,
``worker_status``, ``worker_result``, ``worker_cancel``.

Phase 4B additions: ``worker_status_many`` (batched status),
``worker_await`` (bounded wait for a terminal state), ``worker_events``
(append-only event-log deltas), and the durable task layer —
``project_create``, ``task_create``, ``task_list``, ``task_get``,
``task_submit``, ``task_cancel``.

Phase 4C: the server runs against either runtime backend — an in-process
:class:`~agent_bridge.service.BridgeService` (legacy mode) or a thin
:class:`~agent_bridge.runtime.client.DaemonClient` pointing at the
persistent runtime daemon (daemon-backed mode). Tool names, input schemas,
output contracts, and error behavior are identical in both modes; in daemon
mode the MCP process owns no scheduler, no watchers, and no recovery, and
its termination never cancels active jobs.

Phase 4E additions: the principal-engineer interface —
``principal_pending``, ``principal_export``, ``principal_submit``,
``principal_status`` — and the cost-first controls ``cost_status`` and
``cost_policy_set``.

Phase 4F.2 additions: operator visibility — ``project_list``,
``project_update_metadata``, ``escalation_list``, ``integration_list`` —
and the safe Git integration execution path ``task_integrate``. These
complete the tool/operation surface at 27; the runtime registry mirrors it
1:1.

Tool handlers are thin: they validate inputs, delegate to the backend, and
translate domain errors into :class:`~mcp.server.mcpserver.exceptions.ToolError`
so MCP clients receive a clean error message instead of a stack trace.
Transport failures from the daemon backend surface as
``RuntimeUnavailableError`` (a ``ValueError`` subclass) — runtime
unavailability is reported explicitly, never converted into worker failure.

Deliberately no ``from __future__ import annotations`` here: tool signatures
are introspected by the SDK to build JSON input schemas, and eagerly evaluated
annotations avoid any forward-reference resolution surprises inside closures.
"""

import inspect
import logging
from contextlib import asynccontextmanager
from typing import Any, Optional, Union

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import __version__
from .adapters.base import WorkerUnavailableError
from .jobs import JobNotFoundError
from .models import (
    CancelResponse,
    EventBatchResponse,
    Integration,
    JobAwaitResponse,
    JobResultResponse,
    JobStartedResponse,
    JobStatusManyResponse,
    JobStatusResponse,
    Project,
    Task,
    TaskListResponse,
    TaskSubmitResponse,
    WorkerListResponse,
)
from .runtime.client import DaemonClient, RuntimeUnavailableError
from .service import BridgeService
from .taskstore import InvalidTaskTransitionError

logger = logging.getLogger(__name__)

#: Either runtime backend: the in-process service (legacy mode) or the thin
#: daemon client (daemon-backed mode). Both expose the same operation names;
#: a few are synchronous on the service and asynchronous on the client, so
#: handlers normalize with :func:`_resolve`.
RuntimeBackend = Union[BridgeService, DaemonClient]


async def _resolve(value: Any) -> Any:
    """Normalize sync (BridgeService) and async (DaemonClient) operations."""
    if inspect.isawaitable(value):
        return await value
    return value


def create_server(service: RuntimeBackend) -> MCPServer:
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
        try:
            return await _resolve(service.list_workers())
        except RuntimeUnavailableError as exc:
            raise ToolError(str(exc)) from exc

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
            # Includes RuntimeUnavailableError: the daemon is unreachable,
            # not ready, or refused ownership — reported as a clean tool
            # error, never as a worker failure.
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
        except RuntimeUnavailableError as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    async def worker_result(job_id: str) -> JobResultResponse:
        """Return the stored result (or error) for a job."""
        try:
            return await service.job_result(job_id)
        except JobNotFoundError:
            raise ToolError(f"unknown job: {job_id}") from None
        except RuntimeUnavailableError as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    async def worker_cancel(job_id: str) -> CancelResponse:
        """Request cancellation of a job; running work is confirmed by its worker."""
        try:
            return await service.cancel_job(job_id)
        except JobNotFoundError:
            raise ToolError(f"unknown job: {job_id}") from None
        except RuntimeUnavailableError as exc:
            raise ToolError(str(exc)) from exc

    # ------------------------------------------------- Phase 4B: batch + await

    @server.tool()
    async def worker_status_many(job_ids: list[str]) -> JobStatusManyResponse:
        """Batched status for many jobs in one call; unknown ids are listed
        in ``missing`` rather than raised."""
        if not job_ids:
            raise ToolError("job_ids must not be empty")
        try:
            return await service.job_status_many(job_ids)
        except RuntimeUnavailableError as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    async def worker_await(
        job_id: str, timeout_seconds: float = 20.0
    ) -> JobAwaitResponse:
        """Bounded wait for a job to reach a terminal state.

        The wait is capped at 25 seconds (the MCP client registers this
        bridge with a 30 s tool timeout). On timeout the current status is
        returned with ``pending=True``; poll again to keep waiting.
        """
        try:
            return await service.job_await(job_id, timeout_seconds=timeout_seconds)
        except JobNotFoundError:
            raise ToolError(f"unknown job: {job_id}") from None
        except RuntimeUnavailableError as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    async def worker_events(
        since_cursor: int = 0,
        kinds: Optional[list[str]] = None,
        limit: int = 100,
    ) -> EventBatchResponse:
        """Append-only event-log deltas since ``since_cursor`` (0 for the
        beginning). Pass the returned ``cursor`` back on the next call;
        ``has_more`` signals that more events remain at that cursor."""
        try:
            return await service.worker_events(
                since_cursor=since_cursor, kinds=kinds, limit=limit
            )
        except RuntimeUnavailableError as exc:
            raise ToolError(str(exc)) from exc

    # ---------------------------------------------------- Phase 4B: tasks

    @server.tool()
    async def project_create(name: str, repo_path: str) -> Project:
        """Create a project: the durable container for tasks and their
        repository context."""
        try:
            return await _resolve(
                service.create_project(name=name, repo_path=repo_path)
            )
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    async def project_set_mode(project_id: str, mode: str) -> Project:
        """Set a project's orchestration mode: one of ``direct``,
        ``hierarchical``, or ``graph-autonomous`` (Phase 4D).

        Only ``hierarchical`` projects engage the engineering manager; the
        mode is a property of the project row, so all three modes coexist in
        one runtime.
        """
        try:
            return await _resolve(
                service.set_project_mode(project_id=project_id, mode=mode)
            )
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        except KeyError:
            raise ToolError(f"unknown project: {project_id}") from None

    @server.tool()
    async def task_create(
        title: str,
        spec: str,
        repo_path: str,
        project_id: Optional[str] = None,
        depends_on: Optional[list[str]] = None,
        acceptance_criteria: Optional[list[str]] = None,
        max_attempts: int = 3,
        authorized_files: Optional[list[str]] = None,
    ) -> Task:
        """Create a durable engineering task.

        Without dependencies the task is immediately READY and can be
        submitted with ``task_submit``. With dependencies it starts
        PENDING_DEPS and becomes READY once every dependency completes.
        """
        try:
            return await _resolve(
                service.create_task(
                    title=title,
                    spec=spec,
                    repo_path=repo_path,
                    project_id=project_id,
                    depends_on=depends_on,
                    acceptance_criteria=acceptance_criteria,
                    max_attempts=max_attempts,
                    authorized_files=authorized_files,
                )
            )
        except (ValueError, KeyError) as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    async def task_list(
        project_id: Optional[str] = None,
        state: Optional[str] = None,
        limit: int = 100,
    ) -> TaskListResponse:
        """List tasks, optionally filtered by project and state."""
        try:
            return await _resolve(
                service.list_tasks(
                    project_id=project_id, state=state, limit=limit
                )
            )
        except ValueError as exc:
            raise ToolError(f"invalid state filter: {exc}") from exc

    @server.tool()
    async def task_get(task_id: str) -> Task:
        """Return one task with its current state and attempt budget."""
        try:
            return await _resolve(service.get_task(task_id))
        except KeyError:
            raise ToolError(f"unknown task: {task_id}") from None
        except RuntimeUnavailableError as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    async def task_submit(
        task_id: str,
        worker_id: Optional[str] = None,
        notes: Optional[str] = None,
    ) -> TaskSubmitResponse:
        """Claim a READY task and dispatch its execution job to a worker.

        The claim is atomic: concurrent submissions produce exactly one
        attempt. If no worker has capacity the job stays QUEUED and is
        dispatched automatically when capacity frees.
        """
        try:
            return await service.submit_task(
                task_id=task_id, worker_id=worker_id, notes=notes, actor="mcp"
            )
        except (ValueError, KeyError) as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    async def task_cancel(task_id: str, reason: str = "cancelled by user") -> Task:
        """Cancel a task and its in-flight job (if any). A task already in a
        terminal state is returned unchanged."""
        try:
            return await service.cancel_task(task_id, reason=reason)
        except KeyError:
            raise ToolError(f"unknown task: {task_id}") from None
        except RuntimeUnavailableError as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    async def bridge_metrics() -> dict[str, int]:
        """Return the cost-first telemetry snapshot (Phase 4D): maintained
        counters merged with counts derived from the durable event log and job
        token totals. Read-only; used to verify verified-output-per-dollar
        without invoking any model."""
        try:
            return await _resolve(service.bridge_metrics())
        except Exception as exc:  # pragma: no cover - defensive
            raise ToolError(str(exc)) from exc

    # --------------------------------------------- Phase 4E: principal layer

    @server.tool()
    async def principal_pending(
        project_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """List principal-engineer packets awaiting a decision (status
        'rendered'), oldest first, optionally filtered by project. Read-only;
        never blocks dispatch."""
        try:
            return await _resolve(
                service.principal_pending(project_id=project_id)
            )
        except Exception as exc:  # pragma: no cover - defensive
            raise ToolError(str(exc)) from exc

    @server.tool()
    async def principal_export(
        kind: str,
        project_id: str,
        milestone_id: Optional[str] = None,
        escalation_id: Optional[str] = None,
        objective: str = "",
        decision_requested: str = "",
        requirements: Optional[list[str]] = None,
        alternatives: Optional[list[str]] = None,
        permitted: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Render one bounded principal-engineer decision packet (Phase 4E).

        ``kind`` is one of: project_init, milestone_plan,
        architecture_decision, escalation_resolution, critical_review,
        milestone_acceptance. The packet is fingerprinted, persisted, and
        written to the packets directory; the response carries the markdown
        plus an ``omitted`` flag reporting any context truncated to fit the
        cost-policy context budget (never silent). A corrected decision
        requires re-exporting a fresh packet — a rejected response consumes
        its packet's response slot."""
        try:
            return await _resolve(
                service.principal_export(
                    kind,
                    project_id,
                    milestone_id=milestone_id,
                    escalation_id=escalation_id,
                    objective=objective,
                    decision_requested=decision_requested,
                    requirements=requirements,
                    alternatives=alternatives,
                    permitted=permitted,
                )
            )
        except (ValueError, KeyError) as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    async def principal_submit(
        packet_id: str, response: Union[dict[str, Any], str]
    ) -> dict[str, Any]:
        """Submit one principal response for a packet (Phase 4E).

        ``response`` is either the structured JSON object or the raw text
        (bare JSON, fenced JSON, or JSON embedded in prose). Boundary
        outcomes — unknown packet, duplicate, stale fingerprint,
        unauthorized action, contradiction — are returned as
        ``accepted=False`` with a reason, never as transport errors. Element
        failures (e.g. an unknown task reference) are listed under
        ``failures`` without aborting the rest of the response."""
        try:
            return await _resolve(
                service.principal_submit(packet_id, response)
            )
        except (ValueError, KeyError) as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    async def principal_status(
        packet_id: Optional[str] = None,
        project_id: Optional[str] = None,
        status: Optional[str] = None,
    ) -> dict[str, Any]:
        """One packet's record plus its response (when ``packet_id`` is
        given), or a packet list filtered by project/status (Phase 4E).
        Read-only."""
        try:
            return await _resolve(
                service.principal_status(
                    packet_id=packet_id,
                    project_id=project_id,
                    status=status,
                )
            )
        except KeyError:
            raise ToolError(f"unknown principal packet: {packet_id}") from None
        except RuntimeUnavailableError as exc:
            raise ToolError(str(exc)) from exc

    # ------------------------------------------------ Phase 4E: cost controls

    @server.tool()
    async def cost_status() -> dict[str, Any]:
        """Return the effective cost policy, current-period usage (measured /
        estimated / operator-reported / unknown kept distinct), remaining
        budget, and the honesty note (Phase 4E). Read-only; invokes no
        model."""
        try:
            return await _resolve(service.cost_status())
        except Exception as exc:  # pragma: no cover - defensive
            raise ToolError(str(exc)) from exc

    @server.tool()
    async def cost_policy_set(
        key: str, value: Optional[str] = None
    ) -> dict[str, Any]:
        """Set (or, with ``value`` omitted/None, clear) one runtime
        cost-policy override and return the merged effective policy
        (Phase 4E).

        Allowed keys: profile, external_inference_enabled,
        automatic_external_inference, budget.invocations_per_period,
        budget.estimated_cost_per_period, budget.tokens_per_period,
        budget.escalations_per_period. Validation is all-or-nothing: a
        malformed or contradictory override (e.g. local_only with external
        inference enabled) is rejected and never takes effect. This is an
        operator control; it enables no automated invocation — there is no
        automated external invoker in Phase 4E."""
        try:
            return await _resolve(
                service.cost_policy_set(key=key, value=value)
            )
        except (ValueError, KeyError) as exc:
            raise ToolError(str(exc)) from exc

    # --------------------------------- Phase 4F.2: visibility + integration

    @server.tool()
    async def project_list() -> dict[str, Any]:
        """List all projects with their metadata — orchestration mode,
        autonomous-integration opt-in, and verification command (Phase
        4F.2 operator discovery). Read-only; never blocks dispatch."""
        try:
            return await _resolve(service.list_projects())
        except Exception as exc:  # pragma: no cover - defensive
            raise ToolError(str(exc)) from exc

    @server.tool()
    async def project_update_metadata(
        project_id: str,
        autonomous_integration: Optional[bool] = None,
        verification_command: Optional[str] = None,
    ) -> Project:
        """Set operator-controlled project metadata (Phase 4F.2).

        ``autonomous_integration`` opts the project into unattended Git
        integration: ``merged`` decisions from an authorized manager open a
        durable request that the runtime's integration executor carries out
        (staging merge, verification, fast-forward landing). Default off —
        merged decisions stay record-only and the reviewer merges by hand.

        ``verification_command`` is run inside the staging worktree before a
        merge is landed when set; an empty string clears it. Unknown keys and
        wrong types are rejected; nothing takes effect unless valid."""
        updates: dict[str, Any] = {}
        if autonomous_integration is not None:
            updates["autonomous_integration"] = autonomous_integration
        if verification_command is not None:
            updates["verification_command"] = verification_command
        if not updates:
            raise ToolError(
                "provide at least one of autonomous_integration, "
                "verification_command"
            )
        try:
            return await _resolve(
                service.update_project_metadata(
                    project_id=project_id, updates=updates
                )
            )
        except (ValueError, KeyError) as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    async def escalation_list(
        project_id: Optional[str] = None,
        status: Optional[str] = None,
    ) -> dict[str, Any]:
        """List escalation records, oldest first, optionally filtered by
        project or status (``open`` | ``packet_rendered`` | ``resolved``).
        Read-only; never blocks dispatch."""
        try:
            return await _resolve(
                service.list_escalations(project_id=project_id, status=status)
            )
        except Exception as exc:  # pragma: no cover - defensive
            raise ToolError(str(exc)) from exc

    @server.tool()
    async def integration_list(
        status: Optional[str] = None,
        task_id: Optional[str] = None,
        project_id: Optional[str] = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        """List integration records, newest first, with the executor's
        evidence (Phase 4F.2): open requests, merged/conflict/
        verification_failed/failed outcomes, the bound worker commit and
        review, verification results, failure classes, and rollback
        references. Read-only; never blocks dispatch."""
        try:
            return await _resolve(
                service.list_integrations(
                    status=status,
                    task_id=task_id,
                    project_id=project_id,
                    limit=limit,
                )
            )
        except Exception as exc:  # pragma: no cover - defensive
            raise ToolError(str(exc)) from exc

    @server.tool()
    async def task_integrate(
        task_id: str,
        decided_by: str = "operator",
    ) -> Integration:
        """Execute the safe Git integration for one task (Phase 4F.2).

        The task must be AWAITING_INTEGRATION with a completed worker job,
        an approving review bound to the current attempt, and satisfied
        dependencies. The executor verifies repository identity, the exact
        worker commit and base, re-checks the integration authorization
        policy for ``decided_by``, merges in a detached staging worktree,
        runs the project's ``verification_command`` when configured, and
        lands by fast-forward only — never pushing to a remote and never
        touching the worker's worktree or branch.

        Blocks until the integration completes; a long project verification
        may exceed the MCP client timeout, in which case the runtime still
        completes and records the outcome (check ``integration_list``).
        Failures are recorded on the integration row and escalate the task
        for engineering judgment — nothing is silently resolved."""
        try:
            return await _resolve(
                service.integrate_task(task_id, decided_by=decided_by)
            )
        except (ValueError, KeyError, InvalidTaskTransitionError) as exc:
            raise ToolError(str(exc)) from exc

    return server
