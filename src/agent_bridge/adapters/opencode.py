"""OpenCode worker adapter.

Drives an OpenCode server (``opencode serve``) over its HTTP API so that each
bridge job becomes an *independent* OpenCode session. The adapter talks only to
the OpenCode server; model selection and provider configuration stay inside
OpenCode and are never sent by the bridge.

Endpoint usage (OpenCode 1.18.27, verified empirically against a live server):

- ``POST /session?directory=<path>``      create an isolated session
- ``POST /session/{id}/prompt_async``     submit the task, returns 204
- ``GET  /session/{id}/message``          message log — the completion signal
- ``GET  /session/{id}/diff``             files changed (often empty; the
  ``patch`` message parts are the reliable source for changed files)
- ``POST /session/{id}/abort``            cooperative interrupt
- ``GET  /api/session``                   cross-project session list (no
  metadata in items; reconcile matches the ``agent-bridge <job_id>`` title)
- ``GET  /global/health``                 server liveness

Endpoints that look authoritative but are NOT reliable on 1.18.27 and are
therefore not used: ``GET /session/status`` (the map stays empty while
sessions run), ``POST /api/session/{id}/wait`` (answers 503 while the loop is
actively running), the SSE event streams (global and per-session durable
streams emit only heartbeats unless the experimental event system is enabled),
``GET /session`` for discovery (project-scoped — worktree sessions are
missing), and ``GET /session/{id}/diff`` (often empty).

Completion is therefore derived from the message log: a prompt immediately
creates an assistant *placeholder* (no parts, not completed) which must not be
mistaken for a reply; a turn is finished when its assistant message carries
``time.completed``; the loop is settled when every assistant message is
completed, the newest one carries a text part or an error, and the log has been
stable for a quiet window. A log that stays un-settled and unchanged for the
stall timeout fails the job instead of hanging forever.

Authentication is HTTP Basic. Credentials are read from environment variables
(named by ``username_env``/``password_env``); they are never stored in the
worker registry or logged. Nothing is streamed to the orchestrator: the
watcher collects one compact result once the session settles.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any, Callable, Optional

import httpx2

from ..models import Job, JobResult, WorktreeInfo
from ..worktrees import WorktreeManager
from .base import WorkerAdapter, WorkerUnavailableError

logger = logging.getLogger(__name__)

EventHandler = Callable[[str, str, str], None]
FinishHandler = Callable[[str, Optional[dict[str, Any]], Optional[str], bool], None]

DEFAULT_USERNAME_ENV = "OPENCODE_SERVER_USERNAME"
DEFAULT_PASSWORD_ENV = "OPENCODE_SERVER_PASSWORD"

_DEFAULT_TIMEOUT_SECONDS = 30.0
_DEFAULT_WAIT_TIMEOUT_SECONDS = 21600.0
_DEFAULT_POLL_SECONDS = 1.0
_DEFAULT_QUIET_SECONDS = 5.0
_DEFAULT_STALL_TIMEOUT_SECONDS = 900.0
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
        poll_seconds: float = _DEFAULT_POLL_SECONDS,
        quiet_seconds: float = _DEFAULT_QUIET_SECONDS,
        stall_timeout: float = _DEFAULT_STALL_TIMEOUT_SECONDS,
        health_interval: float = _DEFAULT_HEALTH_INTERVAL_SECONDS,
        worktrees: Optional[WorktreeManager] = None,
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
        self._poll_seconds = float(poll_seconds)
        self._quiet_seconds = float(quiet_seconds)
        self._stall_timeout = float(stall_timeout)
        self._health_interval = float(health_interval)
        self._worktrees = worktrees
        self._on_event = on_event
        self._on_finish = on_finish

        self._client: Optional[httpx2.AsyncClient] = None
        self._sessions: dict[str, str] = {}
        self._worktree_info: dict[str, WorktreeInfo] = {}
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

        directory = job.repo_path
        if self._worktrees is not None:
            # Worktree creation is synchronous git plumbing; keep the event
            # loop responsive on large repositories.
            info = await asyncio.to_thread(
                self._worktrees.create, job.repo_path, job.job_id
            )
            self._worktree_info[job.job_id] = info
            directory = info.path
            self._emit(
                job.job_id,
                "INFO",
                f"worktree ready at {info.path} (branch {info.branch})",
            )

        try:
            session_id = await self._create_session(job, directory)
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

    # ------------------------------------------------------------- reconcile

    async def reconcile(self, job_ids: set[str]) -> int:
        """Abort orphaned OpenCode sessions belonging to ``job_ids``.

        Sessions are located through ``GET /api/session`` (which lists
        sessions across all projects) and matched by the title convention
        ``agent-bridge <job_id>`` set at creation; the legacy ``GET
        /session`` list is project-scoped and misses worktree sessions.
        Liveness cannot be read from ``/session/status`` (the map stays
        empty on 1.18.27), so it is inferred from the message log: a session
        whose assistant turns are not all completed may still be working and
        is aborted so stale work cannot continue untracked. Sessions with no
        messages at all are aborted as well (harmless if already idle).
        Returns the number of sessions aborted.

        Best effort: the session list can lag behind session creation, so a
        crashed-bridge orphan might occasionally be missed; the job-state
        recovery in :meth:`BridgeService.startup` is the authoritative part.
        """
        if not job_ids:
            return 0
        await self._ensure_started()
        response = await self._request("get", "/api/session", params={"limit": 200})
        response.raise_for_status()
        payload = response.json()
        sessions = payload.get("data") if isinstance(payload, dict) else payload
        if not isinstance(sessions, list):
            return 0
        wanted = {f"agent-bridge {job_id}": job_id for job_id in job_ids}
        candidates: dict[str, str] = {}
        for s in sessions:
            if not isinstance(s, dict) or not s.get("id"):
                continue
            title = str(s.get("title") or "")
            if title in wanted:
                candidates[str(s["id"])] = wanted[title]
        if not candidates:
            return 0
        aborted = 0
        for session_id, bridge_job_id in candidates.items():
            try:
                entries = await self._message_entries(session_id)
                assistants = [e for e in entries if e["role"] == "assistant"]
                if assistants and all(e["completed"] for e in assistants):
                    continue  # loop already finished; nothing to reconcile
                abort = await self._request(
                    "post", f"/session/{session_id}/abort", timeout=self._timeout
                )
                abort.raise_for_status()
                aborted += 1
                logger.info(
                    "reconciled orphaned opencode session %s (job %s)",
                    session_id,
                    bridge_job_id,
                )
            except Exception:
                logger.warning(
                    "could not abort orphaned session %s", session_id, exc_info=True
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
        except httpx2.TimeoutException as exc:
            raise WorkerUnavailableError(
                self.worker_id, f"opencode request timed out: {exc}"
            ) from exc
        except (httpx2.RequestError, OSError) as exc:
            self._available = False
            self._last_error = f"opencode server unreachable: {exc}"
            raise WorkerUnavailableError(self.worker_id, self._last_error) from exc

    async def _create_session(self, job: Job, directory: str) -> str:
        response = await self._request(
            "post",
            "/session",
            params={"directory": directory},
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
            await self._await_completion(session_id)
            await self._collect(job_id, session_id, started)
        except asyncio.CancelledError:
            raise
        except WorkerUnavailableError as exc:
            self._emit(job_id, "ERROR", f"watcher stopped: {exc}")
            self._finish(job_id, None, f"opencode connection error: {exc}", False)
        except Exception as exc:
            logger.exception("opencode watcher failed for job %s", job_id)
            self._finish(job_id, None, f"opencode watcher error: {exc}", False)

    async def _await_completion(self, session_id: str) -> None:
        """Poll the session message log until the agent loop has settled.

        Raises :class:`WorkerUnavailableError` when the session makes no
        progress for ``stall_timeout`` seconds (the task failed or stalled)
        or does not settle within ``wait_timeout``.
        """
        deadline = time.monotonic() + self._wait_timeout
        quiet_since: Optional[float] = None
        last_snapshot: Optional[str] = None
        while True:
            entries = await self._message_entries(session_id)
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
                raise WorkerUnavailableError(
                    self.worker_id,
                    f"session {session_id} made no progress for "
                    f"{self._stall_timeout:.0f}s; the worker task failed or stalled",
                )
            if now >= deadline:
                raise WorkerUnavailableError(
                    self.worker_id,
                    f"session {session_id} did not settle within {self._wait_timeout}s",
                )
            await asyncio.sleep(self._poll_seconds)

    async def _message_entries(self, session_id: str) -> list[dict[str, Any]]:
        """Compact, comparable view of the session message log."""
        messages = await self._fetch_messages(session_id)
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
                    "parts": len(parts),
                    "has_text": any(p.get("type") == "text" for p in parts),
                    "has_error": info.get("error") is not None,
                }
            )
        return entries

    @staticmethod
    def _loop_settled(entries: list[dict[str, Any]]) -> bool:
        """True when the loop finished: every assistant turn completed and
        the newest one carries a text reply or an error.

        An assistant placeholder (queued prompt, no parts, not completed)
        and turns still pending tool execution never satisfy this, so the
        watcher cannot collect mid-flight.
        """
        assistants = [e for e in entries if e["role"] == "assistant"]
        if not assistants or not all(e["completed"] for e in assistants):
            return False
        last = max(assistants, key=lambda e: e["created"])
        return bool(last["has_text"] or last["has_error"])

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
        result = self._build_result(
            job_id, session_id, assistant, diff, duration, messages
        )
        self._emit(job_id, "INFO", "session settled; result collected")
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
        messages: Optional[list[dict[str, Any]]] = None,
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
        worktree = self._worktree_info.get(job_id)
        if worktree is not None:
            summary += (
                f"\nworktree: {worktree.path} (branch {worktree.branch})"
            )
        files_changed = self._changed_files(messages or [], diff)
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

    @staticmethod
    def _changed_files(
        messages: list[dict[str, Any]], diff: list[dict[str, Any]]
    ) -> list[str]:
        """Changed files from the session's ``patch`` message parts.

        The ``/session/{id}/diff`` endpoint often returns an empty list even
        after successful runs (1.18.27), while patch parts reliably carry the
        touched file paths. The diff endpoint remains as a fallback.
        """
        files: list[str] = []
        seen: set[str] = set()
        for msg in messages:
            for part in msg.get("parts") or []:
                if part.get("type") != "patch":
                    continue
                for entry in part.get("files") or []:
                    path = str(entry)
                    if "__pycache__" in path or path in seen:
                        continue
                    seen.add(path)
                    files.append(path)
        if not files:
            files = [str(entry["file"]) for entry in diff if entry.get("file")]
        return files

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