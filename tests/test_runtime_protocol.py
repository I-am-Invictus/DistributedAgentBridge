"""Hermetic tests for the Phase 4C runtime transport protocol.

Covers: the operation registry (14 operations mirroring the MCP tool
surface 1:1), strict params validation, the closed error taxonomy, the
domain-exception -> error-code mapping, and the HTTP status mapping.
"""

import pytest
from pydantic import ValidationError

from agent_bridge.adapters.base import WorkerUnavailableError
from agent_bridge.jobs import JobNotFoundError
from agent_bridge.models import JobState, TaskState
from agent_bridge.runtime.protocol import (
    ERROR_CONFLICT,
    ERROR_INTERNAL_ERROR,
    ERROR_INVALID_REQUEST,
    ERROR_NOT_FOUND,
    ERROR_OWNERSHIP_LOST,
    ERROR_RUNTIME_NOT_READY,
    ERROR_WORKER_UNAVAILABLE,
    HTTP_STATUS_BY_ERROR_CODE,
    OPERATIONS,
    PROTOCOL_VERSION,
    RUNTIME_NAME,
    RpcFailure,
    RpcRequest,
    RpcSuccess,
    map_operation_exception,
    validation_message,
)
from agent_bridge.service import OwnershipLostError
from agent_bridge.storage import InvalidTransitionError
from agent_bridge.taskstore import InvalidTaskTransitionError, TaskConflictError, TaskNotFoundError
from agent_bridge.tasks import DependencyCycleError

#: The complete MCP tool surface; the runtime registry must mirror it 1:1
#: (Phase 4C brief §6: orchestration operations only).
EXPECTED_OPERATIONS = {
    "worker_list",
    "worker_start",
    "worker_status",
    "worker_result",
    "worker_cancel",
    "worker_status_many",
    "worker_await",
    "worker_events",
    "project_create",
    "project_set_mode",
    "task_create",
    "task_list",
    "task_get",
    "task_submit",
    "task_cancel",
    "bridge_metrics",
    # Phase 4E: principal-engineer interface + cost-first controls.
    "principal_pending",
    "principal_export",
    "principal_submit",
    "principal_status",
    "cost_status",
    "cost_policy_set",
    # Phase 4F.2: operator visibility + safe integration execution.
    "project_list",
    "project_update_metadata",
    "project_provision",
    "project_register",
    "project_unregister",
    "project_delete",
    "project_purge",
    "project_set_execution",
    "escalation_list",
    "integration_list",
    "task_integrate",
    "job_list",
    "telemetry_snapshot",
}


@pytest.mark.asyncio
async def test_visible_projects_is_scoped_to_product_owner():
    from types import SimpleNamespace

    from agent_bridge.models import Project
    from agent_bridge.runtime.identity import EngineeringPrincipal
    from agent_bridge.runtime.protocol import ProjectListParams, _op_v2_visible_projects

    projects = [Project(project_id=pid, name=pid, repo_path=f'/srv/{pid}') for pid in ('trial', 'other')]
    service = SimpleNamespace(task_store=SimpleNamespace(list_projects=lambda: projects))
    allowed = frozenset({'trial'})
    result = await _op_v2_visible_projects(service, ProjectListParams(),
                                           EngineeringPrincipal('owner', 'product_owner', allowed))
    assert result.count == 1 and result.projects == projects[:1]
    with pytest.raises(PermissionError):
        await _op_v2_visible_projects(service, ProjectListParams(),
                                      EngineeringPrincipal('chief', 'chief_engineer', allowed))


