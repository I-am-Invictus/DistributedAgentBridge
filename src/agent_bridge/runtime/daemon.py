"""The persistent orchestration runtime daemon (Phase 4C).

``RuntimeDaemon`` is the long-lived process that owns orchestration
independently of any OpenCode session, MCP client, or stdio process
lifetime. It *wraps* the existing :class:`~agent_bridge.service.BridgeService`
— there is no second implementation of scheduling, job lifecycle, task
management, or recovery; the daemon adds ownership enforcement, the HTTP
transport, and lifecycle sequencing around the proven components.

Startup sequence (Phase 4C brief §9), reconciled with the Phase 4B
implementation:

1. **Configuration validation** — worker registry + runtime settings, in the
   :class:`BridgeService` constructor (``ConfigError`` on failure).
2. **Persistence initialization and migration** — ``JobStore`` applies the
   versioned additive migration (``SchemaVersionError`` on newer databases).
3. **Exclusive runtime ownership acquisition** — the lease is claimed with
   role ``daemon`` *before* any scheduler or recovery activity; a live peer
   makes startup fail closed (:class:`OwnershipConflictError`).
4. **Worker adapter initialization** — adapters are built with the service.
5. **Non-destructive job reconciliation** — Phase 4B collect-or-reattach
   recovery (:meth:`BridgeService.run_startup_recovery`).
6. **Durable task repair** — ``reconcile_tasks`` inside the same call.
7. **Scheduler activation** — QUEUED dispatch inside the same call.
8. **Runtime readiness publication** — the health endpoint flips to ready;
   operations are refused with ``runtime_not_ready`` until then.
9. **Daemon-owned loops (Phase 4F.2)** — when the registry declares a
   ``manager:`` section, the daemon builds and supervises the engineering
   manager dispatcher (the *only* lifecycle owner: simulations and harnesses
   must never run a second dispatcher against the same database); the
   integration loop executes open worker-result integration requests
   regardless of manager configuration.

Shutdown is graceful: stop accepting, stop scheduling, persist state, stop
monitoring tasks, release the lease. Active *remote* worker sessions and
worktrees are preserved — adapter shutdown cancels local watchers only, and
the next startup reattaches or collects them (Phase 4B). Routine shutdown
never aborts worker sessions; explicit job cancellation is the only path
that does. The manager dispatcher stops at its loop boundary (pending
batches stay un-acked and are redelivered after restart, decisions reused
idempotently); open integration requests stay queued for the next owner.

Ownership loss fences this instance: mutating operations stop, the transport
stops serving, and the process exits non-zero so systemd can restart it
into the (possibly new) ownership state.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any, Optional

from ..service import BridgeService
from .protocol import PROTOCOL_VERSION
from .transport import (
    DEFAULT_HOST,
    DEFAULT_MAX_BODY_BYTES,
    DEFAULT_PORT,
    DEFAULT_REQUEST_TIMEOUT,
    RuntimeHttpServer,
)

logger = logging.getLogger(__name__)

#: Lease tuning defaults mirror the service defaults; the daemon exposes them
#: as CLI options so deployments can tighten ownership fencing.
DEFAULT_LEASE_HEARTBEAT_SECONDS = 10.0
DEFAULT_LEASE_TTL_SECONDS = 60.0
DEFAULT_RECOVERY_MAX_ATTEMPTS = 3
DEFAULT_RECOVERY_RETRY_INTERVAL_SECONDS = 60.0

#: Poll interval for the daemon-owned integration loop (Phase 4F.2). The
#: loop is deterministic DB polling — no LLM, no worker interaction — so an
#: idle iteration is cheap and the interval bounds request latency.
DEFAULT_INTEGRATION_POLL_SECONDS = 2.0

#: Grace period for the manager dispatcher to reach its loop boundary before
#: the shutdown cancels it (a mid-batch cancel leaves the batch un-acked and
#: recoverable; the grace period simply prefers the clean exit).
DEFAULT_MANAGER_STOP_GRACE_SECONDS = 5.0

#: Grace period for an in-flight integration before cancellation. Git work
#: cannot be cancelled mid-subprocess; a cancelled execution leaves its
#: request row open and idempotent re-execution completes it after restart.
DEFAULT_INTEGRATION_STOP_GRACE_SECONDS = 2.0


class OwnershipConflictError(RuntimeError):
    """Another live runtime process already owns this database.

    Raised fail-closed at startup: a daemon never competes with a live
    owner, and never runs read-only (a daemon that cannot own the runtime
    cannot provide the runtime).
    """


class OwnershipLostDuringStartupError(RuntimeError):
    """Ownership was fenced between the claim and the recovery phases."""


class RuntimeDaemon:
    """Owns the orchestration runtime and serves it over loopback HTTP."""

    def __init__(
        self,
        *,
        db_path: str,
        config_path: str,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        token: str,
        lease_heartbeat_seconds: float = DEFAULT_LEASE_HEARTBEAT_SECONDS,
        lease_ttl_seconds: float = DEFAULT_LEASE_TTL_SECONDS,
        recovery_max_attempts: int = DEFAULT_RECOVERY_MAX_ATTEMPTS,
        recovery_retry_interval_seconds: float = (
            DEFAULT_RECOVERY_RETRY_INTERVAL_SECONDS
        ),
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
        exit_requested: Optional[asyncio.Event] = None,
        integration_poll_seconds: float = DEFAULT_INTEGRATION_POLL_SECONDS,
        manager_stop_grace_seconds: float = DEFAULT_MANAGER_STOP_GRACE_SECONDS,
        integration_stop_grace_seconds: float = (
            DEFAULT_INTEGRATION_STOP_GRACE_SECONDS
        ),
        principal_tokens: Optional[dict[str, Any]] = None,
    ) -> None:
        # Startup steps 1-2: configuration validation and persistence
        # initialization/migration happen here (BridgeService constructor).
        self._service = BridgeService(
            db_path,
            config_path,
            lease_heartbeat_seconds=lease_heartbeat_seconds,
            lease_ttl_seconds=lease_ttl_seconds,
            recovery_max_attempts=recovery_max_attempts,
            recovery_retry_interval_seconds=recovery_retry_interval_seconds,
            lease_role="daemon",
            on_ownership_lost=self._on_service_ownership_lost,
            engineering_principals=tuple((principal_tokens or {}).values()),
        )
        self._server = RuntimeHttpServer(
            self._service,
            host=host,
            port=port,
            token=token,
            ready_getter=lambda: self._ready,
            request_timeout=request_timeout,
            max_body_bytes=max_body_bytes,
            principal_tokens=principal_tokens,
        )
        self._ready = False
        self._started = False
        self._stopped = False
        self._ownership_lost = False
        self._exit_requested = exit_requested
        # Phase 4F.2 daemon-owned loops: the engineering manager dispatcher
        # (when configured) and the integration executor loop. Both are
        # supervised here — the daemon is their only lifecycle owner. The
        # integration loop runs as a *daemon thread* on purpose: git work
        # (including a project verification command) cannot be cancelled
        # mid-subprocess, and an asyncio task awaiting ``to_thread`` would
        # make interpreter shutdown wait for it; a daemon thread lets the
        # process exit promptly while the durable request row is re-executed
        # (idempotently) by the next owner.
        self._stop_event: Optional[asyncio.Event] = None
        self._manager_dispatcher: Optional[Any] = None
        self._manager_task: Optional[asyncio.Task] = None
        self._integration_stop: Optional[threading.Event] = None
        self._integration_thread: Optional[threading.Thread] = None
        self._integration_poll_seconds = float(integration_poll_seconds)
        self._manager_stop_grace_seconds = float(manager_stop_grace_seconds)
        self._integration_stop_grace_seconds = float(
            integration_stop_grace_seconds
        )

    # ------------------------------------------------------------ accessors

    @property
    def service(self) -> BridgeService:
        return self._service

    @property
    def server(self) -> RuntimeHttpServer:
        return self._server

    @property
    def bound_port(self) -> int:
        return self._server.bound_port

    @property
    def ready(self) -> bool:
        return self._ready

    @property
    def ownership_lost(self) -> bool:
        return self._ownership_lost

    @property
    def exit_event(self) -> Optional[asyncio.Event]:
        """Event set on SIGTERM/SIGINT or on ownership loss; the supervisor
        awaits it and then calls :meth:`stop`."""
        return self._exit_requested

    @property
    def manager_dispatcher(self) -> Optional[Any]:
        """The daemon-owned manager dispatcher, or None when the registry
        declares no ``manager:`` section or its adapter failed to build."""
        return self._manager_dispatcher

    # ------------------------------------------------------------- lifecycle

    async def start(self) -> None:
        """Run the eight-step startup sequence; raise on any failure.

        On failure after the transport started, the daemon stops itself so
        the caller never observes a half-started runtime.
        """
        # Step 3: exclusive ownership — before any scheduler/recovery work.
        skip = self._service.claim_ownership()
        if skip is not None:
            await self._service.shutdown()
            raise OwnershipConflictError(f"cannot acquire runtime ownership: {skip}")
        # Step 4: worker adapters were initialized with the service.
        # Serve health/ready while recovery runs; operations stay refused
        # with runtime_not_ready until step 8.
        await self._server.start()
        self._started = True
        logger.info(
            "agent-bridge-runtime (protocol v%d) listening on http://%s:%s; "
            "running startup recovery",
            PROTOCOL_VERSION,
            self._server.host,
            self.bound_port,
        )
        # Steps 5-7: non-destructive reconciliation, task repair, dispatch.
        try:
            summary = await self._service.run_startup_recovery()
        except BaseException:
            await self._safe_stop()
            raise
        if self._ownership_lost or summary.get("skipped") is not None:
            reason = summary.get("skipped") or "ownership lost"
            await self._safe_stop()
            raise OwnershipLostDuringStartupError(
                f"runtime ownership lost during startup: {reason}"
            )
        # V2 recovery observes exact persisted sessions before scanning newly
        # eligible responsibilities. It never resends an uncertain prompt.
        await self._service.live.startup_recovery()
        self._service.live.wakeup()
        # Step 8: readiness publication.
        self._ready = True
        logger.info("runtime ready: %s", summary)
        # Step 9 (Phase 4F.2): daemon-owned loops. Started after readiness
        # so a slow or broken manager can never delay or block the runtime.
        self._stop_event = asyncio.Event()
        self._start_manager_dispatcher()
        self._start_integration_loop()

    async def stop(self) -> None:
        """Graceful shutdown: stop accepting, stop scheduling, persist,
        release the lease. Remote worker sessions and worktrees are
        preserved (adapter shutdown cancels local watchers only). The
        daemon-owned manager dispatcher and integration loop stop first:
        pending manager batches stay un-acked (redelivered and reused after
        restart) and open integration requests stay queued."""
        if self._stopped:
            return
        self._stopped = True
        self._ready = False
        logger.info("runtime stopping: ceasing to accept operations")
        await self._server.stop()
        await self._stop_loops()
        await self._service.shutdown()
        logger.info("runtime stopped")

    # ------------------------------------------------------- daemon-owned loops

    def _start_manager_dispatcher(self) -> None:
        """Build and supervise the engineering manager dispatcher when the
        registry declares a ``manager:`` section (Phase 4D/4F.2).

        The daemon is the dispatcher's *only* lifecycle owner: a simulation
        or harness that builds its own dispatcher must target a different
        database, never this runtime (two dispatchers on one store would
        double-process batches; the ownership lease already excludes a
        second daemon). Adapter construction happens lazily at invocation
        time for credentials, so a missing credential environment never
        blocks startup — and any construction failure is logged and
        tolerated: the worker runtime is fully functional without the
        manager.
        """
        manager_config = self._service.config.manager
        if manager_config is None:
            logger.info(
                "manager section not configured; engineering manager disabled"
            )
            return
        try:
            adapter = manager_config.build_adapter()
            dispatcher = self._service.build_manager_dispatcher(
                adapter,
                manager_kinds=tuple(manager_config.event_kinds),
                debounce_seconds=manager_config.debounce_seconds,
                packet_budget_bytes=manager_config.packet_budget_bytes,
                batch_event_limit=manager_config.max_batch_size,
                consumer_prefix=manager_config.consumer_prefix,
                available_workers=self._available_worker_ids,
            )
        except Exception:
            logger.exception(
                "manager dispatcher construction failed; continuing without "
                "the engineering manager (worker runtime unaffected)"
            )
            return
        self._manager_dispatcher = dispatcher
        self._manager_task = asyncio.create_task(
            dispatcher.run_until_stop(
                self._stop_event,
                poll_interval=manager_config.poll_interval_seconds,
            ),
            name="agent-bridge-manager",
        )
        self._manager_task.add_done_callback(self._on_manager_task_done)
        logger.info(
            "engineering manager dispatcher started (poll %.1fs, %d event kinds)",
            manager_config.poll_interval_seconds,
            len(manager_config.event_kinds),
        )

    def _on_manager_task_done(self, task: "asyncio.Task") -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            # run_until_stop catches per-iteration failures; reaching here
            # means an unexpected exit. Worker execution is unaffected —
            # the scheduler and adapters are independent of the dispatcher.
            logger.error(
                "manager dispatch loop terminated unexpectedly; the runtime "
                "continues without manager decisions until restart",
                exc_info=exc,
            )

    def _available_worker_ids(self) -> list[str]:
        try:
            listing = self._service.list_workers()
            return [w.worker_id for w in listing.workers if w.available]
        except Exception:
            return []

    def _start_integration_loop(self) -> None:
        self._integration_stop = threading.Event()
        self._integration_thread = threading.Thread(
            target=self._integration_loop,
            name="agent-bridge-integration",
            daemon=True,
        )
        self._integration_thread.start()
        logger.info(
            "integration loop started (poll %.1fs)",
            self._integration_poll_seconds,
        )

    def _integration_loop(self) -> None:
        """Execute open integration requests (Phase 4F.2).

        Deterministic DB polling in a daemon thread: requests are durable
        rows, so they survive restarts and are executed by the next owner.
        Per-row failures are recorded on their rows and escalate their
        tasks; this loop never raises them into the runtime and never blocks
        worker execution. The executor serializes concurrent calls with the
        MCP-initiated ``integrate_task`` path through its internal lock.
        """
        assert self._integration_stop is not None
        while not self._integration_stop.is_set():
            try:
                self._service.integration_executor.process_pending()
            except Exception:
                logger.exception("integration loop iteration failed")
            self._integration_stop.wait(self._integration_poll_seconds)

    async def _stop_loops(self) -> None:
        """Stop the daemon-owned loops gracefully: signal, give each loop a
        short grace period to reach its boundary, then cancel/abandon.

        Cancellation is safe by construction: the manager dispatcher
        persists decisions before acking batches (an un-acked batch is
        redelivered and its decisions reused), and integration requests are
        durable rows whose execution is idempotent. An integration cancelled
        mid-verification keeps its request row open; the next owner
        completes it.
        """
        if self._stop_event is not None:
            self._stop_event.set()
        manager_task = self._manager_task
        self._manager_task = None
        if manager_task is not None and not manager_task.done():
            _, pending = await asyncio.wait(
                {manager_task}, timeout=self._manager_stop_grace_seconds
            )
            if pending:
                manager_task.cancel()
                try:
                    await manager_task
                except (asyncio.CancelledError, Exception):
                    pass
        if self._integration_stop is not None:
            self._integration_stop.set()
        integration_thread = self._integration_thread
        self._integration_thread = None
        if integration_thread is not None and integration_thread.is_alive():
            # Bounded join: a mid-verification thread outlives the grace
            # period by design (daemon thread; the process must not wait on
            # git subprocesses it cannot cancel).
            integration_thread.join(
                timeout=self._integration_stop_grace_seconds
            )

    async def _safe_stop(self) -> None:
        try:
            await self.stop()
        except Exception:
            logger.exception("error during runtime stop")

    # -------------------------------------------------------- ownership fence

    def _on_service_ownership_lost(self) -> None:
        """Service-level fence hook (called once when the lease is taken
        over by a live peer). Stop serving and ask the supervisor to exit;
        a fenced process must never mutate orchestration state again."""
        self._ownership_lost = True
        if self._exit_requested is not None:
            self._exit_requested.set()
        if self._started and not self._stopped:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            loop.create_task(self._fenced_stop())

    async def _fenced_stop(self) -> None:
        logger.error(
            "runtime ownership lost; this instance is fenced and will exit"
        )
        await self._safe_stop()
