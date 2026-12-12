"""OpenCode worker adapter.

Drives an OpenCode server (``opencode serve``) over its HTTP API so that each
bridge job becomes an *independent* OpenCode session. The adapter talks only to
the OpenCode server; model selection and provider configuration stay inside
OpenCode and are never sent by the bridge.

Endpoint usage (OpenCode 1.18.x, verified against the server's own OpenAPI
document):

- ``POST /session?directory=<repo_path>``      create an isolated session
- ``POST /session/{id}/prompt_async``          submit the task, returns 204
- ``GET  /session/status``                     idle/busy/retry per session
- ``POST /api/session/{id}/wait``              blocks until the loop is idle
- ``GET  /session/{id}/message``               assistant reply + error info
- ``GET  /session/{id}/diff``                  files changed by the session
- ``POST /session/{id}/abort``                 cooperative interrupt
- ``GET  /global/health``                      server liveness

Authentication is HTTP Basic. Credentials are read from environment variables
(named by ``username_env``/``password_env``); they are never stored in the
worker registry or logged.

Completion detection avoids polling conversations: a background watcher waits
for the session to become busy, then blocks on the server's ``wait`` endpoint,
then collects a compact result once. Nothing is streamed to the orchestrator.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any, Callable, Optional

import httpx2

from ..models import Job, JobResult
from .base import WorkerAdapter, WorkerUnavailableError

logger = logging.getLogger(__name__)

EventHandler = Callable[[str, str, str], None]
FinishHandler = Callable[[str, Optional[dict[str, Any]], Optional[str], bool], None]

DEFAULT_USERNAME_ENV = "OPENCODE_SERVER_USERNAME"
DEFAULT_PASSWORD_ENV = "OPENCODE_SERVER_PASSWORD"

_STATUS_POLL_SECONDS = 0.5
_DEFAULT_TIMEOUT_SECONDS = 30.0
_DEFAULT_WAIT_TIMEOUT_SECONDS = 21600.0
_DEFAULT_BUSY_GRACE_SECONDS = 30.0
_DEFAULT_HEALTH_INTERVAL_SECONDS = 15.0
_SUMMARY_LIMIT = 600


class OpenCodeAdapter(WorkerAdapter):
    """Maps bridge jobs onto independent OpenCode sessions."""

    def __init__(
        self,
        worker_id: str,
        *,
        url: str,
        username_env: str = DEFAULT_USERNAME_ENV,
        password_env: str = DEFAULT_PASSWORD_ENV,
        timeout: float = _DEFAULT_TIMEOUT_SECONDS,
        wait_timeout: float = _DEFAULT_WAIT_TIMEOUT_SECONDS,
        busy_grace: float = _DEFAULT_BUSY_GRACE_SECONDS,
        health_interval: float = _DEFAULT_HEALTH_INTERVAL_SECONDS,
        on_event: Optional[EventHandler] = None,
        on_finish: Optional[FinishHandler] = None,
    ) -> None:
        if not isinstance(url, str) or not url.strip():
            raise ValueError("OpenCode adapter requires a non-empty 'url'")
        self.worker_id = worker_id
        self._url = url.strip().rstrip("/")
        self._username_env = username_env
        self._password_env = password_env
        self._timeout = float(timeout)
        self._wait_timeout = float(wait_timeout)
        self._busy_grace = float(busy_grace)
        self._health_interval = float(health_interval)
        self._on_event = on_event
        self._on_finish = on_finish

        self._client: Optional[httpx2.AsyncClient] = None
        self._sessions: dict[str, str] = {}
        self._watchers: dict[str, asyncio.Task[None]] = {}
        self._health_task: Optional[asyncio.Task[None]] = None
        self._available = True
        self._last_error: Optional[str] = None

    # ------------------------------------------------------------ lifecycle

    def is_available(self) -> bool:
        """Cached availability. True until a probe or operation says otherwise.

        Synchronous by contract; the health monitor (started on first async
        use) keeps the cached value current without blocking callers.
        """
        return self._available

    async def shutdown(self) -> None:
        tasks = list(self._watchers.values())
        if self._health_task is not None:
            tasks.append(self._health_task)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._watchers.clear()
        self._health_task = None
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # ----------------------------------------------------------- execution

    async def submit(self, job: Job) -> None:
        if job.job_id in self._sessions:
            raise WorkerUnavailableError(
                self.worker_id, f"job {job.job_id} already submitted"
            )
        await self._ensure_started()

        try:
            session_id = await self._create_session(job)
        except WorkerUnavailableError:
            raise
        except Exception as exc:
            raise WorkerUnavailableError(
                self.worker_id, f"session creation failed: {exc}"
            ) from exc
        self._sessions[job.job_id] = session_id
        self._emit(job.job_id, "INFO", f"opencode session {session_id} created")

        try:
            await self._prompt(session_id, job.task)
        except Exception as exc:
            self._sessions.pop(job.job_id, None)
            raise WorkerUnavailableError(
                self.worker_id, f"prompt submission failed: {exc}"
            ) from exc

        watcher = asyncio.create_task(self._watch(job.job_id, session_id))
        self._watchers[job.job_id] = watcher
        watcher.add_done_callback(
            lambda _t, jid=job.job_id: self._watchers.pop(jid, None)
        )

    async def status(self, job_id: str) -> dict[str, Any]:
        watcher = self._watchers.get(job_id)
        return {
            "running": watcher is not None and not watcher.done(),
            "session_id": self._sessions.get(job_id),
        }

    async def get_result(self, job_id: str) -> Optional[dict[str, Any]]:
        # Results are persisted by the job manager via the finish callback.
        return None

    async def cancel(self, job_id: str) -> bool:
        session_id = self._sessions.get(job_id)
        if session_id is None:
            return False
        response = await self._request(
            "post", f"/session/{session_id}/abort", timeout=self._timeout
        )
        response.raise_for_status()
        aborted = bool(response.json())
        self._emit(
            job_id,
            "INFO" if aborted else "WARN",
            f"abort {'acknowledged' if aborted else 'not acknowledged'} "
            f"for session {session_id}",
        )
        return aborted

    # ------------------------------------------------------------- internal

    async def _ensure_started(self) -> None:
        if self._client is None:
            self._client = httpx2.AsyncClient(
                base_url=self._url, timeout=self._timeout
            )
        if self._health_task is None or self._health_task.done():
            self._health_task = asyncio.create_task(self._health_loop())

    def _auth(self) -> Optional[tuple[str, str]]:
        username = os.environ.get(self._username_env)
        password = os.environ.get(self._password_env)
        if username and password:
            return (username, password)
        return None

    async def _request(
        self, method: str, path: str, **kwargs: Any
    ) -> httpx2.Response:
        assert self._client is not None, "adapter not started"
        kwargs.setdefault("auth", self._auth())
        try:
            return await self._client.request(method, path, **kwargs)
        except httpx2.HTTPStatusError:
            raise
        except (httpx2.RequestError, OSError) as exc:
            self._available = False
            self._last_error = f"opencode server unreachable: {exc}"
            raise WorkerUnavailableError(self.worker_id, self._last_error) from exc

    async def _create_session(self, job: Job) -> str:
        response = await self._request(
            "post",
            "/session",
            params={"directory": job.repo_path},
            json={
                "title": f"agent-bridge {job.job_id}",
                "metadata": {
                    "bridge_job_id": job.job_id,
                    "bridge_worker_id": self.worker_id,
                },
            },
        )
        if response.status_code == 401:
            raise WorkerUnavailableError(
                self.worker_id,
                "authentication failed; check "
                f"{self._username_env}/{self._password_env} env vars",
            )
        response.raise_for_status()
        session_id = response.json().get("id")
        if not session_id:
            raise WorkerUnavailableError(
                self.worker_id, "server returned a session without an id"
            )
        return str(session_id)

    async def _prompt(self, session_id: str, task: str) -> None:
        response = await self._request(
            "post",
            f"/session/{session_id}/prompt_async",
            json={"parts": [{"type": "text", "text": task}]},
        )
        if response.status_code >= 400:
            raise WorkerUnavailableError(
                self.worker_id,
                f"prompt_async rejected with HTTP {response.status_code}",
            )

    async def _health_loop(self) -> None:
        while True:
            try:
                response = await self._request("get", "/global/health")
                body = response.json()
                self._available = bool(body.get("healthy", False))
                if self._available:
                    self._last_error = None
            except asyncio.CancelledError:
                raise
            except Exception:
                self._available = False
            await asyncio.sleep(self._health_interval)

    async def _watch(self, job_id: str, session_id: str) -> None:
        started = time.monotonic()
        try:
            await self._wait_for_busy(job_id, session_id)
            wait_response = await self._request(
                "post",
                f"/api/session/{session_id}/wait",
                timeout=self._wait_timeout,
            )
            wait_response.raise_for_status()
            await self._collect(job_id, session_id, started)
        except asyncio.CancelledError:
            raise
        except WorkerUnavailableError as exc:
            self._emit(job_id, "ERROR", f"watcher stopped: {exc}")
            self._finish(job_id, None, f"opencode connection error: {exc}", False)
        except Exception as exc:
            logger.exception("opencode watcher failed for job %s", job_id)
            self._finish(job_id, None, f"opencode watcher error: {exc}", False)

    async def _wait_for_busy(self, job_id: str, session_id: str) -> None:
        """Bound-wait for the agent loop to start after prompt_async.

        ``prompt_async`` returns as soon as the message is queued; calling the
        blocking ``wait`` endpoint before the loop starts could return
        immediately (false completion). Polling status until busy closes that
        race; afterwards completion is event-driven via ``wait``.
        """
        deadline = time.monotonic() + self._busy_grace
        while time.monotonic() < deadline:
            state = await self._session_status(session_id)
            if state in ("busy", "retry"):
                return
            if state == "idle" and await self._has_assistant_reply(session_id):
                return
            await asyncio.sleep(_STATUS_POLL_SECONDS)
        raise WorkerUnavailableError(
            self.worker_id,
            f"session {session_id} never became busy within {self._busy_grace}s",
        )

    async def _session_status(self, session_id: str) -> str:
        response = await self._request("get", "/session/status")
        response.raise_for_status()
        entry = response.json().get(session_id) or {}
        return str(entry.get("type", "idle"))

    async def _has_assistant_reply(self, session_id: str) -> bool:
        messages = await self._fetch_messages(session_id)
        return any(
            (msg.get("info") or {}).get("role") == "assistant" for msg in messages
        )

    async def _fetch_messages(self, session_id: str) -> list[dict[str, Any]]:
        response = await self._request(
            "get", f"/session/{session_id}/message", params={"limit": 50}
        )
        response.raise_for_status()
        data = response.json()
        return data if isinstance(data, list) else []

    async def _collect(
        self, job_id: str, session_id: str, started: float
    ) -> None:
        duration = round(time.monotonic() - started, 3)
        messages = await self._fetch_messages(session_id)
        assistant = self._last_assistant(messages)
        if assistant is None:
            self._finish(
                job_id, None, f"session {session_id} produced no assistant reply", False
            )
            return

        info = assistant.get("info") or {}
        error = info.get("error")
        if error:
            name = str(error.get("name", "Error"))
            data = error.get("data") or {}
            message = str(data.get("message") or name)
            if name == "MessageAbortedError":
                self._emit(job_id, "INFO", "session aborted; cancelling job")
                self._finish(job_id, None, None, True)
            else:
                self._finish(job_id, None, f"{name}: {message}", False)
            return

        diff = await self._fetch_diff(session_id)
        result = self._build_result(job_id, session_id, assistant, diff, duration)
        self._emit(job_id, "INFO", "session idle; result collected")
        self._finish(job_id, result, None, False)

    @staticmethod
    def _last_assistant(messages: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
        for msg in reversed(messages):
            info = msg.get("info") or {}
            if info.get("role") == "assistant":
                return msg
        return None

    async def _fetch_diff(self, session_id: str) -> list[dict[str, Any]]:
        try:
            response = await self._request("get", f"/session/{session_id}/diff")
            response.raise_for_status()
            data = response.json()
            return data if isinstance(data, list) else []
        except Exception:
            logger.warning("could not fetch diff for session %s", session_id)
            return []

    def _build_result(
        self,
        job_id: str,
        session_id: str,
        assistant: dict[str, Any],
        diff: list[dict[str, Any]],
        duration: float,
    ) -> dict[str, Any]:
        texts = [
            str(part.get("text", ""))
            for part in assistant.get("parts") or []
            if part.get("type") == "text" and not part.get("synthetic")
        ]
        summary = " ".join(t.strip() for t in texts if t.strip())
        if not summary:
            summary = "(session completed without assistant text)"
        if len(summary) > _SUMMARY_LIMIT:
            summary = summary[:_SUMMARY_LIMIT] + "..."
        files_changed = [
            str(entry["file"]) for entry in diff if entry.get("file")
        ]
        result = JobResult(
            summary=summary,
            files_changed=files_changed,
            tests_executed=0,
            test_results=[],
            errors=[],
            log_ref=f"opencode:session/{session_id}",
            duration_seconds=duration,
        )
        return result.model_dump(mode="json")

    def _emit(self, job_id: str, level: str, message: str) -> None:
        if self._on_event is not None:
            self._on_event(job_id, level, message)

    def _finish(
        self,
        job_id: str,
        result: Optional[dict[str, Any]],
        error: Optional[str],
        cancelled: bool,
    ) -> None:
        if self._on_finish is not None:
            self._on_finish(job_id, result, error, cancelled)