def test_registry_mirrors_mcp_tool_surface():
    assert set(OPERATIONS) == EXPECTED_OPERATIONS | {
        "v2_chief_roadmap", "v2_manager_project", "v2_create_milestone", "v2_advance_milestone", "v2_recover_planning",
        "v2_set_suspension", "v2_acknowledge_responsibility", "v2_transfer_responsibility",
            "v2_cancel_responsibility", "v2_start_execution", "v2_submit_deliverable",
            "v2_review_deliverable", "v2_grant_correction_revision", "v2_responsibility_queue", "v2_accepted_deliverables",
            "v2_consolidate_deliverables", "v2_chief_review_package", "v2_review_consolidation",
            "v2_verify_milestone", "v2_accept_milestone", "v2_correct_milestone",
            "v2_send_communication", "v2_deliver_communication", "v2_acknowledge_communication", "v2_refer_responsibility", "v2_retry_delivery",
            "v2_communication_list", "v2_role_context", "v2_project_projection", "v2_recheck_repository",
             "v2_configure_integration", "v2_request_integration", "v2_run_integration", "v2_integration_status",
        "v2_start_chief_turn", "v2_activation_status", "v2_activation_list",
         "v2_stop_activation", "v2_activation_retry", "v2_activation_reconcile", "v2_set_activation_enabled", "v2_execution_roles", "v2_visible_projects",
    }
    assert PROTOCOL_VERSION == 1
    assert RUNTIME_NAME == "agent-bridge-runtime"


def test_every_operation_has_params_and_result_models():
    for name, spec in OPERATIONS.items():
        assert spec.name == name
        assert spec.params_model is not None
        assert spec.result_model is not None
        assert callable(spec.handler)


@pytest.mark.parametrize(
    "op,params",
    [
        ("worker_start", {"task": "", "repo_path": "/r"}),  # empty task
        ("worker_start", {"repo_path": "/r"}),  # missing task
        ("worker_start", {"task": "t", "repo_path": ""}),  # empty repo_path
        ("worker_start", {"task": "t", "repo_path": "/r", "bogus": 1}),  # extra
        ("worker_status", {}),  # missing job_id
        ("worker_status_many", {"job_ids": []}),  # empty list
        ("task_create", {"title": "t", "spec": "s"}),  # missing repo_path
        ("project_create", {"name": "n"}),  # missing repo_path
        ("task_get", {"task_id": ""}),  # empty
    ],
)
def test_params_validation_rejects_bad_requests(op, params):
    spec = OPERATIONS[op]
    with pytest.raises(ValidationError):
        spec.params_model.model_validate(params)


@pytest.mark.parametrize(
    "op,params",
    [
        ("worker_list", {}),
        ("worker_start", {"task": "t", "repo_path": "/r"}),
        ("worker_start", {"task": "t", "repo_path": "/r", "worker_id": None}),
        ("worker_status", {"job_id": "j1"}),
        ("worker_status_many", {"job_ids": ["j1", "j2"]}),
        ("worker_await", {"job_id": "j1"}),
        ("worker_events", {}),
        ("project_create", {"name": "n", "repo_path": "/r"}),
        ("task_create", {"title": "t", "spec": "s", "repo_path": "/r"}),
        ("task_list", {}),
        ("task_get", {"task_id": "t1"}),
        ("task_submit", {"task_id": "t1"}),
        ("task_cancel", {"task_id": "t1"}),
    ],
)
def test_params_validation_accepts_good_requests(op, params):
    spec = OPERATIONS[op]
    spec.params_model.model_validate(params)  # must not raise


def test_request_envelope_is_strict():
    RpcRequest(protocol_version=1, op="worker_list", params={})
    with pytest.raises(ValidationError):
        RpcRequest(protocol_version=1, op="worker_list", params={}, extra_field=1)


def test_success_and_failure_envelopes():
    ok = RpcSuccess(result={"a": 1})
    assert ok.ok is True and ok.protocol_version == 1
    fail = RpcFailure(error={"code": ERROR_NOT_FOUND, "message": "gone"})
    assert fail.ok is False
    assert fail.error.code == ERROR_NOT_FOUND


