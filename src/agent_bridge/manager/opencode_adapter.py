"""OpenCode-backed engineering manager (Phase 4D; Phase 4A §9.1, §9.2).

Drives a **dedicated manager OpenCode server** (a new systemd unit, proposed
port 4100, isolated XDG dirs and credentials — a deployment template only;
nothing here installs or starts it). The manager's provider points at the
local inference endpoint via the server's own configuration; this adapter never
hardcodes a model, endpoint, or hostname (they enter only through the server
config and the registry).

Session strategy — **stateless-per-batch** (§9.2): every :meth:`invoke` creates
a *fresh* session, prompts it with the rendered packet, watches it settle
(reusing the same empirically-verified completion detection as the worker
session driver), collects the decision, and returns. The adapter holds no
watcher and no conversation between invocations, so the manager is **never
active between batches** — a settled session is not an active one, and the
persistent state lives in SQLite, not in a session.

Completion detection mirrors :mod:`agent_bridge.adapters.session_driver`:
a prompt creates an assistant placeholder that must not be mistaken for a
reply; the loop is settled when every assistant turn is completed and the
newest carries text or an error, stable for a quiet window; a log that stalls
fails the invocation instead of hanging.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any, Optional

import httpx2

from ..adapters.session_driver import (
    DEFAULT_PASSWORD_ENV,
    DEFAULT_USERNAME_ENV,
)
from .adapter import ManagerAdapter
from .models import ManagerDecision, ManagerPacket
from .packet import DEFAULT_PACKET_BUDGET_BYTES, parse_decision, render_manager_packet

logger = logging.getLogger(__name__)

_DEFAULT_TIMEOUT_SECONDS = 30.0
#: The manager makes a bounded decision, so it settles far faster than a coding
#: worker; the default wait is minutes, not hours.
_DEFAULT_WAIT_TIMEOUT_SECONDS = 300.0
_DEFAULT_POLL_SECONDS = 0.5
_DEFAULT_QUIET_SECONDS = 2.0
_DEFAULT_STALL_TIMEOUT_SECONDS = 120.0


class ManagerInvokeError(Exception):
    """Raised when a manager invocation cannot produce a valid decision."""


class OpenCodeManagerAdapter(ManagerAdapter):
    """Stateless-per-batch manager over a dedicated OpenCode server."""

    def __init__(
        self,
        worker_id: str = "manager",
        *,
        url: str,
        directory: Optional[str] = None,
        model: Optional[str] = None,
        agent: Optional[str] = None,
        username_env: str = DEFAULT_USERNAME_ENV,
        password_env: str = DEFAULT_PASSWORD_ENV,
        timeout: float = _DEFAULT_TIMEOUT_SECONDS,
        wait_timeout: float = _DEFAULT_WAIT_TIMEOUT_SECONDS,
        poll_seconds: float = _DEFAULT_POLL_SECONDS,
        quiet_seconds: float = _DEFAULT_QUIET_SECONDS,
        stall_timeout: float = _DEFAULT_STALL_TIMEOUT_SECONDS,
        system_prompt: Optional[str] = None,
        packet_budget_bytes: int = DEFAULT_PACKET_BUDGET_BYTES,
    ) -> None:
        if not isinstance(url, str) or not url.strip():
            raise ValueError("OpenCode manager adapter requires a non-empty 'url'")
        self.worker_id = worker_id
        self._url = url.strip().rstrip("/")
        self._directory = directory
        self._model = model
        self._agent = agent
        self._username_env = username_env
        self._password_env = password_env
        self._timeout = float(timeout)
        self._wait_timeout = float(wait_timeout)
        self._poll_seconds = float(poll_seconds)
        self._quiet_seconds = float(quiet_seconds)
        self._stall_timeout = float(stall_timeout)
        self._system_prompt = system_prompt
        self._packet_budget = int(packet_budget_bytes)

        self._client: Optional[httpx2.AsyncClient] = None
        self._available = True

    # ------------------------------------------------------------ lifecycle

    def is_available(self) -> bool:
        """Cached availability. True until an operation says otherwise.

        No background health loop runs: the manager is stateless-per-batch and
        must not be active between batches, so availability is refreshed only
        by actual invocations.
        """
        return self._available

    async def shutdown(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # ------------------------------------------------------------- invoking

    async def invoke(self, packet: ManagerPacket) -> ManagerDecision:
        """Deliver one packet to a fresh session and collect the decision."""
        prompt = self._render_prompt(packet)
        client = await self._ensure_client()
        session_id = await self._create_session(client, packet.batch_id)
        try:
            await self._prompt(client, session_id, prompt)
            await self._await_completion(client, session_id)
            messages = await self._fetch_messages(client, session_id)
            assistant = self._last_assistant(messages)
            if assistant is None:
                raise ManagerInvokeError(
                    f"manager session {session_id} produced no assistant reply"
                )
            info = assistant.get("info") or {}
            error = info.get("error")
            if error:
                name = str(error.get("name", "Error"))
                data = error.get("data") or {}
                raise ManagerInvokeError(
                    f"manager session failed: {name}: "
                    f"{data.get('message') or ''}".strip()
                )
            text = self._assistant_text(assistant)
            if not text.strip():
                raise ManagerInvokeError(
                    f"manager session {session_id} returned no text"
                )
            try:
                return parse_decision(text, packet.batch_id)
            except ValueError as exc:
                raise ManagerInvokeError(
                    f"manager reply is not a valid decision: {exc}"
                ) from exc
        finally:
            # The session is left settled (stateless); nothing is kept alive.
            self._available = True

    def _render_prompt(self, packet: ManagerPacket) -> str:
        body = render_manager_packet(packet, self._packet_budget)
        if self._system_prompt:
            return f"{self._system_prompt.strip()}\n\n{body}"
        return body

    # ---------------------------------------------------------- HTTP plumbing

    async def _ensure_client(self) -> httpx2.AsyncClient:
        if self._client is None:
            self._client = httpx2.AsyncClient(
                base_url=self._url, timeout=self._timeout
            )
        return self._client

    def _auth(self) -> Optional[tuple[str, str]]:
        username = os.environ.get(self._username_env)
        password = os.environ.get(self._password_env)
        if username and password:
            return (username, password)
        return None

    async def _request(
        self, client: httpx2.AsyncClient, method: str, path: str, **kwargs: Any
    ) -> httpx2.Response:
        kwargs.setdefault("auth", self._auth())
        try:
            return await client.request(method, path, **kwargs)
        except httpx2.HTTPStatusError:
            raise
        except httpx2.TimeoutException as exc:
            self._available = False
            raise ManagerInvokeError(f"manager request timed out: {exc}") from exc
        except (httpx2.RequestError, OSError) as exc:
            self._available = False
            raise ManagerInvokeError(f"manager server unreachable: {exc}") from exc

    async def _create_session(
        self, client: httpx2.AsyncClient, batch_id: str
    ) -> str:
        directory = self._directory or os.getcwd()
        response = await self._request(
            client,
            "post",
            "/session",
            params={"directory": directory},
            json={
                "title": f"agent-bridge manager {batch_id}",
                "metadata": {
                    "bridge_component": "manager",
                    "bridge_batch_id": batch_id,
                },
            },
        )
        if response.status_code == 401:
            raise ManagerInvokeError(
                "manager authentication failed; check "
                f"{self._username_env}/{self._password_env} env vars"
            )
        response.raise_for_status()
        session_id = response.json().get("id")
        if not session_id:
            raise ManagerInvokeError("manager server returned a session without an id")
        return str(session_id)

    async def _prompt(
        self, client: httpx2.AsyncClient, session_id: str, text: str
    ) -> None:
        body: dict[str, Any] = {"parts": [{"type": "text", "text": text}]}
        if self._agent:
            body["agent"] = self._agent
        if self._model:
            provider, model_id = self._model.split("/", 1)
            model_name, separator, variant = model_id.partition("#")
            body["model"] = {"providerID": provider, "modelID": model_name}
            if separator:
                body["model"]["variant"] = variant
        response = await self._request(
            client,
            "post",
            f"/session/{session_id}/prompt_async",
            json=body,
        )
        if response.status_code >= 400:
            raise ManagerInvokeError(
                f"prompt_async rejected with HTTP {response.status_code}"
            )

    async def _fetch_messages(
        self, client: httpx2.AsyncClient, session_id: str
    ) -> list[dict[str, Any]]:
        response = await self._request(
            client, "get", f"/session/{session_id}/message", params={"limit": 50}
        )
        response.raise_for_status()
        data = response.json()
        return data if isinstance(data, list) else []

    # ---------------------------------------------------- completion detection

    async def _await_completion(
        self, client: httpx2.AsyncClient, session_id: str
    ) -> None:
        """Poll the message log until the agent loop has settled (§9.2)."""
        deadline = time.monotonic() + self._wait_timeout
        quiet_since: Optional[float] = None
        last_snapshot: Optional[str] = None
        while True:
            messages = await self._fetch_messages(client, session_id)
            entries = self._message_entries(messages)
            snapshot = json.dumps(entries, sort_keys=True)
            now = time.monotonic()
            if snapshot != last_snapshot:
                last_snapshot = snapshot
                quiet_since = now
            stable_for = now - (quiet_since or now)
            if self._loop_settled(entries):
                if stable_for >= self._quiet_seconds:
                    return
            elif stable_for >= self._stall_timeout:
                raise ManagerInvokeError(
                    f"manager session {session_id} made no progress for "
                    f"{self._stall_timeout:.0f}s"
                )
            if now >= deadline:
                raise ManagerInvokeError(
                    f"manager session {session_id} did not settle within "
                    f"{self._wait_timeout:.0f}s"
                )
            await asyncio.sleep(self._poll_seconds)

    @staticmethod
    def _message_entries(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        for msg in messages:
            info = msg.get("info") or {}
            role = str(info.get("role") or "")
            if role not in ("user", "assistant"):
                continue
            parts = msg.get("parts") or []
            time_info = info.get("time") or {}
            entries.append(
                {
                    "role": role,
                    "created": time_info.get("created") or 0,
                    "completed": bool(time_info.get("completed")),
                    "has_text": any(p.get("type") == "text" for p in parts),
                    "has_error": info.get("error") is not None,
                }
            )
        return entries

    @staticmethod
    def _loop_settled(entries: list[dict[str, Any]]) -> bool:
        assistants = [e for e in entries if e["role"] == "assistant"]
        if not assistants or not all(e["completed"] for e in assistants):
            return False
        last = max(assistants, key=lambda e: e["created"])
        return bool(last["has_text"] or last["has_error"])

    @staticmethod
    def _last_assistant(messages: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
        for msg in reversed(messages):
            info = msg.get("info") or {}
            if info.get("role") == "assistant":
                return msg
        return None

    @staticmethod
    def _assistant_text(assistant: dict[str, Any]) -> str:
        texts = [
            str(part.get("text", ""))
            for part in assistant.get("parts") or []
            if part.get("type") == "text" and not part.get("synthetic")
        ]
        return " ".join(t.strip() for t in texts if t.strip())
