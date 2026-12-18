"""Bounded, explicit OpenCode execution transport for V2.

This module deliberately does not contain scheduling or activation-ledger
logic.  A caller creates a session, persists its exact id and send intention,
then calls :meth:`deliver` once.  Observation and cancellation only read or
interrupt that known session; neither operation ever sends inference.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from enum import Enum
import os
import time
from typing import Any, Mapping, Optional

import httpx2

from .session_driver import DEFAULT_PASSWORD_ENV, DEFAULT_USERNAME_ENV

# Transport retention is separate from structured-action and dashboard limits.
# The confined S1 broker still imposes its own 24 KiB manager output bound.
_MAX_RESULT_CHARS = 64 * 1024
_MAX_DIAGNOSTIC_CHARS = 1200
_MAX_MESSAGES = 50


class ExecutionState(str, Enum):
    SESSION_CREATED = "session_created"
    INSTRUCTION_ACCEPTED = "instruction_accepted"
    EXECUTION_PENDING = "execution_pending"
    EXECUTION_IN_PROGRESS = "execution_in_progress"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLATION_REQUESTED = "cancellation_requested"
    CANCELLED = "cancelled"
    DELIVERY_AMBIGUOUS = "delivery_ambiguous"
    OBSERVATION_UNAVAILABLE = "observation_unavailable"
    OBSERVATION_TIMEOUT = "observation_timeout"
    CANCELLATION_UNCERTAIN = "cancellation_uncertain"


@dataclass(frozen=True)
class EndpointConfig:
    """Server-owned OpenCode endpoint configuration."""

    url: str
    model: str
    username_env: str = DEFAULT_USERNAME_ENV
    password_env: str = DEFAULT_PASSWORD_ENV
    agent: Optional[str] = None


@dataclass(frozen=True)
class ExecutionBinding:
    """Immutable authorization input supplied by the runtime, not the model."""

    principal_id: str
    role: str
    endpoint_key: str
    model: str
    working_directory: str
    capabilities: frozenset[str] = field(default_factory=frozenset)
    context_budget: int = 12000
    agent: Optional[str] = None


@dataclass(frozen=True)
class SessionHandle:
    session_id: str
    binding: ExecutionBinding


@dataclass(frozen=True)
class UsageMetadata:
    configured_model: str
    observed_model: Optional[str] = None
    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    reasoning_tokens: Optional[int] = None


@dataclass(frozen=True)
class ExecutionObservation:
    state: ExecutionState
    session_id: str
    result: Optional[str] = None
    diagnostic: Optional[str] = None
    usage: Optional[UsageMetadata] = None
    messages_seen: int = 0
    evidence: tuple[str, ...] = ()


class V2OpenCodeError(RuntimeError):
    """A bounded adapter error; upstream details are retained without secrets."""


class V2OpenCodeAdapter:
    """Transport-only OpenCode adapter with server-controlled bindings."""

    def __init__(
        self,
        endpoints: Mapping[str, EndpointConfig],
        *,
        role_capabilities: Optional[Mapping[str, frozenset[str]]] = None,
        role_agents: Optional[Mapping[str, str]] = None,
        timeout: float = 30.0,
        observation_timeout: float = 900.0,
        poll_seconds: float = 1.0,
        max_poll_seconds: float = 10.0,
        cancellation_timeout: float = 30.0,
    ) -> None:
        if not endpoints:
            raise ValueError("at least one authorized OpenCode endpoint is required")
        self._endpoints = dict(endpoints)
        self._role_capabilities = dict(role_capabilities or {})
        self._role_agents = dict(role_agents or {})
        self._timeout = float(timeout)
        self._observation_timeout = float(observation_timeout)
        self._poll_seconds = float(poll_seconds)
        self._max_poll_seconds = float(max_poll_seconds)
        self._cancellation_timeout = float(cancellation_timeout)
        self._client: Optional[httpx2.AsyncClient] = None
        self._sessions: dict[str, SessionHandle] = {}
        self._delivered: set[str] = set()
        self._delivery_states: dict[str, ExecutionState] = {}

    async def _client_for(self) -> httpx2.AsyncClient:
        if self._client is None:
            self._client = httpx2.AsyncClient(timeout=self._timeout)
        return self._client

    def bind(
        self,
        *,
        principal_id: str,
        role: str,
        endpoint_key: str,
        working_directory: str,
        capabilities: frozenset[str],
        context_budget: int = 12000,
    ) -> ExecutionBinding:
        """Create a binding after checking all server-owned authorization data."""
        endpoint = self._endpoints.get(endpoint_key)
        if endpoint is None:
            raise PermissionError("endpoint key is not authorized")
        if not principal_id.strip() or not role.strip() or not working_directory.strip():
            raise ValueError("principal, role, and working directory are required")
        if context_budget < 1:
            raise ValueError("context budget must be positive")
        required = self._role_capabilities.get(role)
        if required is not None and not required.issubset(capabilities):
            raise PermissionError("binding does not provide required execution capabilities")
        return ExecutionBinding(
            principal_id=principal_id,
            role=role,
            endpoint_key=endpoint_key,
            model=endpoint.model,
            working_directory=working_directory,
            capabilities=frozenset(capabilities),
            context_budget=context_budget,
            agent=self._role_agents.get(role, endpoint.agent),
        )

    async def create_session(self, binding: ExecutionBinding) -> SessionHandle:
        """Create only a session and return its exact upstream identifier."""
        endpoint = self._authorized_endpoint(binding)
        client = await self._client_for()
        body = {
            "title": f"agent-bridge v2 {binding.principal_id}",
            "metadata": {
                "bridge_version": "v2",
                "principal_id": binding.principal_id,
                "role": binding.role,
                "endpoint_key": binding.endpoint_key,
                "configured_model": binding.model,
                "capabilities": sorted(binding.capabilities),
            },
        }
        try:
            response = await client.post(
                f"{endpoint.url.rstrip('/')}/session",
                params={"directory": binding.working_directory},
                json=body,
                auth=self._auth(endpoint),
                timeout=self._timeout,
            )
        except (httpx2.TimeoutException, httpx2.RequestError, OSError) as exc:
            raise V2OpenCodeError(_bounded(str(exc))) from exc
        if response.status_code == 401:
            raise V2OpenCodeError("OpenCode authentication rejected")
        if response.status_code >= 400:
            raise V2OpenCodeError(_response_error(response))
        try:
            session_id = response.json().get("id")
        except (TypeError, ValueError):
            session_id = None
        if not session_id:
            raise V2OpenCodeError("OpenCode session response did not contain an id")
        handle = SessionHandle(str(session_id), binding)
        self._sessions[handle.session_id] = handle
        self._delivery_states[handle.session_id] = ExecutionState.SESSION_CREATED
        return handle

    def observe_existing(self, binding: ExecutionBinding, session_id: str) -> SessionHandle:
        """Reattach to a persisted session after runtime restart.

        This is local bookkeeping only.  It performs no HTTP request and never
        marks the session as delivered; the caller must reconcile the upstream
        message log before deciding what durable activation transition applies.
        """
        self._authorized_endpoint(binding)
        if not isinstance(session_id, str) or not session_id.strip():
            raise ValueError("session_id must be non-empty")
        handle = SessionHandle(session_id, binding)
        self._sessions[session_id] = handle
        self._delivery_states.setdefault(session_id, ExecutionState.SESSION_CREATED)
        return handle

    async def deliver(self, handle: SessionHandle, instruction: str) -> ExecutionObservation:
        """Issue exactly one prompt request for a known session.

        A transport timeout is ambiguous.  It is never retried and the caller
        must persist that outcome for later reconciliation.
        """
        self._check_handle(handle)
        if handle.session_id in self._delivered:
            raise V2OpenCodeError("instruction delivery already attempted for session")
        if not isinstance(instruction, str) or not instruction.strip():
            raise ValueError("instruction must be non-empty text")
        endpoint = self._authorized_endpoint(handle.binding)
        client = await self._client_for()
        if len(instruction) > handle.binding.context_budget:
            raise ValueError("instruction exceeds the bound context budget")
        body: dict[str, Any] = {"parts": [{"type": "text", "text": instruction}]}
        if handle.binding.agent:
            body["agent"] = handle.binding.agent
        body["model"] = {"providerID": _provider(endpoint.model), "modelID": _model_id(endpoint.model)}
        self._delivered.add(handle.session_id)
        try:
            response = await client.post(
                f"{endpoint.url.rstrip('/')}/session/{handle.session_id}/prompt_async",
                json=body,
                auth=self._auth(endpoint),
                timeout=self._timeout,
            )
        except (httpx2.TimeoutException, httpx2.RequestError, OSError) as exc:
            self._delivery_states[handle.session_id] = ExecutionState.DELIVERY_AMBIGUOUS
            return self._observation(handle.session_id, ExecutionState.DELIVERY_AMBIGUOUS, diagnostic=_bounded(str(exc)))
        if response.status_code >= 400:
            self._delivery_states[handle.session_id] = ExecutionState.DELIVERY_AMBIGUOUS
            return self._observation(handle.session_id, ExecutionState.DELIVERY_AMBIGUOUS, diagnostic=_response_error(response))
        self._delivery_states[handle.session_id] = ExecutionState.INSTRUCTION_ACCEPTED
        return self._observation(handle.session_id, ExecutionState.INSTRUCTION_ACCEPTED)

    async def observe(self, handle: SessionHandle) -> ExecutionObservation:
        """Read the authoritative message log once; never causes inference."""
        self._check_handle(handle)
        try:
            messages = await self._messages(handle)
        except V2OpenCodeError as exc:
            return self._observation(handle.session_id, ExecutionState.OBSERVATION_UNAVAILABLE, diagnostic=str(exc))
        return self._classify(handle, messages)

    async def retrieve_result(self, handle: SessionHandle) -> ExecutionObservation:
        """Retrieve the current evidence/result without issuing inference."""
        return await self.observe(handle)

    async def observe_until_terminal(self, handle: SessionHandle, *, timeout: Optional[float] = None) -> ExecutionObservation:
        """Bounded message-log observation with capped backoff."""
        deadline = time.monotonic() + (self._observation_timeout if timeout is None else float(timeout))
        delay = max(0.0, self._poll_seconds)
        last = self._observation(handle)
        while time.monotonic() < deadline:
            last = await self.observe(handle)
            if last.state in {ExecutionState.SUCCEEDED, ExecutionState.FAILED, ExecutionState.CANCELLED, ExecutionState.OBSERVATION_UNAVAILABLE}:
                if last.state is ExecutionState.OBSERVATION_UNAVAILABLE:
                    return last
                return last
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(delay, remaining))
            delay = min(max(delay * 2, self._poll_seconds), self._max_poll_seconds)
        return self._observation(handle.session_id, ExecutionState.OBSERVATION_TIMEOUT, diagnostic="execution observation budget expired")

    async def cancel(self, handle: SessionHandle) -> ExecutionObservation:
        """Request cancellation and confirm it from the message log when possible."""
        self._check_handle(handle)
        endpoint = self._authorized_endpoint(handle.binding)
        client = await self._client_for()
        self._delivery_states[handle.session_id] = ExecutionState.CANCELLATION_REQUESTED
        try:
            response = await client.post(
                f"{endpoint.url.rstrip('/')}/session/{handle.session_id}/abort",
                auth=self._auth(endpoint),
                timeout=self._timeout,
            )
        except (httpx2.TimeoutException, httpx2.RequestError, OSError) as exc:
            return self._observation(handle.session_id, ExecutionState.CANCELLATION_UNCERTAIN, diagnostic=_bounded(str(exc)))
        if response.status_code >= 400:
            return self._observation(handle.session_id, ExecutionState.CANCELLATION_UNCERTAIN, diagnostic=_response_error(response))
        observed = await self.observe_until_terminal(handle, timeout=self._cancellation_timeout)
        if observed.state is ExecutionState.CANCELLED:
            return observed
        return self._observation(handle.session_id, ExecutionState.CANCELLATION_UNCERTAIN, diagnostic="abort acknowledged but message log did not confirm cancellation", evidence=observed.evidence)

    async def _messages(self, handle: SessionHandle) -> list[dict[str, Any]]:
        endpoint = self._authorized_endpoint(handle.binding)
        client = await self._client_for()
        try:
            response = await client.get(
                f"{endpoint.url.rstrip('/')}/session/{handle.session_id}/message",
                params={"limit": _MAX_MESSAGES}, auth=self._auth(endpoint), timeout=self._timeout,
            )
        except (httpx2.TimeoutException, httpx2.RequestError, OSError) as exc:
            raise V2OpenCodeError(_bounded(str(exc))) from exc
        if response.status_code >= 400:
            raise V2OpenCodeError(_response_error(response))
        data = response.json()
        return data if isinstance(data, list) else []

    def _classify(self, handle: SessionHandle, messages: list[dict[str, Any]]) -> ExecutionObservation:
        assistants = [m for m in messages if (m.get("info") or {}).get("role") == "assistant"]
        users = [m for m in messages if (m.get("info") or {}).get("role") == "user"]
        if not users:
            state = self._delivery_states.get(handle.session_id, ExecutionState.SESSION_CREATED)
            return self._observation(handle.session_id, state, messages_seen=len(messages), evidence=("no user turn recorded",))
        if not assistants:
            return self._observation(handle.session_id, ExecutionState.EXECUTION_PENDING, messages_seen=len(messages), evidence=("user turn recorded",))
        latest = assistants[-1]
        info = latest.get("info") or {}
        completed = bool((info.get("time") or {}).get("completed"))
        error = info.get("error")
        text = _assistant_text(latest)
        if not completed:
            return self._observation(handle.session_id, ExecutionState.EXECUTION_IN_PROGRESS, messages_seen=len(messages), evidence=("assistant turn not completed",))
        usage = _usage(handle.binding.model, assistants)
        if error:
            name = str(error.get("name") or "UpstreamError")
            diagnostic = _bounded(f"{name}: {((error.get('data') or {}).get('message') or name)}")
            state = ExecutionState.CANCELLED if name == "MessageAbortedError" else ExecutionState.FAILED
            return self._observation(handle.session_id, state, diagnostic=diagnostic, usage=usage, messages_seen=len(messages), evidence=("completed assistant error",))
        if text:
            return self._observation(handle.session_id, ExecutionState.SUCCEEDED, result=text, usage=usage, messages_seen=len(messages), evidence=("completed assistant text",))
        return self._observation(handle.session_id, ExecutionState.EXECUTION_IN_PROGRESS, usage=usage, messages_seen=len(messages), evidence=("completed assistant has no text or error",))

    def _observation(self, session_id: str, state: ExecutionState = ExecutionState.SESSION_CREATED, *, result: Optional[str] = None, diagnostic: Optional[str] = None, usage: Optional[UsageMetadata] = None, messages_seen: int = 0, evidence: tuple[str, ...] = ()) -> ExecutionObservation:
        return ExecutionObservation(state, session_id, _bound_result(result), _bounded(diagnostic) if diagnostic else None, usage, messages_seen, evidence)

    def _authorized_endpoint(self, binding: ExecutionBinding) -> EndpointConfig:
        endpoint = self._endpoints.get(binding.endpoint_key)
        if endpoint is None or endpoint.model != binding.model:
            raise PermissionError("execution binding is not authorized")
        return endpoint

    def _check_handle(self, handle: SessionHandle) -> None:
        if self._sessions.get(handle.session_id) != handle:
            raise V2OpenCodeError("unknown or foreign session handle")

    @staticmethod
    def _auth(endpoint: EndpointConfig) -> Optional[tuple[str, str]]:
        username, password = os.environ.get(endpoint.username_env), os.environ.get(endpoint.password_env)
        return (username, password) if username and password else None

    async def shutdown(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None


def _bounded(value: str) -> str:
    return value[:_MAX_DIAGNOSTIC_CHARS] + ("..." if len(value) > _MAX_DIAGNOSTIC_CHARS else "")


def _bound_result(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    return value[:_MAX_RESULT_CHARS] + ("..." if len(value) > _MAX_RESULT_CHARS else "")


def _response_error(response: httpx2.Response) -> str:
    detail = ""
    try:
        body = response.json()
        detail = str(body.get("error") or body.get("message") or "") if isinstance(body, dict) else ""
    except (TypeError, ValueError):
        pass
    return _bounded(f"OpenCode HTTP {response.status_code}" + (f": {detail}" if detail else ""))


def _assistant_text(message: dict[str, Any]) -> str:
    return " ".join(str(p.get("text", "")).strip() for p in message.get("parts") or [] if p.get("type") == "text" and not p.get("synthetic")).strip()


def _usage(configured_model: str, assistants: list[dict[str, Any]]) -> UsageMetadata:
    observed = None
    totals = {"input": 0, "output": 0, "reasoning": 0}
    seen = False
    for message in assistants:
        info = message.get("info") or {}
        if info.get("providerID") and info.get("modelID"):
            observed = f"{info['providerID']}/{info['modelID']}"
        tokens = info.get("tokens")
        if isinstance(tokens, dict):
            seen = True
            for key in totals:
                if isinstance(tokens.get(key), (int, float)):
                    totals[key] += int(tokens[key])
    return UsageMetadata(configured_model, observed, *(totals[k] if seen else None for k in ("input", "output", "reasoning")))


def _provider(model: str) -> str:
    return model.split("/", 1)[0] if "/" in model else ""


def _model_id(model: str) -> str:
    return model.split("/", 1)[1] if "/" in model else model


__all__ = ["EndpointConfig", "ExecutionBinding", "ExecutionObservation", "ExecutionState", "SessionHandle", "UsageMetadata", "V2OpenCodeAdapter", "V2OpenCodeError"]
