"""Deterministic R3 coordinator tests using a transport-only fake adapter."""

import json

import pytest

from agent_bridge.adapters.v2_opencode import (
    ExecutionBinding, ExecutionObservation, ExecutionState, SessionHandle,
)
from agent_bridge.organization_activation import ACTIVATION_OPT_IN_KEY
from agent_bridge.organization_activation import ActivationConflict
from agent_bridge.organization_live import ActivationCoordinator, LiveRoleBinding
from agent_bridge.runtime.identity import EngineeringPrincipal
from agent_bridge.runtime.protocol import V2ActivationListParams, _op_v2_activation_list
from agent_bridge.storage import JobStore


class FakeAdapter:
    def __init__(self):
        self.deliveries = []
        self.sessions = 0

    def bind(self, **kwargs):
        return ExecutionBinding(model="local/model", **kwargs)

    async def create_session(self, binding):
        self.sessions += 1
        return SessionHandle(f"session-{self.sessions}", binding)

    async def deliver(self, handle, instruction):
        self.deliveries.append((handle.session_id, instruction))
        return ExecutionObservation(ExecutionState.INSTRUCTION_ACCEPTED, handle.session_id)

    async def observe_until_terminal(self, handle):
        return ExecutionObservation(ExecutionState.SUCCEEDED, handle.session_id, result="bounded result")

    async def cancel(self, handle):
        return ExecutionObservation(ExecutionState.CANCELLED, handle.session_id)

    def observe_existing(self, binding, session_id):
        return SessionHandle(session_id, binding)

    async def retrieve_result(self, handle):
        return ExecutionObservation(ExecutionState.EXECUTION_IN_PROGRESS, handle.session_id)

    async def shutdown(self):
        pass


class FakeService:
    def __init__(self, store):
        self.store = store
        self._is_owner = False
        self._read_only_peer = False
        self._daemon_owned = False


def seed_project(store):
    store.connection.execute(
        "INSERT INTO projects (project_id,name,repo_path,metadata,created_at) VALUES (?,?,?,?,?)",
        ("p", "P", "/repo", json.dumps({ACTIVATION_OPT_IN_KEY: True}), "2026-01-01T00:00:00+00:00"),
    )
    store.connection.commit()


@pytest.mark.asyncio
async def test_chief_turn_is_idempotent_and_delivered_once(tmp_path):
    store = JobStore(tmp_path / "runtime.db")
    try:
        seed_project(store)
        service = FakeService(store)
        coordinator = ActivationCoordinator(service)
        adapter = FakeAdapter()
        principal = EngineeringPrincipal("chief", "chief_engineer", frozenset({"p"}))
        coordinator.register_binding(LiveRoleBinding("chief", "chief_engineer", "chief", "/repo", frozenset()), adapter)

        first = await coordinator.start_chief_turn(principal, project_id="p", request_id="req-1", instruction="plan")
        second = await coordinator.start_chief_turn(principal, project_id="p", request_id="req-1", instruction="plan")
        assert first.activation_id == second.activation_id
        assert first.status == "completed"
        assert len(adapter.deliveries) == 1
    finally:
        store.close()


@pytest.mark.asyncio
async def test_product_owner_cannot_start_chief_turn(tmp_path):
    store = JobStore(tmp_path / "runtime.db")
    try:
        seed_project(store)
        coordinator = ActivationCoordinator(FakeService(store))
        principal = EngineeringPrincipal("owner", "product_owner", frozenset({"p"}))
        with pytest.raises(PermissionError):
            await coordinator.start_chief_turn(principal, project_id="p", request_id="req-1", instruction="plan")
    finally:
        store.close()


@pytest.mark.asyncio
async def test_dispatch_fence_retires_unarmed_claim(tmp_path, monkeypatch):
    store = JobStore(tmp_path / "runtime.db")
    try:
        seed_project(store)
        service = FakeService(store)
        coordinator = ActivationCoordinator(service)
        adapter = FakeAdapter()
        principal = EngineeringPrincipal("chief", "chief_engineer", frozenset({"p"}))
        coordinator.register_binding(LiveRoleBinding("chief", "chief_engineer", "chief", "/repo", frozenset()), adapter)

        def fenced(*args, **kwargs):
            raise ActivationConflict("project suspended before send intention")

        monkeypatch.setattr(coordinator.ledger, "mark_sending", fenced)
        result = await coordinator.start_chief_turn(
            principal, project_id="p", request_id="req-fenced", instruction="plan"
        )
        assert result.status == "stopped"
        assert result.session_id is None
        assert coordinator.ledger.active_counts("p", "chief")["project_active"] == 0
        assert adapter.deliveries == []
    finally:
        store.close()


