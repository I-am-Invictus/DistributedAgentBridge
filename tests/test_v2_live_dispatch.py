"""Deterministic R3 coordinator tests using a transport-only fake adapter."""

import json

import pytest

from agent_bridge.adapters.v2_opencode import (
    ExecutionBinding, ExecutionObservation, ExecutionState, SessionHandle,
)
from agent_bridge.organization_activation import ACTIVATION_OPT_IN_KEY
from agent_bridge.organization_live import ActivationCoordinator, LiveRoleBinding
from agent_bridge.runtime.identity import EngineeringPrincipal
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
