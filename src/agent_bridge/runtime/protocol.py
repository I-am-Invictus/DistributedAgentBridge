"""Runtime transport protocol (Phase 4C).

The versioned JSON contract between the persistent runtime daemon and its
clients (thin MCP servers today, manager integration later). Design rules
(Phase 4C brief §6):

* explicit request/response schemas — every operation has a pydantic params
  model (``extra="forbid"``) and a result model;
* predictable error handling — a closed error taxonomy with a stable HTTP
  status mapping (:data:`HTTP_STATUS_BY_ERROR_CODE`);
* protocol version identification — every envelope carries
  ``protocol_version``; a mismatch is rejected explicitly;
* orchestration operations only — the registry mirrors the MCP tool surface
  1:1. There is no inference proxying and no shell execution endpoint.

Cost-first orchestration (supplementary requirement): this transport moves
compact structured data only — no transcripts, no raw logs, no model
invocations. Every operation is deterministic; none requires LLM inference,
so the runtime remains fully operational without any external model
credentials, subscriptions, or quotas.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import socket
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..adapters.base import WorkerUnavailableError
from ..integration import IntegrationPrecheckError
from ..jobs import JobNotFoundError
from ..manager.models import EscalationRecord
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
from .. import organization as org
from ..organization_projection import ProjectionQuery, ProjectionResult
from ..storage import InvalidTransitionError
from ..taskstore import InvalidTaskTransitionError, TaskConflictError, TaskNotFoundError
from ..tasks import DependencyCycleError
from ..remote_telemetry import collect_remote_host
from ..telemetry import classify_stall, collect_host, collect_inference_endpoint

logger = logging.getLogger(__name__)

#: Bumped whenever the wire contract changes incompatibly. Clients compare it
#: on every response; the daemon rejects requests carrying a different value.
PROTOCOL_VERSION = 1

#: Stable identifier reported by the health endpoint.
RUNTIME_NAME = "agent-bridge-runtime"

# ---------------------------------------------------------------- error codes

ERROR_UNAUTHORIZED = "unauthorized"
ERROR_MALFORMED_REQUEST = "malformed_request"
ERROR_PROTOCOL_VERSION_MISMATCH = "protocol_version_mismatch"
ERROR_UNKNOWN_OPERATION = "unknown_operation"
ERROR_PAYLOAD_TOO_LARGE = "payload_too_large"
ERROR_METHOD_NOT_ALLOWED = "method_not_allowed"
ERROR_INVALID_REQUEST = "invalid_request"
ERROR_NOT_FOUND = "not_found"
ERROR_CONFLICT = "conflict"
ERROR_WORKER_UNAVAILABLE = "worker_unavailable"
ERROR_OWNERSHIP_LOST = "ownership_lost"
ERROR_RUNTIME_NOT_READY = "runtime_not_ready"
ERROR_REQUEST_TIMEOUT = "request_timeout"
ERROR_INTERNAL_ERROR = "internal_error"

#: Closed HTTP status mapping for every error code. Unknown codes default to
#: 500 at the transport layer (never leak a stack trace to the client).
HTTP_STATUS_BY_ERROR_CODE: dict[str, int] = {
    ERROR_UNAUTHORIZED: 401,
    ERROR_MALFORMED_REQUEST: 400,
    ERROR_PROTOCOL_VERSION_MISMATCH: 400,
    ERROR_UNKNOWN_OPERATION: 404,
    ERROR_PAYLOAD_TOO_LARGE: 413,
    ERROR_METHOD_NOT_ALLOWED: 405,
    ERROR_INVALID_REQUEST: 400,
    ERROR_NOT_FOUND: 404,
    ERROR_CONFLICT: 409,
    ERROR_WORKER_UNAVAILABLE: 503,
    ERROR_OWNERSHIP_LOST: 503,
    ERROR_RUNTIME_NOT_READY: 503,
    ERROR_REQUEST_TIMEOUT: 504,
    ERROR_INTERNAL_ERROR: 500,
}


# ------------------------------------------------------------------ envelopes


class RpcRequest(BaseModel):
    """One operation request. ``params`` is validated per operation."""

    model_config = ConfigDict(extra="forbid")

    protocol_version: int
    op: str = Field(min_length=1)
    params: dict[str, Any] = Field(default_factory=dict)


class RpcErrorBody(BaseModel):
    code: str
    message: str


class RpcSuccess(BaseModel):
    ok: bool = True
    protocol_version: int = PROTOCOL_VERSION
    result: Any = None


class RpcFailure(BaseModel):
    ok: bool = False
    protocol_version: int = PROTOCOL_VERSION
    error: RpcErrorBody


class HealthResponse(BaseModel):
    """Liveness + readiness + protocol identification (GET /health)."""

    status: str = "ok"
    protocol_version: int = PROTOCOL_VERSION
    runtime: str = RUNTIME_NAME
    version: str
    pid: int
    ready: bool
    uptime_seconds: float


# ------------------------------------------------------------- params models


class _StrictParams(BaseModel):
    model_config = ConfigDict(extra="forbid")


class WorkerListParams(_StrictParams):
    pass


class WorkerStartParams(_StrictParams):
    task: str = Field(min_length=1)
    repo_path: str = Field(min_length=1)
    worker_id: Optional[str] = None
    metadata: Optional[dict[str, Any]] = None


class JobIdParams(_StrictParams):
    job_id: str = Field(min_length=1)


class WorkerStatusManyParams(_StrictParams):
    job_ids: list[str] = Field(min_length=1)


class WorkerAwaitParams(_StrictParams):
    job_id: str = Field(min_length=1)
    timeout_seconds: float = 20.0


class WorkerEventsParams(_StrictParams):
    since_cursor: int = 0
    kinds: Optional[list[str]] = None
    limit: int = 100


class JobListParams(_StrictParams):
    project_id: Optional[str] = None
    task_id: Optional[str] = None
    worker_id: Optional[str] = None
    state: Optional[str] = None
    cursor: int = Field(default=0, ge=0)
    limit: int = Field(default=100, ge=1, le=500)


class JobListResponse(BaseModel):
    jobs: list[dict[str, Any]] = Field(default_factory=list)
    cursor: int = 0
    has_more: bool = False
    count: int = 0


class TelemetrySnapshotParams(_StrictParams):
    worker_id: Optional[str] = None
    job_id: Optional[str] = None
    since_cursor: int = Field(default=0, ge=0)
    limit: int = Field(default=100, ge=1, le=200)


class TelemetrySnapshotResponse(BaseModel):
    schema_version: int = 1
    collected_at: str
    workers: list[dict[str, Any]] = Field(default_factory=list)
    events: list[dict[str, Any]] = Field(default_factory=list)
    cursor: int = 0
    has_more: bool = False
    nodes: list[dict[str, Any]] = Field(default_factory=list)
    inference: list[dict[str, Any]] = Field(default_factory=list)
    warnings: list[dict[str, Any]] = Field(default_factory=list)
    synchronization: list[dict[str, Any]] = Field(default_factory=list)
    project_progress: list[dict[str, Any]] = Field(default_factory=list)


class ProjectCreateParams(_StrictParams):
    name: str = Field(min_length=1)
    repo_path: str = Field(min_length=1)


class TaskCreateParams(_StrictParams):
    title: str = Field(min_length=1)
    spec: str = Field(min_length=1)
    repo_path: str = Field(min_length=1)
    project_id: Optional[str] = None
    depends_on: Optional[list[str]] = None
    acceptance_criteria: Optional[list[str]] = None
    max_attempts: int = 3
    authorized_files: Optional[list[str]] = None


class TaskListParams(_StrictParams):
    project_id: Optional[str] = None
    state: Optional[str] = None
    limit: int = 100


class TaskGetParams(_StrictParams):
    task_id: str = Field(min_length=1)


class TaskSubmitParams(_StrictParams):
    task_id: str = Field(min_length=1)
    worker_id: Optional[str] = None
    notes: Optional[str] = None


class TaskCancelParams(_StrictParams):
    task_id: str = Field(min_length=1)
    reason: str = "cancelled by user"


class ProjectSetModeParams(_StrictParams):
    project_id: str = Field(min_length=1)
    mode: str = Field(min_length=1)


class BridgeMetricsParams(_StrictParams):
    pass


class BridgeMetricsResponse(BaseModel):
    """The cost-first telemetry snapshot (Phase 4D): maintained counters
    merged with counters derived deterministically from the event log and job
    rows. A plain mapping — no transcripts, no model invocation."""

    counters: dict[str, int] = Field(default_factory=dict)


# ------------------------------------------------- Phase 4E: principal models


class PrincipalPacketSummary(BaseModel):
    """Compact, transport-safe summary of one persisted principal packet.
    Never carries rendered markdown or raw context."""

    packet_id: str
    project_id: str
    kind: str
    status: str = "rendered"
    milestone_id: Optional[str] = None
    escalation_id: Optional[str] = None
    objective: str = ""
    decision_requested: str = ""
    fingerprint: str = ""
    path: Optional[str] = None
    created_at: str = ""
    answered_at: Optional[str] = None


class PrincipalPendingParams(_StrictParams):
    project_id: Optional[str] = None


class PrincipalPendingResponse(BaseModel):
    """Packets awaiting a principal response (status ``rendered``)."""

    packets: list[PrincipalPacketSummary] = Field(default_factory=list)
    count: int = 0


class PrincipalExportParams(_StrictParams):
    kind: str = Field(min_length=1)
    project_id: str = Field(min_length=1)
    milestone_id: Optional[str] = None
    escalation_id: Optional[str] = None
    objective: str = ""
    decision_requested: str = ""
    requirements: Optional[list[str]] = None
    alternatives: Optional[list[str]] = None
    permitted: Optional[list[str]] = None


class PrincipalExportResponse(BaseModel):
    """One freshly rendered packet: summary plus the bounded markdown.
    ``omitted`` reports that context was truncated to fit the cost-policy
    context budget (never silent)."""

    packet_id: str
    fingerprint: str
    kind: str
    project_id: str
    omitted: bool = False
    path: Optional[str] = None
    markdown: str = ""


class PrincipalSubmitParams(_StrictParams):
    packet_id: str = Field(min_length=1)
    #: The principal's response: either the structured JSON object or the
    #: raw text (bare JSON, fenced JSON, or JSON embedded in prose).
    response: Union[dict[str, Any], str]


class PrincipalSubmitResponse(BaseModel):
    """Outcome of one submitted response. Rejections are returned here as
    ``accepted=False`` with a reason — they are boundary outcomes, never
    transport errors."""

    packet_id: str
    response_id: str = ""
    accepted: bool = False
    reason: str = ""
    applied: dict[str, Any] = Field(default_factory=dict)
    failures: list[dict[str, str]] = Field(default_factory=list)


class PrincipalStatusParams(_StrictParams):
    packet_id: Optional[str] = None
    project_id: Optional[str] = None
    status: Optional[str] = None


class PrincipalStatusResponse(BaseModel):
    """One packet's record plus its response (``packet_id`` given), or a
    filtered packet list."""

    packet: Optional[PrincipalPacketSummary] = None
    response: Optional[dict[str, Any]] = None
    packets: list[PrincipalPacketSummary] = Field(default_factory=list)
    count: int = 0


class CostStatusParams(_StrictParams):
    pass


class CostStatusResponse(BaseModel):
    """The effective cost policy, current-period usage with source labels,
    remaining budget, and the honesty note (Phase 4E brief §9/§12)."""

    status: dict[str, Any] = Field(default_factory=dict)


class CostPolicySetParams(_StrictParams):
    key: str = Field(min_length=1)
    #: ``None`` clears the override; a string sets it.
    value: Optional[str] = None


class CostPolicySetResponse(BaseModel):
    """The merged effective policy after the override change."""

    policy: dict[str, Any] = Field(default_factory=dict)


# ------------------------------------------------ Phase 4F.2: operator visibility and safe integration


class ProjectListParams(_StrictParams):
    pass


class V2ChiefRoadmapParams(_StrictParams):
    project_id: str = Field(min_length=1)


class V2ChiefRoadmapResponse(BaseModel):
    project: Project
    milestones: list[dict[str, Any]] = Field(default_factory=list)


class ProjectListResponse(BaseModel):
    """All projects with their metadata (orchestration mode, autonomous
    integration opt-in, verification command) — operator discovery."""

    projects: list[Project] = Field(default_factory=list)
    count: int = 0


class ProjectUpdateMetadataParams(_StrictParams):
    project_id: str = Field(min_length=1)
    #: Closed key set: ``autonomous_integration`` (bool) and
    #: ``verification_command`` (str; empty clears).
    updates: dict[str, Any]


class ProjectProvisionParams(_StrictParams):
    project_id: str = Field(min_length=1)
    delivery_branch: str = Field(pattern=r"^refs/heads/[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
    verification_command: str = ""


class ProjectRegisterParams(_StrictParams):
    name: str = Field(min_length=1)
    repo_path: str = ""
    mode: str = Field(min_length=1)
    delivery_branch: str = Field(pattern=r"^refs/heads/[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
    verification_command: str = ""
    registration_mode: str = "existing"
    managed_repository: bool = False
    managed_repository_root: str = ""


class ProjectIdParams(_StrictParams):
    project_id: str = Field(min_length=1)


class RepositoryRecheckParams(ProjectIdParams):
    request_id: str = Field(min_length=1, max_length=128)


class RepositoryReadinessResponse(BaseModel):
    ready: bool
    repository: str
    delivery_branch: str | None
    revision: str | None = None
    prerequisite: str | None = None
    reason: str | None = None
    recommendation: str | None = None
    dispatch_requested: bool = False


class ProjectDeleteParams(ProjectIdParams):
    remove_history: bool = False
    remove_artifacts: bool = False
    remove_repository: bool = False


class ProjectSetExecutionParams(_StrictParams):
    project_id: str = Field(min_length=1)
    suspended: bool
    reason: str = ""


class V2StartChiefTurnParams(_StrictParams):
    project_id: str = Field(min_length=1)
    request_id: str = Field(min_length=1, max_length=128)
    instruction: str = Field(min_length=1, max_length=12000)


class V2ActivationStatusParams(_StrictParams):
    activation_id: str = Field(min_length=1)


class V2ActivationRetryParams(_StrictParams):
    activation_id: str = Field(min_length=1)
    project_id: str | None = None
    request_id: str | None = Field(default=None, min_length=1, max_length=128)
    operator_note: str = Field(default="", max_length=1800)
    recover_checkpoint: bool = False


class V2ActivationReconcileParams(_StrictParams):
    activation_id: str = Field(min_length=1)
    project_id: str | None = None
    request_id: str = Field(min_length=1, max_length=128)
    authorization: str = Field(min_length=1, max_length=64)
    expected_status: str = Field(min_length=1, max_length=32)
    responsibility_id: Optional[str] = None
    expected_responsibility_revision: Optional[int] = Field(default=None, ge=0)


class V2ActivationListParams(_StrictParams):
    project_id: Optional[str] = None
    principal_id: Optional[str] = None
    status: Optional[str] = None
    limit: int = Field(default=100, ge=1, le=500)


class V2ActivationListResponse(BaseModel):
    activations: list[dict[str, Any]] = Field(default_factory=list)
    count: int = 0


class V2ActivationResponse(BaseModel):
    activation: dict[str, Any] = Field(default_factory=dict)
    reconciliation: Optional[dict[str, Any]] = None


class V2ActivationStopParams(_StrictParams):
    activation_id: str = Field(min_length=1)


class V2ActivationEnableParams(_StrictParams):
    project_id: str = Field(min_length=1)
    enabled: bool


class EscalationListParams(_StrictParams):
    project_id: Optional[str] = None
    status: Optional[str] = None


class EscalationListResponse(BaseModel):
    """Escalation records, oldest first (operator visibility)."""

    escalations: list[EscalationRecord] = Field(default_factory=list)
    count: int = 0


class IntegrationListParams(_StrictParams):
    status: Optional[str] = None
    task_id: Optional[str] = None
    project_id: Optional[str] = None
    limit: int = Field(default=100, ge=1, le=500)


class IntegrationListResponse(BaseModel):
    """Integration records, newest first — requests, outcomes, and the
    executor's evidence (worker commit, review binding, verification,
    failure class, rollback reference)."""

    integrations: list[Integration] = Field(default_factory=list)
    count: int = 0


class TaskIntegrateParams(_StrictParams):
    task_id: str = Field(min_length=1)
    #: The identity authorizing this integration execution (re-checked
    #: against the integration authorization policy at execution time).
    decided_by: str = Field(default="operator", min_length=1)


# ----------------------------------------------------------------- handlers


async def _op_worker_list(service: Any, params: WorkerListParams) -> WorkerListResponse:
    result = service.list_workers()
    if inspect.isawaitable(result):
        result = await result
    return result


async def _op_worker_start(service: Any, params: WorkerStartParams) -> JobStartedResponse:
    return await service.start_job(
        task=params.task,
        repo_path=params.repo_path,
        worker_id=params.worker_id,
        metadata=params.metadata,
    )


async def _op_worker_status(service: Any, params: JobIdParams) -> JobStatusResponse:
    return await service.job_status(params.job_id)


async def _op_worker_result(service: Any, params: JobIdParams) -> JobResultResponse:
    return await service.job_result(params.job_id)


async def _op_worker_cancel(service: Any, params: JobIdParams) -> CancelResponse:
    return await service.cancel_job(params.job_id)


async def _op_worker_status_many(
    service: Any, params: WorkerStatusManyParams
) -> JobStatusManyResponse:
    return await service.job_status_many(params.job_ids)


async def _op_worker_await(service: Any, params: WorkerAwaitParams) -> JobAwaitResponse:
    return await service.job_await(params.job_id, timeout_seconds=params.timeout_seconds)


async def _op_worker_events(
    service: Any, params: WorkerEventsParams
) -> EventBatchResponse:
    return await service.worker_events(
        since_cursor=params.since_cursor, kinds=params.kinds, limit=params.limit
    )


async def _op_job_list(service: Any, params: JobListParams) -> JobListResponse:
    result = await service.list_jobs(
        offset=params.cursor, limit=params.limit, worker_id=params.worker_id,
        project_id=params.project_id, state=params.state, task_id=params.task_id,
    )
    return JobListResponse.model_validate(result)


async def _op_telemetry_snapshot(service: Any, params: TelemetrySnapshotParams) -> TelemetrySnapshotResponse:
    batch = await service.worker_events(since_cursor=params.since_cursor, limit=params.limit)
    jobs = await service.list_jobs(limit=200, worker_id=params.worker_id)
    active = [j for j in jobs["jobs"]
              if j["state"] in {"ASSIGNED", "RUNNING", "CANCEL_REQUESTED"}
              and (not params.job_id or j["job_id"] == params.job_id)]
    workers: dict[str, dict[str, Any]] = {}
    for job in active:
        if not job.get("worker_id"):
            continue
        workers.setdefault(job["worker_id"], {"worker_id": job["worker_id"], "job_id": job["job_id"], "session_id": job.get("session_id"), "last_activity": job.get("last_activity"), "activity": job.get("status_message") or job.get("description"), "phase": "execution" if job["state"] == "RUNNING" else job["state"].lower(), "tools": {"current": None, "last_success": None, "last_failure": None, "successful": None, "failed": None}, "inference": {"state": "unknown", "attribution": "unavailable"}, "progress": dict(job.get("progress") or {}, last_activity=job.get("last_activity")), "timeline": []})
    for event in batch.events:
        if event.kind != "telemetry.activity" or not isinstance(event.payload, dict):
            continue
        record = event.payload
        wid = record.get("worker_id")
        if wid and (not params.worker_id or wid == params.worker_id):
            workers[str(wid)] = record
    endpoints = {}
    config = getattr(service, "config", None)
    for worker in getattr(config, "workers", []):
        endpoint = getattr(worker, "inference_endpoint", None)
        if endpoint and endpoint not in endpoints:
            endpoints[endpoint] = collect_inference_endpoint(endpoint)
    host = collect_host(socket.gethostname())
    nodes = [{"hostname": host["hostname"], "status": host["status"],
              "last_update": host["observed_at"], "cpu": host.get("cpu_percent"),
              "memory": host.get("memory_percent"),
              "available_memory_bytes": host.get("memory_available_bytes"),
              "disk": host.get("disk_percent"),
              "temperature": (max(host.get("thermal", {}).values(), default=None) or
                              host.get("gpu", {}).get("temperature_celsius")),
              "gpu": host.get("gpu", {}).get("raw_fields", {}).get("GR3D_FREQ"),
              "power": (host.get("gpu", {}).get("power_mw", 0) / 1000
                        if host.get("gpu", {}).get("power_mw") is not None else None),
              "source": host.get("source")}]
    remote_url = os.environ.get("HOST_TELEMETRY_URL", "")
    remote = collect_remote_host(remote_url, os.environ.get("HOST_TELEMETRY_TOKEN", ""))
    if remote.get("status") != "unconfigured":
        nodes.append({"hostname": remote.get("hostname", "remote"), "status": remote.get("status"),
                      "last_update": remote.get("observed_at"), "cpu": remote.get("cpu_percent"),
                      "memory": remote.get("memory_percent"),
                      "available_memory_bytes": remote.get("memory_available_bytes"),
                      "disk": remote.get("disk_percent"),
                      "temperature": (max(remote.get("thermal", {}).values(), default=None) or
                                      remote.get("gpu", {}).get("temperature_celsius")),
                      "gpu": remote.get("gpu", {}).get("raw_fields", {}).get("GR3D_FREQ"),
                      "power": (remote.get("gpu", {}).get("power_mw", 0) / 1000
                                if remote.get("gpu", {}).get("power_mw") is not None else None),
                      "source": "authenticated_remote_collector",
                      "reason": remote.get("reason")})
    warnings = []
    for job in jobs["jobs"]:
        activity = workers.get(job.get("worker_id"))
        warning = classify_stall(job, activity)
        if warning:
            warnings.append(dict(warning, worker_id=job.get("worker_id"), job_id=job.get("job_id")))
    tasks = service.list_tasks(limit=500).tasks
    task_by_id = {task.task_id: task for task in tasks}
    synchronization = []
    for job in jobs["jobs"]:
        task = task_by_id.get(job.get("task_id"))
        if job["state"] in {"RUNNING", "ASSIGNED"} and not job.get("worker_id"):
            synchronization.append({"kind": "job_without_worker", "job_id": job["job_id"], "severity": "warning"})
        if task and job["state"] == "COMPLETED" and task.state.value in {"RUNNING", "QUEUED"}:
            synchronization.append({"kind": "completed_job_task_not_advanced", "job_id": job["job_id"], "task_id": task.task_id, "severity": "info"})
        if task and task.state.value == "COMPLETED" and job["state"] != "COMPLETED":
            synchronization.append({"kind": "completed_task_nonterminal_job", "job_id": job["job_id"], "task_id": task.task_id, "severity": "warning"})
    progress: dict[str, dict[str, int]] = {}
    for task in tasks:
        if not task.project_id: continue
        row = progress.setdefault(task.project_id, {"total": 0, "completed": 0, "verified": 0, "integrated": 0})
        row["total"] += 1
        if task.state.value == "COMPLETED": row["completed"] += 1
        if task.state.value in {"AWAITING_INTEGRATION", "COMPLETED"}: row["verified"] += 1
        if task.state.value == "COMPLETED": row["integrated"] += 1
    project_progress = [dict(values, project_id=project_id,
                             calculation="task-state counts; not remaining-effort estimate")
                        for project_id, values in progress.items()]
    return TelemetrySnapshotResponse(schema_version=1, collected_at=__import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(), workers=list(workers.values()), events=[e.model_dump(mode="json") for e in batch.events], cursor=batch.cursor, has_more=batch.has_more, nodes=nodes, inference=[dict(v, endpoint=k) for k, v in endpoints.items()], warnings=warnings, synchronization=synchronization, project_progress=project_progress)


async def _op_project_create(service: Any, params: ProjectCreateParams) -> Project:
    result = service.create_project(name=params.name, repo_path=params.repo_path)
    if inspect.isawaitable(result):
        result = await result
    return result


async def _op_task_create(service: Any, params: TaskCreateParams) -> Task:
    result = service.create_task(**params.model_dump())
    if inspect.isawaitable(result):
        result = await result
    return result


async def _op_task_list(service: Any, params: TaskListParams) -> TaskListResponse:
    result = service.list_tasks(
        project_id=params.project_id, state=params.state, limit=params.limit
    )
    if inspect.isawaitable(result):
        result = await result
    return result


async def _op_task_get(service: Any, params: TaskGetParams) -> Task:
    result = service.get_task(params.task_id)
    if inspect.isawaitable(result):
        result = await result
    return result


async def _op_task_submit(service: Any, params: TaskSubmitParams) -> TaskSubmitResponse:
    return await service.submit_task(
        task_id=params.task_id, worker_id=params.worker_id, notes=params.notes
    )


async def _op_task_cancel(service: Any, params: TaskCancelParams) -> Task:
    return await service.cancel_task(params.task_id, reason=params.reason)


async def _op_project_set_mode(
    service: Any, params: ProjectSetModeParams
) -> Project:
    result = service.set_project_mode(
        project_id=params.project_id, mode=params.mode
    )
    if inspect.isawaitable(result):
        result = await result
    return result


async def _op_bridge_metrics(
    service: Any, params: BridgeMetricsParams
) -> BridgeMetricsResponse:
    result = service.bridge_metrics()
    if inspect.isawaitable(result):
        result = await result
    return BridgeMetricsResponse(counters=dict(result))


# ------------------------------------------------- Phase 4E: principal handlers


async def _op_principal_pending(
    service: Any, params: PrincipalPendingParams
) -> PrincipalPendingResponse:
    result = service.principal_pending(project_id=params.project_id)
    if inspect.isawaitable(result):
        result = await result
    return PrincipalPendingResponse.model_validate(result)


async def _op_principal_export(
    service: Any, params: PrincipalExportParams
) -> PrincipalExportResponse:
    result = service.principal_export(
        params.kind,
        params.project_id,
        milestone_id=params.milestone_id,
        escalation_id=params.escalation_id,
        objective=params.objective,
        decision_requested=params.decision_requested,
        requirements=params.requirements,
        alternatives=params.alternatives,
        permitted=params.permitted,
    )
    if inspect.isawaitable(result):
        result = await result
    return PrincipalExportResponse.model_validate(result)


async def _op_principal_submit(
    service: Any, params: PrincipalSubmitParams
) -> PrincipalSubmitResponse:
    result = service.principal_submit(params.packet_id, params.response)
    if inspect.isawaitable(result):
        result = await result
    return PrincipalSubmitResponse.model_validate(result)


async def _op_principal_status(
    service: Any, params: PrincipalStatusParams
) -> PrincipalStatusResponse:
    result = service.principal_status(
        packet_id=params.packet_id,
        project_id=params.project_id,
        status=params.status,
    )
    if inspect.isawaitable(result):
        result = await result
    return PrincipalStatusResponse.model_validate(result)


async def _op_cost_status(
    service: Any, params: CostStatusParams
) -> CostStatusResponse:
    result = service.cost_status()
    if inspect.isawaitable(result):
        result = await result
    return CostStatusResponse(status=dict(result))


async def _op_cost_policy_set(
    service: Any, params: CostPolicySetParams
) -> CostPolicySetResponse:
    result = service.cost_policy_set(key=params.key, value=params.value)
    if inspect.isawaitable(result):
        result = await result
    return CostPolicySetResponse(policy=dict(result))


# ------------------------------------------- Phase 4F.2 handlers (visibility + integration)


async def _op_project_list(
    service: Any, params: ProjectListParams
) -> ProjectListResponse:
    result = service.list_projects()
    if inspect.isawaitable(result):
        result = await result
    return ProjectListResponse.model_validate(result)


async def _op_project_update_metadata(
    service: Any, params: ProjectUpdateMetadataParams
) -> Project:
    result = service.update_project_metadata(
        project_id=params.project_id, updates=params.updates
    )
    if inspect.isawaitable(result):
        result = await result
    return Project.model_validate(result)


async def _op_project_provision(service: Any, params: ProjectProvisionParams) -> Project:
    result = service.provision_project(
        project_id=params.project_id,
        delivery_branch=params.delivery_branch,
        verification_command=params.verification_command,
    )
    if inspect.isawaitable(result):
        result = await result
    return Project.model_validate(result)


async def _op_project_register(service: Any, params: ProjectRegisterParams, principal: Any) -> Project:
    if principal.role != "product_owner":
        raise PermissionError("project registration requires a product owner")
    result = service.register_project(
        name=params.name,
        repo_path=params.repo_path,
        mode=params.mode,
        delivery_branch=params.delivery_branch,
        verification_command=params.verification_command,
        owner_principal_id=principal.principal_id,
        registration_mode=params.registration_mode,
        managed_repository=params.managed_repository,
        managed_repository_root=params.managed_repository_root,
    )
    if inspect.isawaitable(result):
        result = await result
    return Project.model_validate(result)


async def _op_v2_recheck_repository(service, params, principal):
    from ..repository_readiness import RepositoryNotReady, repository_readiness

    if not service._is_owner or not service._check_ownership():
        raise OwnershipLostError("runtime ownership required for repository recheck")

    def effect(project):
        if project.metadata.get("unregistered"):
            raise org.OrganizationConflict("project is unregistered")
        try:
            _, result = repository_readiness(project.repo_path, project.metadata.get("integration_target_branch"),
                                             isolated=service.secure_execution is not None)
        except RepositoryNotReady as exc:
            result = exc.result
        result["dispatch_requested"] = bool(result["ready"] and project.metadata.get("activation_enabled")
                                             and not project.metadata.get("execution_suspended"))
        service.organization._audit(principal, params, "repository.readiness_checked", "project", project.project_id,
                                    **result)
        return RepositoryReadinessResponse(**result)

    result = service.organization._mutate("recheck_repository", principal, "product_owner", params, effect,
                                          allow_suspended=True, notify=False)
    if result["dispatch_requested"]:
        service.live.wakeup()
    return result


async def _op_project_unregister(service: Any, params: ProjectIdParams, principal: Any) -> Project:
    if principal.role != "product_owner":
        raise PermissionError("project lifecycle requires a product owner")
    result = service.unregister_project(params.project_id, principal.principal_id)
    return Project.model_validate(result)


async def _op_project_delete(service: Any, params: ProjectDeleteParams, principal: Any) -> Project:
    if principal.role != "product_owner":
        raise PermissionError("project lifecycle requires a product owner")
    result = service.delete_project(
        params.project_id,
        remove_history=params.remove_history,
        remove_artifacts=params.remove_artifacts,
        remove_repository=params.remove_repository,
        owner_principal_id=principal.principal_id,
    )
    return Project.model_validate(result)


async def _op_project_set_execution(
    service: Any, params: ProjectSetExecutionParams
) -> Project:
    result = service.set_project_execution(
        project_id=params.project_id,
        suspended=params.suspended,
        reason=params.reason,
    )
    if inspect.isawaitable(result):
        result = await result
    return Project.model_validate(result)


async def _op_v2_start_chief_turn(service: Any, params: V2StartChiefTurnParams, principal: Any) -> V2ActivationResponse:
    result = await service.live.start_chief_turn(
        principal, project_id=params.project_id, request_id=params.request_id,
        instruction=params.instruction,
    )
    return V2ActivationResponse(activation=result.model_dump(mode="json"))


async def _op_v2_activation_status(service: Any, params: V2ActivationStatusParams, principal: Any) -> V2ActivationResponse:
    activation = service.live.status(params.activation_id)
    from .identity import authorize
    authorize(principal, roles=frozenset({"product_owner", "chief_engineer", "engineering_manager", "worker", "runtime_service"}), project_id=activation.project_id)
    return V2ActivationResponse(activation=activation.model_dump(mode="json"))


async def _op_v2_activation_retry(service: Any, params: V2ActivationRetryParams, principal: Any) -> V2ActivationResponse:
    activation = service.live.status(params.activation_id)
    if params.project_id is not None and activation.project_id != params.project_id:
        raise KeyError("activation not found in project")
    from .identity import authorize
    authorize(principal, roles=frozenset({"product_owner", "runtime_service"}), project_id=activation.project_id)
    result = await service.live.retry_failed_activation(principal, params.activation_id,
                                                        operator_note=params.operator_note,
                                                         recover_checkpoint=params.recover_checkpoint,
                                                         request_id=params.request_id)
    return V2ActivationResponse(activation=result.model_dump(mode="json"))


async def _op_v2_activation_reconcile(service: Any, params: V2ActivationReconcileParams, principal: Any) -> V2ActivationResponse:
    activation = service.live.status(params.activation_id)
    if params.project_id is not None and activation.project_id != params.project_id:
        raise KeyError("activation not found in project")
    from .identity import authorize
    authorize(principal, roles=frozenset({"product_owner", "runtime_service"}), project_id=activation.project_id)
    result, reconciliation = await service.live.reconcile_ambiguous(
        principal, params.activation_id, request_id=params.request_id,
        authorization=params.authorization, expected_status=params.expected_status,
        responsibility_id=params.responsibility_id,
        expected_responsibility_revision=params.expected_responsibility_revision,
    )
    return V2ActivationResponse(activation=result.model_dump(mode="json"), reconciliation=reconciliation)


async def _op_v2_activation_list(service: Any, params: V2ActivationListParams, principal: Any) -> V2ActivationListResponse:
    from .identity import authorize
    if params.project_id is not None:
        authorize(principal, roles=frozenset({"product_owner", "chief_engineer", "engineering_manager", "worker", "runtime_service"}), project_id=params.project_id)
    rows = service.live.list(project_id=params.project_id, principal_id=params.principal_id, status=params.status, limit=params.limit)
    if params.project_id is None and principal.role != "runtime_service":
        rows = [row for row in rows if row.project_id in principal.projects]
    records = [row.model_dump(mode='json') for row in rows]
    if params.project_id is not None and getattr(service, 'secure_execution', None) is not None:
        events = service.store.connection.execute(
            "SELECT payload FROM events WHERE project_id = ? AND kind = 'v2.chief.input' ORDER BY id DESC LIMIT 500",
            (params.project_id,),
        )
        instructions = {data['activation_id']: data['instruction'] for (payload,) in events
                        if (data := json.loads(payload)).get('activation_id') and 'instruction' in data}
        for record in records:
            if record['activation_id'] in instructions:
                record['instruction'] = instructions[record['activation_id']]
    if params.project_id is not None and principal.role == "product_owner" and records:
        from ..organization_live import CORRECTION_LIMIT, CORRECTION_ORIGIN
        ids = [record["activation_id"] for record in records]
        placeholders = ",".join("?" for _ in ids)
        receipts = {
            row["activation_id"]: {"action_kind": row["action_kind"], "status": row["status"],
                                   "error": row["error"], "result": json.loads(row["result"]) if row["result"] else None}
            for row in service.store.connection.execute(
                "SELECT activation_id, action_kind, status, error, result FROM v2_action_receipts "
                f"WHERE project_id = ? AND activation_id IN ({placeholders})", (params.project_id, *ids))
        }
        origins = [CORRECTION_ORIGIN + aid for aid in ids]
        corrections = {}
        for row in service.store.connection.execute(
            "SELECT a.origin_id, a.origin_revision, a.status, r.status AS action_status "
            "FROM v2_activations a LEFT JOIN v2_action_receipts r ON r.action_id = a.activation_id || ':0' "
            f"WHERE a.project_id = ? AND a.origin_id IN ({placeholders}) AND a.origin_revision BETWEEN 1 AND ? "
            "ORDER BY a.origin_revision", (params.project_id, *origins, CORRECTION_LIMIT),
        ):
            corrections[row["origin_id"]] = row
        for record in records:
            record["action_receipt"] = receipts.get(record["activation_id"])
            reconciliation = service.store.connection.execute(
                "SELECT reconciliation_id, request_id, operator_id, expected_status, "
                "checks, evidence_digest, status, outcome, created_at, updated_at "
                "FROM v2_activation_reconciliations WHERE activation_id = ? "
                "ORDER BY created_at DESC LIMIT 1", (record["activation_id"],)
            ).fetchone()
            if reconciliation is not None:
                record["reconciliation"] = {
                    key: (json.loads(reconciliation[key]) if key == "checks" else reconciliation[key])
                    for key in reconciliation.keys()
                }
        for row, record in zip(rows, records, strict=True):
            record["recovery"] = service.live.recovery_options(row)
        for record in records:
            if attempt := corrections.get(CORRECTION_ORIGIN + record["activation_id"]):
                number, execution, action = attempt["origin_revision"], attempt["status"], attempt["action_status"]
            elif record["origin_id"].startswith(CORRECTION_ORIGIN) and 1 <= record["origin_revision"] <= CORRECTION_LIMIT:
                number, execution = record["origin_revision"], record["status"]
                action = (record["action_receipt"] or {}).get("status")
            else:
                continue
            state = ("successful" if action == "applied" else
                     "correcting" if execution in {"claimed", "sending"} else
                     "exhausted" if action == "rejected" and number == CORRECTION_LIMIT else
                     "execution_blocked" if execution != "completed" else "blocked")
            record["action_correction"] = {"state": state, "attempt": number, "limit": CORRECTION_LIMIT}
    return V2ActivationListResponse(activations=records, count=len(rows))


class V2ExecutionRolesParams(_StrictParams):
    project_id: str


class V2ExecutionRolesResponse(BaseModel):
    roles: list[dict[str, Any]]


async def _op_v2_execution_roles(service: Any, params: V2ExecutionRolesParams, principal: Any) -> V2ExecutionRolesResponse:
    from .identity import authorize

    authorize(principal, roles=frozenset({'product_owner', 'runtime_service'}), project_id=params.project_id)
    secure = getattr(service, 'secure_execution', None)
    roles = []
    if secure is not None:
        for principal_id, config in secure.roles.items():
            binding = service.organization._principals[principal_id]
            if params.project_id in binding.projects:
                roles.append({'principal_id': principal_id, 'role': binding.role,
                              'worker_slot': config.worker_slot, 'model': config.model,
                              'endpoint_key': config.endpoint_key, 'inference_host': config.inference_host})
    return V2ExecutionRolesResponse(roles=roles)


async def _op_v2_visible_projects(service: Any, params: ProjectListParams, principal: Any) -> ProjectListResponse:
    if principal.role != 'product_owner':
        raise PermissionError('project portfolio requires a Product Owner')
    projects = [project for project in service.task_store.list_projects()
                if project.project_id in principal.projects and not (project.metadata or {}).get('unregistered')]
    return ProjectListResponse(projects=projects, count=len(projects))


async def _op_v2_stop_activation(service: Any, params: V2ActivationStopParams, principal: Any) -> V2ActivationResponse:
    result = await service.live.stop(principal, params.activation_id)
    return V2ActivationResponse(activation=result.model_dump(mode="json"))


async def _op_v2_set_activation_enabled(service: Any, params: V2ActivationEnableParams, principal: Any) -> Project:
    return Project.model_validate(service.live.set_activation_enabled(principal, params.project_id, params.enabled))


async def _op_escalation_list(
    service: Any, params: EscalationListParams
) -> EscalationListResponse:
    result = service.list_escalations(
        project_id=params.project_id, status=params.status
    )
    if inspect.isawaitable(result):
        result = await result
    return EscalationListResponse.model_validate(result)


async def _op_integration_list(
    service: Any, params: IntegrationListParams
) -> IntegrationListResponse:
    result = service.list_integrations(
        status=params.status,
        task_id=params.task_id,
        project_id=params.project_id,
        limit=params.limit,
    )
    if inspect.isawaitable(result):
        result = await result
    return IntegrationListResponse.model_validate(result)


async def _op_task_integrate(service: Any, params: TaskIntegrateParams) -> Integration:
    # Blocking git work runs off the event loop inside the service; the
    # executor serializes concurrent executions through its internal lock.
    result = await service.integrate_task(
        params.task_id, decided_by=params.decided_by
    )
    return Integration.model_validate(result)


# ------------------------------------------------------------------ registry


@dataclass(frozen=True)
class OperationSpec:
    """One runtime operation: name, params schema, result schema, handler."""

    name: str
    params_model: type[BaseModel]
    result_model: type[BaseModel]
    handler: Callable[..., Awaitable[Any]]
    principal_bound: bool = False


async def _op_v2_chief_roadmap(service: Any, params: V2ChiefRoadmapParams, principal: Any) -> V2ChiefRoadmapResponse:
    from .identity import authorize
    authorize(principal, roles=frozenset({"chief_engineer"}), project_id=params.project_id)
    project = service.task_store.get_project(params.project_id)
    if project is None:
        raise KeyError("unknown project")
    milestones = service.task_store.list_milestones(params.project_id)
    return V2ChiefRoadmapResponse(project=project, milestones=[m.model_dump(mode="json") for m in milestones])


async def _op_v2_manager_project(service: Any, params: V2ChiefRoadmapParams, principal: Any) -> V2ChiefRoadmapResponse:
    from .identity import authorize
    authorize(principal, roles=frozenset({"engineering_manager"}), project_id=params.project_id)
    project = service.task_store.get_project(params.project_id)
    if project is None:
        raise KeyError("unknown project")
    return V2ChiefRoadmapResponse(project=project)


def _organization_operation(name, params_model, result_model):
    async def handler(service, params, principal):
        if service._is_owner and not service._check_ownership():
            raise OwnershipLostError("runtime ownership lost")
        return result_model.model_validate(getattr(service.organization, name)(principal, params))

    return OperationSpec(f"v2_{name}", params_model, result_model, handler, principal_bound=True)


async def _op_v2_run_integration(service, params, principal):
    if not service._is_owner or not service._check_ownership():
        raise OwnershipLostError("runtime ownership required for verified integration")
    return await asyncio.to_thread(service.organization.run_integration, principal, params,
                                   ownership_guard=lambda: service._is_owner and service._check_ownership())


_OPERATION_SPECS: tuple[OperationSpec, ...] = (
    _organization_operation("create_milestone", org.CreateMilestone, org.MilestoneResult),
    _organization_operation("advance_milestone", org.AdvanceMilestone, org.MilestoneResult),
    _organization_operation("recover_planning", org.RecoverPlanning, org.MilestoneResult),
    _organization_operation("set_suspension", org.SetSuspension, Project),
    _organization_operation("acknowledge_responsibility", org.ResponsibilityMutation, org.Responsibility),
    _organization_operation("transfer_responsibility", org.TransferResponsibility, org.Responsibility),
    _organization_operation("cancel_responsibility", org.CancelResponsibility, org.Responsibility),
    _organization_operation("start_execution", org.StartExecution, org.ExecutionResult),
    _organization_operation("submit_deliverable", org.SubmitDeliverable, org.SubmissionResult),
    _organization_operation("review_deliverable", org.ReviewDeliverable, org.ReviewResult),
    _organization_operation("grant_correction_revision", org.GrantCorrectionRevision, Task),
    _organization_operation("refer_responsibility", org.ReferResponsibility, org.Communication),
    _organization_operation("retry_delivery", org.RetryDelivery, org.DeliveryRetryReceipt),
    _organization_operation("responsibility_queue", org.QueueQuery, org.QueueResult),
    _organization_operation("accepted_deliverables", org.ConsolidationQuery, org.ConsolidationResult),
    _organization_operation("consolidate_deliverables", org.ConsolidateDeliverables, org.ConsolidationCommitResult),
    _organization_operation("chief_review_package", org.PackageQuery, org.PackageReadResult),
    _organization_operation("review_consolidation", org.ReviewConsolidation, org.ChiefReviewResult),
    _organization_operation("verify_milestone", org.VerifyMilestone, org.VerificationResult),
    _organization_operation("accept_milestone", org.AcceptanceMutation, org.AcceptanceResult),
    _organization_operation("correct_milestone", org.AcceptanceMutation, org.AcceptanceResult),
    _organization_operation("send_communication", org.SendCommunication, org.Communication),
    _organization_operation("deliver_communication", org.DeliverCommunication, org.Communication),
    _organization_operation("acknowledge_communication", org.AcknowledgeCommunication, org.Communication),
    _organization_operation("communication_list", org.CommunicationListQuery, org.CommunicationListResult),
    _organization_operation("role_context", org.ContextQuery, org.RoleContext),
    _organization_operation("project_projection", ProjectionQuery, ProjectionResult),
    OperationSpec("v2_recheck_repository", RepositoryRecheckParams, RepositoryReadinessResponse,
                  _op_v2_recheck_repository, principal_bound=True),
    _organization_operation("request_integration", org.RequestIntegration, org.VerifiedIntegrationResult),
    _organization_operation("configure_integration", org.ConfigureIntegration, Project),
    _organization_operation("integration_status", org.IntegrationQuery, org.VerifiedIntegrationResult),
    OperationSpec("v2_run_integration", org.RunIntegration, org.VerifiedIntegrationResult,
                  _op_v2_run_integration, principal_bound=True),
    OperationSpec("v2_chief_roadmap", V2ChiefRoadmapParams, V2ChiefRoadmapResponse, _op_v2_chief_roadmap, principal_bound=True),
    OperationSpec("v2_manager_project", V2ChiefRoadmapParams, V2ChiefRoadmapResponse, _op_v2_manager_project, principal_bound=True),
    OperationSpec("worker_list", WorkerListParams, WorkerListResponse, _op_worker_list),
    OperationSpec("worker_start", WorkerStartParams, JobStartedResponse, _op_worker_start),
    OperationSpec("worker_status", JobIdParams, JobStatusResponse, _op_worker_status),
    OperationSpec("worker_result", JobIdParams, JobResultResponse, _op_worker_result),
    OperationSpec("worker_cancel", JobIdParams, CancelResponse, _op_worker_cancel),
    OperationSpec(
        "worker_status_many",
        WorkerStatusManyParams,
        JobStatusManyResponse,
        _op_worker_status_many,
    ),
    OperationSpec(
        "worker_await", WorkerAwaitParams, JobAwaitResponse, _op_worker_await
    ),
    OperationSpec(
        "worker_events", WorkerEventsParams, EventBatchResponse, _op_worker_events
    ),
    OperationSpec("job_list", JobListParams, JobListResponse, _op_job_list),
    OperationSpec("telemetry_snapshot", TelemetrySnapshotParams, TelemetrySnapshotResponse, _op_telemetry_snapshot),
    OperationSpec(
        "project_create", ProjectCreateParams, Project, _op_project_create
    ),
    OperationSpec("task_create", TaskCreateParams, Task, _op_task_create),
    OperationSpec("task_list", TaskListParams, TaskListResponse, _op_task_list),
    OperationSpec("task_get", TaskGetParams, Task, _op_task_get),
    OperationSpec(
        "task_submit", TaskSubmitParams, TaskSubmitResponse, _op_task_submit
    ),
    OperationSpec("task_cancel", TaskCancelParams, Task, _op_task_cancel),
    OperationSpec(
        "project_set_mode",
        ProjectSetModeParams,
        Project,
        _op_project_set_mode,
    ),
    OperationSpec(
        "bridge_metrics",
        BridgeMetricsParams,
        BridgeMetricsResponse,
        _op_bridge_metrics,
    ),
    # Phase 4E: principal-engineer interface + cost-first controls. The
    # registry mirrors the MCP tool surface 1:1 (22 operations).
    OperationSpec(
        "principal_pending",
        PrincipalPendingParams,
        PrincipalPendingResponse,
        _op_principal_pending,
    ),
    OperationSpec(
        "principal_export",
        PrincipalExportParams,
        PrincipalExportResponse,
        _op_principal_export,
    ),
    OperationSpec(
        "principal_submit",
        PrincipalSubmitParams,
        PrincipalSubmitResponse,
        _op_principal_submit,
    ),
    OperationSpec(
        "principal_status",
        PrincipalStatusParams,
        PrincipalStatusResponse,
        _op_principal_status,
    ),
    OperationSpec(
        "cost_status", CostStatusParams, CostStatusResponse, _op_cost_status
    ),
    OperationSpec(
        "cost_policy_set",
        CostPolicySetParams,
        CostPolicySetResponse,
        _op_cost_policy_set,
    ),
    # Phase 4F.2: operator visibility + safe integration execution. The
    # registry mirrors the MCP tool surface 1:1 (27 operations).
    OperationSpec(
        "project_list", ProjectListParams, ProjectListResponse, _op_project_list
    ),
    OperationSpec(
        "project_update_metadata",
        ProjectUpdateMetadataParams,
        Project,
        _op_project_update_metadata,
    ),
    OperationSpec(
        "project_provision", ProjectProvisionParams, Project, _op_project_provision
    ),
    OperationSpec(
        "project_register", ProjectRegisterParams, Project, _op_project_register,
        principal_bound=True,
    ),
    OperationSpec("project_unregister", ProjectIdParams, Project, _op_project_unregister, principal_bound=True),
    OperationSpec("project_delete", ProjectDeleteParams, Project, _op_project_delete, principal_bound=True),
    OperationSpec("project_purge", ProjectDeleteParams, Project, _op_project_delete, principal_bound=True),
    OperationSpec(
        "project_set_execution",
        ProjectSetExecutionParams,
        Project,
        _op_project_set_execution,
    ),
    OperationSpec("v2_start_chief_turn", V2StartChiefTurnParams, V2ActivationResponse, _op_v2_start_chief_turn, principal_bound=True),
    OperationSpec("v2_activation_status", V2ActivationStatusParams, V2ActivationResponse, _op_v2_activation_status, principal_bound=True),
    OperationSpec("v2_activation_retry", V2ActivationRetryParams, V2ActivationResponse, _op_v2_activation_retry, principal_bound=True),
    OperationSpec("v2_activation_reconcile", V2ActivationReconcileParams, V2ActivationResponse, _op_v2_activation_reconcile, principal_bound=True),
    OperationSpec("v2_activation_list", V2ActivationListParams, V2ActivationListResponse, _op_v2_activation_list, principal_bound=True),
    OperationSpec('v2_execution_roles', V2ExecutionRolesParams, V2ExecutionRolesResponse, _op_v2_execution_roles, principal_bound=True),
    OperationSpec('v2_visible_projects', ProjectListParams, ProjectListResponse, _op_v2_visible_projects, principal_bound=True),
    OperationSpec("v2_stop_activation", V2ActivationStopParams, V2ActivationResponse, _op_v2_stop_activation, principal_bound=True),
    OperationSpec("v2_set_activation_enabled", V2ActivationEnableParams, Project, _op_v2_set_activation_enabled, principal_bound=True),
    OperationSpec(
        "escalation_list",
        EscalationListParams,
        EscalationListResponse,
        _op_escalation_list,
    ),
    OperationSpec(
        "integration_list",
        IntegrationListParams,
        IntegrationListResponse,
        _op_integration_list,
    ),
    OperationSpec(
        "task_integrate", TaskIntegrateParams, Integration, _op_task_integrate
    ),
)

#: The complete operation surface, keyed by name. Mirrors the MCP tool names
#: 1:1; clients translate tool calls into operations without redefinition.
OPERATIONS: dict[str, OperationSpec] = {spec.name: spec for spec in _OPERATION_SPECS}


# ---------------------------------------------------------- error translation


def _key_error_message(exc: KeyError) -> str:
    arg = exc.args[0] if exc.args else None
    if isinstance(arg, str) and arg:
        return arg
    return str(exc)


def validation_message(exc: ValidationError) -> str:
    """Compact, bounded message for a pydantic validation failure."""
    parts: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(part) for part in err.get("loc", ()))
        msg = str(err.get("msg", "invalid"))
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "; ".join(parts)[:500] or "invalid parameters"


def map_operation_exception(exc: BaseException) -> tuple[str, str]:
    """Map a domain exception raised by an operation handler to the closed
    error taxonomy: ``(code, message)``.

    Order matters: subclasses are checked before their bases
    (:class:`OwnershipLostError` before ``ValueError``,
    :class:`JobNotFoundError` before ``KeyError``). Unclassified exceptions
    become a safe generic internal error — stack traces and internal details
    are logged by the transport, never sent to the client.
    """
    if isinstance(exc, OwnershipLostError):
        return ERROR_OWNERSHIP_LOST, str(exc)
    if isinstance(exc, WorkerUnavailableError):
        return ERROR_WORKER_UNAVAILABLE, str(exc)
    if isinstance(exc, (JobNotFoundError, TaskNotFoundError, KeyError)):
        return ERROR_NOT_FOUND, _key_error_message(exc)
    if isinstance(
        exc,
        (
            InvalidTransitionError,
            TaskConflictError,
            InvalidTaskTransitionError,
            DependencyCycleError,
            IntegrationPrecheckError,
            org.OrganizationConflict,
        ),
    ):
        return ERROR_CONFLICT, str(exc)
    if isinstance(exc, ValidationError):
        return ERROR_INVALID_REQUEST, validation_message(exc)
    if isinstance(exc, ValueError):
        return ERROR_INVALID_REQUEST, str(exc)
    return ERROR_INTERNAL_ERROR, "internal runtime error"