@pytest.mark.asyncio
async def test_startup_retires_claim_without_session(tmp_path):
    store = JobStore(tmp_path / "runtime.db")
    try:
        seed_project(store)
        service = FakeService(store)
        coordinator = ActivationCoordinator(service)
        activation = coordinator.ledger.claim(
            project_id="p", slot_kind="chief_turn", origin_id="crashed",
            origin_revision=0, principal_id="chief", role="chief_engineer",
            context_digest="a" * 64, endpoint_key="chief", model="local/model",
        )
        await coordinator.startup_recovery()
        assert coordinator.status(activation.activation_id).status == "stopped"
    finally:
        store.close()


@pytest.mark.asyncio
async def test_execution_outcome_remains_valid_bounded_json(tmp_path):
    store = JobStore(tmp_path / "runtime.db")
    try:
        seed_project(store)
        service = FakeService(store)
        coordinator = ActivationCoordinator(service)
        activation = coordinator.ledger.claim(
            project_id="p", slot_kind="chief_turn", origin_id="result",
            origin_revision=0, principal_id="chief", role="chief_engineer",
            context_digest="b" * 64, endpoint_key="chief", model="local/model",
        )
        coordinator.ledger.mark_sending(activation.activation_id, session_id="session-result")
        result = coordinator.process_execution_result(
            activation.activation_id,
            ExecutionObservation(
                ExecutionState.SUCCEEDED, "session-result", result="x" * 20000,
                evidence=("e" * 1000,) * 100,
            ),
        )
        payload = json.loads(result.outcome)
        assert result.status == "completed"
        assert len(result.outcome) <= 64 * 1024
        assert len(payload["result"]) <= 64 * 1024
        assert len(payload["evidence"]) == 40
    finally:
        store.close()


@pytest.mark.asyncio
async def test_activation_list_without_project_filter_respects_grants(tmp_path):
    store = JobStore(tmp_path / "runtime.db")
    try:
        seed_project(store)
        store.connection.execute(
            "INSERT INTO projects (project_id,name,repo_path,metadata,created_at) VALUES (?,?,?,?,?)",
            ("q", "Q", "/repo-q", json.dumps({ACTIVATION_OPT_IN_KEY: True}), "2026-01-01T00:00:00+00:00"),
        )
        store.connection.commit()
        service = FakeService(store)
        coordinator = ActivationCoordinator(service)
        service.live = coordinator
        for project, origin in (("p", "visible"), ("q", "hidden")):
            coordinator.ledger.claim(
                project_id=project, slot_kind="chief_turn", origin_id=origin,
                origin_revision=0, principal_id="chief", role="chief_engineer",
                context_digest=(origin[0] * 64), endpoint_key="chief", model="local/model",
            )
        principal = EngineeringPrincipal("chief", "chief_engineer", frozenset({"p"}))
        response = await _op_v2_activation_list(service, V2ActivationListParams(), principal)
        assert response.count == 1
        assert response.activations[0]["project_id"] == "p"
    finally:
        store.close()


@pytest.mark.asyncio
async def test_owner_sees_action_rejection_separately_from_completed_activation(tmp_path):
    store = JobStore(tmp_path / "runtime.db")
    try:
        seed_project(store)
        service = FakeService(store)
        service.live = ActivationCoordinator(service)
        ledger = service.live.ledger
        activation = ledger.claim(project_id="p", slot_kind="chief_turn", origin_id="trial",
                                  origin_revision=0, principal_id="chief", role="chief_engineer",
                                  context_digest="c" * 64, endpoint_key="chief", model="local/model")
        aid = activation.activation_id
        ledger.mark_sending(aid, session_id="s")
        ledger.mark_completed(aid, outcome='{"state":"succeeded"}')
        store.connection.execute("INSERT INTO v2_action_receipts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                 (f"{aid}:0", aid, "p", "chief", "chief_engineer", None, None, "invalid",
                                  "d" * 64, "rejected", None, "action output is not JSON",
                                  activation.created_at, activation.created_at))
        store.connection.commit()
        params = V2ActivationListParams(project_id="p")
        owner = EngineeringPrincipal("owner", "product_owner", frozenset({"p"}))
        records = (await _op_v2_activation_list(service, params, owner)).activations
        assert records[0]["status"] == "completed"
        assert records[0]["action_receipt"] == {"action_kind": "invalid", "status": "rejected",
                                               "error": "action output is not JSON", "result": None}
        chief = EngineeringPrincipal("chief", "chief_engineer", frozenset({"p"}))
        assert "action_receipt" not in (await _op_v2_activation_list(service, params, chief)).activations[0]
    finally:
        store.close()
