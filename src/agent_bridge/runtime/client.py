"""Thin-client transport for the persistent runtime daemon (Phase 4C).

:class:`DaemonClient` exposes the same operation surface as
:class:`~agent_bridge.service.BridgeService` over the runtime HTTP transport,
so the MCP server can run as a thin client of the daemon with its tool
handlers, schemas, and error contracts unchanged.

In daemon-backed mode the client:

* never instantiates a scheduler, worker watchers, or startup recovery —
  those belong to the daemon exclusively;
* never mutates orchestration persistence directly — every operation is an
  RPC against the authoritative runtime;
* never cancels active jobs on client termination — :meth:`shutdown` only
  closes the HTTP client;
* translates transport failures into clear MCP errors
  (:class:`RuntimeUnavailableError`, a ``ValueError`` subclass so existing
  tool handlers turn it into a ``ToolError``). Runtime unavailability is
  never silently converted into worker failure.

Timeout budget (Phase 4C brief §12): the MCP client registers this bridge
with a 30 s tool timeout; the daemon's ``worker_await`` is capped at 25 s
server-side. The default client request timeout of 28 s leaves ~2 s of
overhead for the MCP response path while staying strictly under the tool
timeout.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

import httpx2

from ..jobs import JobNotFoundError
from ..models import (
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
from ..service import OwnershipLostError
from .protocol import (
    ERROR_CONFLICT,
    ERROR_INTERNAL_ERROR,
    ERROR_INVALID_REQUEST,
    ERROR_MALFORMED_REQUEST,
    ERROR_NOT_FOUND,
    ERROR_OWNERSHIP_LOST,
    ERROR_PAYLOAD_TOO_LARGE,
    ERROR_PROTOCOL_VERSION_MISMATCH,
    ERROR_REQUEST_TIMEOUT,
    ERROR_RUNTIME_NOT_READY,
    ERROR_UNAUTHORIZED,
    ERROR_UNKNOWN_OPERATION,
    PROTOCOL_VERSION,
    BridgeMetricsResponse,
    CostPolicySetResponse,
    CostStatusResponse,
    EscalationListResponse,
    IntegrationListResponse,
    PrincipalExportResponse,
    PrincipalPendingResponse,
    PrincipalStatusResponse,
    PrincipalSubmitResponse,
    ProjectListResponse,
)

logger = logging.getLogger(__name__)

#: Default per-request timeout: strictly under the 30 s MCP tool timeout and
#: comfortably over the daemon's 25 s server-side await cap.
DEFAULT_REQUEST_TIMEOUT = 28.0

#: Operations whose ``not_found`` maps to a plain KeyError rather than a
#: fabricated ``JobNotFoundError`` (whose message would mislabel the missing
#: entity as a job). Matches the MCP handlers' existing ``except KeyError``
#: contract: task lookups, and the Phase 4E principal operations that raise
#: KeyError for unknown projects/escalations/milestones/packets.
_KEYERROR_OPERATIONS = frozenset(
    {
        "task_get",
        "task_cancel",
        "principal_status",
        "principal_export",
    }
)


class RuntimeUnavailableError(ValueError):
    """The runtime daemon could not be reached, rejected the call, or is not
    ready.

    Subclasses :class:`ValueError` so MCP tool handlers that catch
    ``ValueError`` translate it into a clean ``ToolError`` with the runtime's
    own message — runtime unavailability surfaces as an explicit, actionable
    error, never as a fabricated worker failure.
    """


class DaemonClient:
    """HTTP client for the persistent runtime daemon (BridgeService-shaped)."""

    def __init__(
        self,
        *,
        runtime_url: str,
        token: str,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
        protocol_version: int = PROTOCOL_VERSION,
    ) -> None:
        if not isinstance(runtime_url, str) or not runtime_url.strip():
            raise ValueError("runtime_url must be a non-empty string")
        if not isinstance(token, str) or not token.strip():
            raise ValueError(
                "a runtime token is required (AGENT_BRIDGE_RUNTIME_TOKEN)"
            )
        self._base_url = runtime_url.strip().rstrip("/")
        self._token = token
        self._request_timeout = float(request_timeout)
        self._protocol_version = int(protocol_version)
        self._client: Optional[httpx2.AsyncClient] = None

    # ------------------------------------------------------------- lifecycle

    async def startup(self) -> dict[str, Any]:
        """Probe the daemon's health endpoint.

        Never raises: a temporarily unreachable runtime surfaces as clear
        per-operation errors from the tools, not as a failed MCP session.
        The client never starts a scheduler or runs recovery — ownership
        belongs to the daemon exclusively.
        """
        try:
            health = await self._get_json("/health")
        except RuntimeUnavailableError as exc:
            logger.warning(
                "runtime daemon not reachable at %s: %s", self._base_url, exc
            )
            return {"mode": "daemon", "runtime": None, "warning": str(exc)}
        return {"mode": "daemon", "runtime": health}

    async def shutdown(self) -> None:
        """Close the HTTP client only.

        Active jobs belong to the daemon; client termination must never
        cancel them (Phase 4C brief §7).
        """
        if self._client is not None:
            try:
                await self._client.aclose()
            finally:
                self._client = None

    # -------------------------------------------------------------- internals

    def _http(self) -> httpx2.AsyncClient:
        if self._client is None:
            self._client = httpx2.AsyncClient(
                timeout=httpx2.Timeout(self._request_timeout),
                headers={"Authorization": f"Bearer {self._token}"},
            )
        return self._client

    async def _get_json(self, path: str) -> Any:
        try:
            response = await self._http().get(f"{self._base_url}{path}")
        except httpx2.TimeoutException as exc:
            raise RuntimeUnavailableError(
                f"runtime request {path} timed out: {exc}"
            ) from exc
        except httpx2.HTTPError as exc:
            raise RuntimeUnavailableError(
                f"runtime unavailable at {self._base_url}: {exc}"
            ) from exc
        if response.status_code != 200:
            raise RuntimeUnavailableError(
                f"runtime endpoint {path} returned HTTP {response.status_code}: "
                f"{self._error_text(response)}"
            )
        return self._parse_json(response, path)

    async def _rpc(self, op: str, params: dict[str, Any]) -> Any:
        try:
            response = await self._http().post(
                f"{self._base_url}/v1/rpc",
                json={
                    "protocol_version": self._protocol_version,
                    "op": op,
                    "params": params,
                },
            )
        except httpx2.TimeoutException as exc:
            raise RuntimeUnavailableError(
                f"runtime operation {op} timed out after "
                f"{self._request_timeout}s: {exc}"
            ) from exc
        except httpx2.HTTPError as exc:
            raise RuntimeUnavailableError(
                f"runtime unavailable at {self._base_url}: {exc}"
            ) from exc
        return self._unwrap_rpc(op, params, response)

    def _unwrap_rpc(self, op: str, params: dict[str, Any], response: Any) -> Any:
        if response.status_code != 200:
            code, message = self._parse_error_envelope(response)
            if code is None:
                raise RuntimeUnavailableError(
                    f"runtime returned HTTP {response.status_code} for "
                    f"{op}: {self._error_text(response)}"
                )
            self._raise_for_error_code(op, params, code, message)
        data = self._parse_json(response, f"/v1/rpc ({op})")
        if not isinstance(data, dict):
            raise RuntimeUnavailableError(
                f"malformed runtime response for {op}"
            )
        version = data.get("protocol_version")
        if version != self._protocol_version:
            raise RuntimeUnavailableError(
                f"runtime speaks protocol v{version}; client expects "
                f"v{self._protocol_version}"
            )
        if data.get("ok") is not True:
            error = data.get("error")
            if isinstance(error, dict):
                code = str(error.get("code", ERROR_INTERNAL_ERROR))
                message = str(error.get("message", "unknown runtime error"))
            else:
                code = ERROR_INTERNAL_ERROR
                message = "unknown runtime error"
            self._raise_for_error_code(op, params, code, message)
        result = data.get("result")
        return result if isinstance(result, dict) else {}

    @staticmethod
    def _parse_error_envelope(response: Any) -> tuple[Optional[str], str]:
        try:
            data = response.json()
        except Exception:
            return None, ""
        if isinstance(data, dict) and isinstance(data.get("error"), dict):
            error = data["error"]
            return (
                str(error.get("code")) if error.get("code") is not None else None,
                str(error.get("message", "")),
            )
        return None, ""

    @staticmethod
    def _parse_json(response: Any, what: str) -> Any:
        try:
            return response.json()
        except Exception as exc:
            raise RuntimeUnavailableError(
                f"malformed JSON from runtime ({what}): {exc}"
            ) from exc

    @staticmethod
    def _error_text(response: Any) -> str:
        try:
            return response.text[:200]
        except Exception:
            return "<unreadable>"

    def _raise_for_error_code(
        self, op: str, params: dict[str, Any], code: str, message: str
    ) -> None:
        """Translate a runtime error code into the domain exception the MCP
        tool handlers already know how to convert into a clean ToolError."""
        if code == ERROR_NOT_FOUND:
            if op in _KEYERROR_OPERATIONS:
                raise KeyError(message)
            job_id = params.get("job_id")
            raise JobNotFoundError(str(job_id) if job_id else message)
        if code == ERROR_OWNERSHIP_LOST:
            raise OwnershipLostError(message)
        if code in (
            ERROR_INVALID_REQUEST,
            ERROR_CONFLICT,
            ERROR_PAYLOAD_TOO_LARGE,
            ERROR_INTERNAL_ERROR,
        ):
            raise ValueError(message)
        if code in (
            ERROR_UNAUTHORIZED,
            ERROR_PROTOCOL_VERSION_MISMATCH,
            ERROR_UNKNOWN_OPERATION,
            ERROR_RUNTIME_NOT_READY,
            ERROR_REQUEST_TIMEOUT,
            ERROR_MALFORMED_REQUEST,
        ):
            raise RuntimeUnavailableError(message)
        # Unknown code (protocol drift): surface it explicitly.
        raise RuntimeUnavailableError(f"runtime error [{code}]: {message}")

    # ------------------------------------------------------------ operations
    # Mirror of the BridgeService operation surface (same names, same
    # signatures, same response models).

    async def list_workers(self) -> WorkerListResponse:
        data = await self._rpc("worker_list", {})
        return WorkerListResponse.model_validate(data)

    async def start_job(
        self,
        task: str,
        repo_path: str,
        worker_id: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> JobStartedResponse:
        data = await self._rpc(
            "worker_start",
            {
                "task": task,
                "repo_path": repo_path,
                "worker_id": worker_id,
                "metadata": metadata,
            },
        )
        return JobStartedResponse.model_validate(data)

    async def job_status(self, job_id: str) -> JobStatusResponse:
        data = await self._rpc("worker_status", {"job_id": job_id})
        return JobStatusResponse.model_validate(data)

    async def job_result(self, job_id: str) -> JobResultResponse:
        data = await self._rpc("worker_result", {"job_id": job_id})
        return JobResultResponse.model_validate(data)

    async def cancel_job(self, job_id: str) -> CancelResponse:
        data = await self._rpc("worker_cancel", {"job_id": job_id})
        return CancelResponse.model_validate(data)

    async def job_status_many(
        self, job_ids: list[str]
    ) -> JobStatusManyResponse:
        data = await self._rpc("worker_status_many", {"job_ids": job_ids})
        return JobStatusManyResponse.model_validate(data)

    async def job_await(
        self, job_id: str, timeout_seconds: float = 20.0
    ) -> JobAwaitResponse:
        data = await self._rpc(
            "worker_await",
            {"job_id": job_id, "timeout_seconds": timeout_seconds},
        )
        return JobAwaitResponse.model_validate(data)

    async def worker_events(
        self,
        since_cursor: int = 0,
        kinds: Optional[list[str]] = None,
        limit: int = 100,
    ) -> EventBatchResponse:
        data = await self._rpc(
            "worker_events",
            {"since_cursor": since_cursor, "kinds": kinds, "limit": limit},
        )
        return EventBatchResponse.model_validate(data)

    async def list_jobs(self, **filters: Any) -> dict[str, Any]:
        """Bounded read-only job history for operator clients."""
        data = await self._rpc("job_list", filters)
        return data if isinstance(data, dict) else {}

    async def telemetry_snapshot(self, **filters: Any) -> dict[str, Any]:
        """Bounded read-only execution telemetry; unknowns remain unknown."""
        data = await self._rpc("telemetry_snapshot", filters)
        return data if isinstance(data, dict) else {}

    async def v2_start_chief_turn(self, project_id: str, request_id: str,
                                  instruction: str) -> dict[str, Any]:
        return await self._rpc("v2_start_chief_turn", {
            "project_id": project_id, "request_id": request_id,
            "instruction": instruction,
        })

    async def v2_activation_status(self, activation_id: str) -> dict[str, Any]:
        return await self._rpc("v2_activation_status", {"activation_id": activation_id})

    async def v2_activation_list(self, **filters: Any) -> dict[str, Any]:
        return await self._rpc("v2_activation_list", filters)

    async def v2_stop_activation(self, activation_id: str) -> dict[str, Any]:
        return await self._rpc("v2_stop_activation", {"activation_id": activation_id})

    async def v2_set_activation_enabled(self, project_id: str, enabled: bool) -> Project:
        data = await self._rpc("v2_set_activation_enabled", {
            "project_id": project_id, "enabled": enabled,
        })
        return Project.model_validate(data)

    async def create_project(self, name: str, repo_path: str) -> Project:
        data = await self._rpc(
            "project_create", {"name": name, "repo_path": repo_path}
        )
        return Project.model_validate(data)

    async def create_task(self, **kwargs: Any) -> Task:
        data = await self._rpc("task_create", dict(kwargs))
        return Task.model_validate(data)

    async def list_tasks(
        self,
        project_id: Optional[str] = None,
        state: Optional[str] = None,
        limit: int = 100,
    ) -> TaskListResponse:
        data = await self._rpc(
            "task_list",
            {"project_id": project_id, "state": state, "limit": limit},
        )
        return TaskListResponse.model_validate(data)

    async def get_task(self, task_id: str) -> Task:
        data = await self._rpc("task_get", {"task_id": task_id})
        return Task.model_validate(data)

    async def submit_task(
        self,
        task_id: str,
        worker_id: Optional[str] = None,
        notes: Optional[str] = None,
    ) -> TaskSubmitResponse:
        data = await self._rpc(
            "task_submit",
            {"task_id": task_id, "worker_id": worker_id, "notes": notes},
        )
        return TaskSubmitResponse.model_validate(data)

    async def cancel_task(
        self, task_id: str, reason: str = "cancelled by user"
    ) -> Task:
        data = await self._rpc(
            "task_cancel", {"task_id": task_id, "reason": reason}
        )
        return Task.model_validate(data)

    async def set_project_mode(self, project_id: str, mode: str) -> Project:
        data = await self._rpc(
            "project_set_mode", {"project_id": project_id, "mode": mode}
        )
        return Project.model_validate(data)

    async def bridge_metrics(self) -> dict[str, int]:
        data = await self._rpc("bridge_metrics", {})
        return BridgeMetricsResponse.model_validate(data).counters

    # --------------------------------------------- Phase 4E: principal layer

    async def principal_pending(
        self, project_id: Optional[str] = None
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if project_id is not None:
            params["project_id"] = project_id
        data = await self._rpc("principal_pending", params)
        return PrincipalPendingResponse.model_validate(data).model_dump(
            mode="json"
        )

    async def principal_export(
        self,
        kind: str,
        project_id: str,
        *,
        milestone_id: Optional[str] = None,
        escalation_id: Optional[str] = None,
        objective: str = "",
        decision_requested: str = "",
        requirements: Optional[list[str]] = None,
        alternatives: Optional[list[str]] = None,
        permitted: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"kind": kind, "project_id": project_id}
        if milestone_id is not None:
            params["milestone_id"] = milestone_id
        if escalation_id is not None:
            params["escalation_id"] = escalation_id
        if objective:
            params["objective"] = objective
        if decision_requested:
            params["decision_requested"] = decision_requested
        if requirements is not None:
            params["requirements"] = requirements
        if alternatives is not None:
            params["alternatives"] = alternatives
        if permitted is not None:
            params["permitted"] = permitted
        data = await self._rpc("principal_export", params)
        return PrincipalExportResponse.model_validate(data).model_dump(
            mode="json"
        )

    async def principal_submit(
        self, packet_id: str, response: Any
    ) -> dict[str, Any]:
        data = await self._rpc(
            "principal_submit", {"packet_id": packet_id, "response": response}
        )
        return PrincipalSubmitResponse.model_validate(data).model_dump(
            mode="json"
        )

    async def principal_status(
        self,
        packet_id: Optional[str] = None,
        project_id: Optional[str] = None,
        status: Optional[str] = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if packet_id is not None:
            params["packet_id"] = packet_id
        if project_id is not None:
            params["project_id"] = project_id
        if status is not None:
            params["status"] = status
        data = await self._rpc("principal_status", params)
        # Validate against the declared contract (drift detection) but return
        # the service's exact shape: single-packet and list modes carry
        # different keys, and defaults must not be invented here.
        PrincipalStatusResponse.model_validate(data)
        return data

    # ------------------------------------------------ Phase 4E: cost controls

    async def cost_status(self) -> dict[str, Any]:
        data = await self._rpc("cost_status", {})
        return CostStatusResponse.model_validate(data).status

    async def cost_policy_set(
        self, key: str, value: Optional[str] = None
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"key": key}
        if value is not None:
            params["value"] = value
        data = await self._rpc("cost_policy_set", params)
        return CostPolicySetResponse.model_validate(data).policy

    # ------------------------------- Phase 4F.2: visibility + integration

    async def list_projects(self) -> dict[str, Any]:
        data = await self._rpc("project_list", {})
        return ProjectListResponse.model_validate(data).model_dump(mode="json")

    async def update_project_metadata(
        self, project_id: str, updates: dict[str, Any]
    ) -> Project:
        data = await self._rpc(
            "project_update_metadata",
            {"project_id": project_id, "updates": updates},
        )
        return Project.model_validate(data)

    async def list_escalations(
        self,
        project_id: Optional[str] = None,
        status: Optional[str] = None,
    ) -> dict[str, Any]:
        data = await self._rpc(
            "escalation_list",
            {"project_id": project_id, "status": status},
        )
        return EscalationListResponse.model_validate(data).model_dump(
            mode="json"
        )

    async def list_integrations(
        self,
        status: Optional[str] = None,
        task_id: Optional[str] = None,
        project_id: Optional[str] = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        data = await self._rpc(
            "integration_list",
            {
                "status": status,
                "task_id": task_id,
                "project_id": project_id,
                "limit": limit,
            },
        )
        return IntegrationListResponse.model_validate(data).model_dump(
            mode="json"
        )

    async def integrate_task(
        self, task_id: str, decided_by: str = "operator"
    ) -> Integration:
        data = await self._rpc(
            "task_integrate", {"task_id": task_id, "decided_by": decided_by}
        )
        return Integration.model_validate(data)
