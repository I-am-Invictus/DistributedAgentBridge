"""OpenCode session driver — the reusable core for driving an OpenCode server.

Extracted from :class:`~agent_bridge.adapters.opencode.OpenCodeAdapter`
(Phase 3B, milestone M1) so the same empirically-verified session lifecycle
(create -> prompt -> watch -> collect -> abort -> recover) can be reused by
every local :class:`OpenCodeAdapter` worker instance — the bridge runs N
independent workers, each its own adapter instance over this shared engine
(see docs/adr/0001-local-execution-independent-inference.md). The driver
owns the OpenCode HTTP client, the per-job session
map, the completion watchers, and the health monitor. It deliberately does
**not** own workspace provisioning (git worktrees): callers supply the
``directory`` in which each session runs, via :meth:`submit` (which uses
``job.repo_path``) or the lower-level :meth:`start_session` (which takes an
explicit directory).

Phase 4B: restart recovery is *collect-or-reattach* (:meth:`recover_jobs`)
instead of the old abort-and-fail ``reconcile``. A session that settled
while the bridge was down has its result collected through the same
collector as the live watcher; a session still running gets a fresh watcher;
an unlocatable session becomes pending for bounded retries. Recoverable work
is never aborted merely because the bridge restarted.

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
worker registry or logged. Nothing is streamed to the orchestrator: the watcher
collects one compact result once the session settles.

See docs/opencode-adapter.md for the full empirical findings this encodes.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from typing import Any, Callable, Optional, Sequence

import httpx2

from ..models import Job, JobResult, JobState
from ..telemetry import parse_opencode_messages
from .base import (
    RecoveryReport,
    WorkerAdapter,
    WorkerExecutionBudgetExceededError,
    WorkerProgressStalledError,
    WorkerUnavailableError,
)

logger = logging.getLogger(__name__)

EventHandler = Callable[[str, str, str], None]
TelemetryHandler = Callable[[dict[str, Any]], None]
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


class OpenCodeSessionDriver(WorkerAdapter):
    """Maps bridge jobs onto independent OpenCode sessions.

    Reusable session-driving core. Subclasses (e.g. the local
    :class:`~agent_bridge.adapters.opencode.OpenCodeAdapter`) may override
    :meth:`submit` to provision a workspace first and :meth:`workspace_note`
    to enrich collected results; the base :meth:`submit` runs each session in
    ``job.repo_path`` with no workspace provisioning.
    """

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
        execution_budget_seconds: Optional[float] = None,
        health_interval: float = _DEFAULT_HEALTH_INTERVAL_SECONDS,
        on_event: Optional[EventHandler] = None,
        on_telemetry: Optional[TelemetryHandler] = None,
        on_finish: Optional[FinishHandler] = None,
        on_availability_changed: Optional[Callable[[str, bool], None]] = None,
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
        if execution_budget_seconds is not None and float(execution_budget_seconds) <= 0:
            raise ValueError("execution_budget_seconds must be positive")
        self._default_execution_budget = (
            float(execution_budget_seconds)
            if execution_budget_seconds is not None
            else None
        )
        self._health_interval = float(health_interval)
        self._on_event = on_event
        self._on_telemetry = on_telemetry
        self._on_finish = on_finish
        self._on_availability_changed = on_availability_changed

        self._client: Optional[httpx2.AsyncClient] = None
        self._sessions: dict[str, str] = {}
        self._watchers: dict[str, asyncio.Task[None]] = {}
        self._health_task: Optional[asyncio.Task[None]] = None
        self._available = True
        self._last_error: Optional[str] = None
        self._last_telemetry_signature: dict[str, str] = {}
        self._execution_budgets: dict[str, float] = {}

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
        """Run ``job`` as an OpenCode session in ``job.repo_path``.

        No workspace provisioning: the caller is responsible for any isolated
        directory (see :meth:`start_session` for an explicit directory).
        """
        if job.job_id in self._sessions:
            raise WorkerUnavailableError(
                self.worker_id, f"job {job.job_id} already submitted"
            )
        await self._ensure_started()
        await self.start_session(job, job.repo_path)

    async def start_session(self, job: Job, directory: str) -> str:
        """Create the session for ``job`` in ``directory``, prompt it, and
        spawn the completion watcher. Returns the session id.

        The caller must have already checked for a duplicate submission and
        started the client (see :meth:`submit`).
        """
        budget = (job.metadata or {}).get(
            "execution_budget_seconds", self._default_execution_budget
        )
        if budget is not None:
            try:
                budget = float(budget)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    "job metadata execution_budget_seconds must be a number"
                ) from exc
            if budget <= 0:
                raise ValueError(
                    "job metadata execution_budget_seconds must be positive"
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
        if budget is not None:
            self._execution_budgets[job.job_id] = float(budget)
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
        return session_id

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

    # -------------------------------------------------------------- recovery

    #: This adapter observes worker-side state and can classify interrupted
    #: jobs (Phase 4B collect-or-reattach recovery).
    supports_recovery = True

    async def recover_jobs(self, jobs: Sequence[Job]) -> RecoveryReport:
        """Classify interrupted jobs from worker-side evidence.

        For each non-terminal job, the session is located through
        ``GET /api/session`` matched by the ``agent-bridge <job_id>`` title
        convention (the legacy ``GET /session`` list is project-scoped and
        misses worktree sessions), then classified from the message log:

        - **settled** (every assistant turn completed, newest carries text or
          error): the result is collected through the same path as a live
          watch — a job whose worker finished during the outage is recovered,
          not destroyed.
        - **still running** (unsettled, or no messages yet): a watcher is
          reattached; the job stays RUNNING and completes normally later.
        - **unlocatable** (session list can lag creation by minutes, or the
          endpoint is unreachable): the job becomes *pending* for bounded
          retries managed by the service.

        ``CANCEL_REQUESTED`` jobs are the single abort case: the cancel
        request survives the restart and is honored (the service then
        confirms the cancellation).

        Never aborts a recoverable session and never fails a job solely
        because its original watcher no longer exists.
        """
        report = RecoveryReport()
        if not jobs:
            return report
        await self._ensure_started()
        try:
            sessions_by_title = await self._bridge_sessions_by_title()
        except WorkerUnavailableError as exc:
            for job in jobs:
                report.resolved.add(job.job_id)
                report.pending.append(job.job_id)
                report.reasons[job.job_id] = f"worker endpoint unreachable: {exc}"
            return report

        for job in jobs:
            title = f"agent-bridge {job.job_id}"
            session_id = sessions_by_title.get(title)

            if job.state is JobState.CANCEL_REQUESTED:
                # The cancel request survives the restart: honor it.
                report.resolved.add(job.job_id)
                report.cancelled.append(job.job_id)
                if session_id is not None:
                    try:
                        abort = await self._request(
                            "post", f"/session/{session_id}/abort",
                            timeout=self._timeout,
                        )
                        abort.raise_for_status()
                        report.reasons[job.job_id] = (
                            "cancel request honored; session aborted"
                        )
                    except Exception:
                        logger.warning(
                            "could not abort session %s for cancelled job %s",
                            session_id, job.job_id, exc_info=True,
                        )
                        report.reasons[job.job_id] = (
                            "cancel request honored; session abort failed"
                        )
                else:
                    report.reasons[job.job_id] = (
                        "cancel request honored; no session found"
                    )
                continue

            if job.state not in (JobState.ASSIGNED, JobState.RUNNING):
                continue

            if session_id is None:
                report.resolved.add(job.job_id)
                report.pending.append(job.job_id)
                report.reasons[job.job_id] = (
                    "worker session not located (the session list can lag "
                    "session creation by minutes); bounded retries apply"
                )
                continue

            try:
                entries = await self._message_entries(session_id)
            except WorkerUnavailableError as exc:
                report.resolved.add(job.job_id)
                report.pending.append(job.job_id)
                report.reasons[job.job_id] = f"session state unreadable: {exc}"
                continue

            if self._loop_settled(entries):
                # Settled during the outage: collect, do not abort.
                report.resolved.add(job.job_id)
                report.collected.append(job.job_id)
                self._sessions[job.job_id] = session_id
                await self._collect(job.job_id, session_id, started=None)
            else:
                report.resolved.add(job.job_id)
                report.reattached.append(job.job_id)
                report.reasons[job.job_id] = (
                    "session still active; watcher reattached"
                )
                existing = self._watchers.get(job.job_id)
                if existing is None or existing.done():
                    self._sessions[job.job_id] = session_id
                    watcher = asyncio.create_task(
                        self._watch(job.job_id, session_id)
                    )
                    self._watchers[job.job_id] = watcher
                    watcher.add_done_callback(
                        lambda _t, jid=job.job_id: self._watchers.pop(jid, None)
                    )
        return report

    async def _bridge_sessions_by_title(self) -> dict[str, str]:
        """Map ``agent-bridge <job_id>`` titles to session ids via
        ``GET /api/session`` (cross-project; items carry no metadata on
        1.18.27, so the title is the join key). Last match wins."""
        response = await self._request("get", "/api/session", params={"limit": 200})
        response.raise_for_status()
        payload = response.json()
        sessions = payload.get("data") if isinstance(payload, dict) else payload
        if not isinstance(sessions, list):
            return {}
        by_title: dict[str, str] = {}
        for s in sessions:
            if not isinstance(s, dict) or not s.get("id"):
                continue
            title = str(s.get("title") or "")
            if title.startswith("agent-bridge "):
                by_title[title] = str(s["id"])
        return by_title

    # -------------------------------------------------------------- internal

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
            self._set_available(False)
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
                self._set_available(bool(body.get("healthy", False)))
                if self._available:
                    self._last_error = None
            except asyncio.CancelledError:
                raise
            except Exception:
                self._set_available(False)
            await asyncio.sleep(self._health_interval)

    def _set_available(self, available: bool) -> None:
        """Update cached availability and fire the transition callback.

        The service uses a False->True transition (worker recovery) to
        trigger a dispatch sweep, so queued jobs drain without waiting for
        the next submit or restart (decision D4). The callback fires only on
        actual transitions; callback errors are logged, never propagated.
        """
        if available == self._available:
            return
        self._available = available
        if self._on_availability_changed is not None:
            try:
                # Phase 4B: the worker id rides along so the service can
                # emit worker-scoped availability events.
                self._on_availability_changed(self.worker_id, available)
            except Exception:
                logger.warning(
                    "availability callback failed for %s", self.worker_id, exc_info=True
                )

    async def _watch(self, job_id: str, session_id: str) -> None:
        started = time.monotonic()
        try:
            await self._await_completion(session_id, job_id=job_id)
            await self._collect(job_id, session_id, started)
        except asyncio.CancelledError:
            raise
        except WorkerUnavailableError as exc:
            self._emit(job_id, "ERROR", f"watcher stopped: {exc}")
            self._finish(job_id, None, f"opencode connection error: {exc}", False)
        except (WorkerProgressStalledError, WorkerExecutionBudgetExceededError) as exc:
            await self._reconcile_stalled_session(job_id, session_id, exc)
        except Exception as exc:
            logger.exception("opencode watcher failed for job %s", job_id)
            self._finish(job_id, None, f"opencode watcher error: {exc}", False)
        finally:
            self._execution_budgets.pop(job_id, None)

    async def _await_completion(self, session_id: str, *, job_id: Optional[str] = None) -> None:
        """Poll the session message log until the agent loop has settled.

        Raises :class:`WorkerUnavailableError` when the session makes no
        progress for ``stall_timeout`` seconds (the task failed or stalled)
        or does not settle within ``wait_timeout``.
        """
        budget = self._execution_budgets.get(job_id or "")
        deadline = time.monotonic() + min(
            self._wait_timeout, budget if budget is not None else self._wait_timeout
        )
        quiet_since: Optional[float] = None
        last_snapshot: Optional[str] = None
        while True:
            entries = await self._message_entries(session_id, publish_job_id=job_id)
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
                raise WorkerProgressStalledError(
                    self.worker_id, session_id, self._stall_timeout
                )
            if now >= deadline:
                if budget is not None and budget <= self._wait_timeout:
                    raise WorkerExecutionBudgetExceededError(
                        self.worker_id, session_id, budget
                    )
                raise WorkerUnavailableError(
                    self.worker_id,
                    f"session {session_id} did not settle within {self._wait_timeout}s",
                )
            await asyncio.sleep(self._poll_seconds)

    async def _reconcile_stalled_session(
        self,
        job_id: str,
        session_id: str,
        error: WorkerProgressStalledError | WorkerExecutionBudgetExceededError,
    ) -> None:
        """Reconcile worker state before publishing a watchdog failure."""
        try:
            entries = await self._message_entries(session_id, publish_job_id=job_id)
            if self._loop_settled(entries):
                await self._collect(job_id, session_id, started=None)
                return
            aborted = await self.cancel(job_id)
            self._emit(
                job_id,
                "WARN",
                f"progress watchdog reconciled session {session_id}: "
                f"abort acknowledged={aborted}",
            )
            entries = await self._message_entries(session_id, publish_job_id=job_id)
            if self._loop_settled(entries):
                await self._collect(job_id, session_id, started=None)
                return
            if not aborted:
                # Do not publish a terminal failure: the remote session may
                # still be changing the worktree, so a READY task could be
                # dispatched concurrently. Leave the durable job RUNNING for
                # restart reconciliation/operator inspection.
                self._emit(
                    job_id,
                    "ERROR",
                    f"worker session {session_id} remained active after "
                    "watchdog reconciliation; retry blocked",
                )
                return
            self._finish(job_id, None, str(error), False)
        except Exception as exc:
            logger.exception("stalled session reconciliation failed for %s", job_id)
            self._finish(
                job_id,
                None,
                f"worker session reconciliation failed: {exc}",
                False,
            )

    async def _publish_telemetry(self, session_id: str, job_id: Optional[str], messages: list[dict[str, Any]]) -> None:
        if self._on_telemetry is None:
            return
        try:
            record = parse_opencode_messages(messages, session_id=session_id,
                                             job_id=job_id, worker_id=self.worker_id)
            signature = repr((record.get("last_activity"), record["tools"], record.get("inference")))
            if self._last_telemetry_signature.get(session_id) == signature:
                return
            self._last_telemetry_signature[session_id] = signature
            self._on_telemetry(record)
        except Exception:
            logger.debug("telemetry collection failed for session %s", session_id, exc_info=True)

    async def _message_entries(self, session_id: str, *, publish_job_id: Optional[str] = None) -> list[dict[str, Any]]:
        """Compact, comparable view of the session message log."""
        messages = await self._fetch_messages(session_id)
        if publish_job_id is not None:
            await self._publish_telemetry(session_id, publish_job_id, messages)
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
                    # Tool execution can make progress without changing the
                    # message shape used by the settlement check. Keep only
                    # a comparable fingerprint so the watchdog does not
                    # mistake an active tool for a stalled session.
                    "progress": hashlib.sha256(
                        json.dumps(msg, sort_keys=True, default=str).encode("utf-8")
                    ).hexdigest(),
                }
            )
        return entries

    @staticmethod
    def _loop_settled(entries: list[dict[str, Any]]) -> bool:
        """True when the loop finished: every assistant turn completed and
        the newest one carries a text reply or an error.

        An assistant placeholder (queued prompt, no parts, not completed) and
        turns still pending tool execution never satisfy this, so the watcher
        cannot collect mid-flight.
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
        self, job_id: str, session_id: str, started: Optional[float]
    ) -> None:
        # ``started=None`` marks a recovery collection (Phase 4B): the job's
        # original execution start is unknown after a restart, so the result
        # carries no duration rather than a fabricated one.
        duration = (
            round(time.monotonic() - started, 3) if started is not None else None
        )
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
        if result.get("model_used") or result.get("input_tokens") is not None:
            self._emit(
                job_id,
                "INFO",
                "telemetry: model="
                f"{result.get('model_used') or 'unknown'} "
                f"tokens in={result.get('input_tokens')} "
                f"out={result.get('output_tokens')} "
                f"reasoning={result.get('reasoning_tokens')}",
            )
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
        duration: Optional[float],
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
        note = self.workspace_note(job_id)
        if note:
            summary += f"\n{note}"
        files_changed = self._changed_files(messages or [], diff)
        model_used, tokens = self._telemetry(messages or [])
        result = JobResult(
            summary=summary,
            files_changed=files_changed,
            tests_executed=0,
            test_results=[],
            errors=[],
            log_ref=f"opencode:session/{session_id}",
            duration_seconds=duration,
            model_used=model_used,
            input_tokens=tokens.get("input"),
            output_tokens=tokens.get("output"),
            reasoning_tokens=tokens.get("reasoning"),
        )
        return result.model_dump(mode="json")

    @staticmethod
    def _telemetry(
        messages: list[dict[str, Any]],
    ) -> tuple[Optional[str], dict[str, int]]:
        """Model + token usage from the session's assistant messages.

        On OpenCode 1.18.27 the assistant ``info`` carries the model as flat
        ``modelID``/``providerID`` strings and usage as ``tokens``
        (``{total, input, output, reasoning, cache}``) — the wire shape
        verified against a live server run (plan §9 R2, acceptance A1). The
        published OpenAPI schema instead describes a nested ``model`` object
        (``{id, providerID, variant?}``), which is still accepted for
        compatibility. The model reported is the last one seen in the log;
        tokens are summed over *all* assistant turns because an agentic job
        produces many. Missing telemetry yields ``(None, {})`` so results
        stay backward compatible.
        """
        model_used: Optional[str] = None
        totals = {"input": 0, "output": 0, "reasoning": 0}
        seen_tokens = False
        for msg in messages:
            info = msg.get("info") or {}
            if info.get("role") != "assistant":
                continue
            model_id = info.get("modelID")
            provider_id = info.get("providerID")
            if (
                isinstance(model_id, str)
                and model_id
                and isinstance(provider_id, str)
                and provider_id
            ):
                model_used = f"{provider_id}/{model_id}"
            else:
                model = info.get("model")
                if isinstance(model, dict) and model.get("id") and model.get("providerID"):
                    model_used = f"{model['providerID']}/{model['id']}"
            tokens = info.get("tokens")
            if isinstance(tokens, dict):
                seen_tokens = True
                for key in totals:
                    value = tokens.get(key)
                    if isinstance(value, (int, float)):
                        totals[key] += int(value)
        if not seen_tokens:
            return model_used, {}
        return model_used, totals

    def workspace_note(self, job_id: str) -> Optional[str]:
        """Optional one-line note appended to the collected summary.

        The base driver adds none; the local OpenCode adapter overrides this to
        surface the job's git worktree. Remote/standalone use leaves it None.
        """
        return None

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