def test_http_status_mapping_is_closed_and_complete():
    # Every code the transport can emit must have an explicit status.
    for code in (
        "unauthorized",
        "malformed_request",
        "protocol_version_mismatch",
        "unknown_operation",
        "payload_too_large",
        "method_not_allowed",
        "invalid_request",
        "not_found",
        "conflict",
        "worker_unavailable",
        "ownership_lost",
        "runtime_not_ready",
        "request_timeout",
        "internal_error",
    ):
        assert code in HTTP_STATUS_BY_ERROR_CODE
    assert HTTP_STATUS_BY_ERROR_CODE[ERROR_NOT_FOUND] == 404
    assert HTTP_STATUS_BY_ERROR_CODE[ERROR_CONFLICT] == 409
    assert HTTP_STATUS_BY_ERROR_CODE[ERROR_OWNERSHIP_LOST] == 503
    assert HTTP_STATUS_BY_ERROR_CODE[ERROR_RUNTIME_NOT_READY] == 503
    assert HTTP_STATUS_BY_ERROR_CODE[ERROR_WORKER_UNAVAILABLE] == 503
    assert HTTP_STATUS_BY_ERROR_CODE[ERROR_INVALID_REQUEST] == 400
    assert HTTP_STATUS_BY_ERROR_CODE[ERROR_INTERNAL_ERROR] == 500


def test_map_job_not_found():
    code, message = map_operation_exception(JobNotFoundError("j42"))
    assert code == ERROR_NOT_FOUND
    assert message == "unknown job: j42"


def test_map_task_not_found():
    code, message = map_operation_exception(TaskNotFoundError("t7"))
    assert code == ERROR_NOT_FOUND
    assert "t7" in message


def test_map_bare_keyerror():
    code, message = map_operation_exception(KeyError("missing thing"))
    assert code == ERROR_NOT_FOUND
    assert message == "missing thing"


@pytest.mark.parametrize(
    "exc",
    [
        TaskConflictError("t1", TaskState.RUNNING, TaskState.READY),
        InvalidTaskTransitionError("t1", TaskState.RUNNING, TaskState.CANCELLED),
        InvalidTransitionError("j1", JobState.RUNNING, JobState.COMPLETED),
        DependencyCycleError("cycle detected"),
    ],
)
def test_map_conflict_errors(exc):
    code, _ = map_operation_exception(exc)
    assert code == ERROR_CONFLICT


def test_map_worker_unavailable():
    code, message = map_operation_exception(WorkerUnavailableError("w1", "busy"))
    assert code == ERROR_WORKER_UNAVAILABLE
    assert message == "worker 'w1' unavailable: busy"


def test_map_value_error():
    code, message = map_operation_exception(ValueError("unknown worker_id 'x'"))
    assert code == ERROR_INVALID_REQUEST
    assert "unknown worker_id" in message


def test_map_ownership_lost_before_value_error():
    # OwnershipLostError subclasses ValueError; the mapping must check the
    # subclass first so a fenced runtime is never reported as invalid input.
    assert issubclass(OwnershipLostError, ValueError)
    code, message = map_operation_exception(
        OwnershipLostError("fenced by live peer")
    )
    assert code == ERROR_OWNERSHIP_LOST
    assert message == "fenced by live peer"


def test_map_validation_error_is_bounded_and_compact():
    try:
        OPERATIONS["worker_start"].params_model.model_validate({"task": ""})
    except ValidationError as exc:
        code, message = map_operation_exception(exc)
    assert code == ERROR_INVALID_REQUEST
    assert "task" in message
    assert len(message) <= 500


def test_validation_message_helper():
    try:
        OPERATIONS["worker_events"].params_model.model_validate({"limit": "abc"})
    except ValidationError as exc:
        message = validation_message(exc)
    assert "limit" in message
    assert len(message) <= 500


def test_map_unclassified_exception_is_safe_generic():
    code, message = map_operation_exception(RuntimeError("secret internal detail"))
    assert code == ERROR_INTERNAL_ERROR
    assert message == "internal runtime error"
    assert "secret" not in message
