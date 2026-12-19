"""Application service layer: wires storage, job management, scheduler, and
worker adapters into the operations exposed by the MCP server.

Deployment details (hostnames, endpoints, model names) enter only through the
YAML registry loaded in the constructor; this module never resolves anything
network-related itself.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Callable, Iterator, Optional

try:  # POSIX file locking serializes lease claims (Phase 4C ownership).
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX: best-effort claims
    fcntl = None  # type: ignore[assignment]

from .adapters.base import RecoveryReport, WorkerAdapter
from .adapters.opencode import (
    DEFAULT_PASSWORD_ENV,
    DEFAULT_USERNAME_ENV,
    OpenCodeAdapter,
)
from .config import BridgeConfig, ConfigError, CostPolicyConfig, load_workers
from .integration import IntegrationExecutor
from .jobs import JobManager
from .models import (
    ERROR_CLASS_INFRASTRUCTURE,
    TERMINAL_STATES,
    CancelResponse,
    EventBatchResponse,
    EventRecord,
    Integration,
    JobAwaitResponse,
    JobLogRecord,
    JobResult,
    JobResultResponse,
    JobStartedResponse,
    JobState,
    JobStatusManyResponse,
    JobStatusResponse,
    Project,
    Task,
    TaskAttempt,
    TaskListResponse,
    TaskState,
    TaskSubmitResponse,
    WorkerConfig,
    WorkerListResponse,
    classify_job_error,
    utc_now,
)
from .manager.cost import OVERRIDE_KEYS, BudgetStore, BudgetTracker
from .manager.decisions import DecisionApplier
from .manager.escalation import EscalationTracker
from .manager.integration_auth import IntegrationAuthPolicy
from .manager.metrics import MetricsStore
from .manager.principal_service import PrincipalWorkflow
from .manager.principal_store import PrincipalStore
from .manager.store import ManagerStore
from .scheduler import Scheduler
from .storage import InvalidTransitionError, JobStore
from .taskstore import TaskConflictError, TaskNotFoundError, TaskStore
from .telemetry import collect_worktree
from .tasks import TaskManager
from .worker import MockWorker
from .worktrees import WorktreeManager

logger = logging.getLogger(__name__)


def _elapsed_seconds(start: Optional[str], end: Optional[str] = None) -> Optional[float]:
    if not start:
        return None
    try:
        started = datetime.fromisoformat(start)
        finished = datetime.fromisoformat(end) if end else datetime.now(timezone.utc)
        return max(0.0, round((finished - started).total_seconds(), 3))
    except (TypeError, ValueError):
        return None

#: Lease heartbeat/TTL defaults (decision D3): the owner refreshes
#: ``heartbeat_at`` every ``lease_heartbeat_seconds``; a lease whose
#: heartbeat is older than ``lease_ttl_seconds`` is stale and may be taken
#: over by another bridge process.
_DEFAULT_LEASE_HEARTBEAT_SECONDS = 10.0
_DEFAULT_LEASE_TTL_SECONDS = 60.0
LOST_DURING_STARTUP = "ownership lost during startup"

#: Phase 4B bounded-reconciliation defaults: a job whose worker session
#: cannot be located is retried this many times (including the initial
#: startup classification) over ``recovery_retry_interval`` seconds before
#: it is failed with an explicit infrastructure-classified error. The
#: OpenCode session list is documented to lag session creation by minutes,
#: so the window must outlast typical lag; the values are configurable.
_DEFAULT_RECOVERY_MAX_ATTEMPTS = 3
_DEFAULT_RECOVERY_RETRY_INTERVAL_SECONDS = 60.0

#: ``worker_await`` bounds (Phase 4A §8.1): OpenCode registers this bridge
#: with a 30 s tool timeout, so the bounded wait must stay strictly below it.
_AWAIT_MAX_SECONDS = 25.0
_AWAIT_POLL_SECONDS = 0.25

#: Lease payload role identifying the kind of runtime owner (Phase 4C).
LEASE_ROLE_BRIDGE = "bridge"
LEASE_ROLE_DAEMON = "daemon"

#: Project metadata keys an operator may set through
#: ``BridgeService.update_project_metadata`` (Phase 4F.2). Closed set with
#: value types: ``autonomous_integration`` opts a project into unattended
#: executor integration (default off — merged directives stay record-only),
#: ``verification_command`` is run in the staging worktree before a merge is
#: landed. Orchestration mode keeps its dedicated ``set_project_mode`` path.
PROJECT_METADATA_KEYS: dict[str, type] = {
    "autonomous_integration": bool,
    "verification_command": str,
    "integration_target_branch": str,
    "registration_mode": str,
    "repository_branch": str,
    "repository_revision": str,
    "repository_dirty": bool,
}


class OwnershipLostError(ValueError):
    """A mutating operation was refused because this process does not hold
    authoritative runtime ownership (Phase 4C).

    Subclasses :class:`ValueError` so existing callers and MCP tool handlers
    that catch ``ValueError`` keep working unchanged; the dedicated type lets
    the runtime transport map it to a distinct ``ownership_lost`` error code
    instead of a generic invalid-request. Raised in two situations:

    * this process owned the lease but was fenced by a live takeover;
    * this in-process service detected a live persistent daemon owning the
      database and must never compete with it for dispatch.
    """


class BridgeService:
    """Owns the job store and scheduler; exposes coarse-grained operations."""

    def __init__(
        self,
        db_path: str,
        config_path: str,
        *,
        lease_heartbeat_seconds: float = _DEFAULT_LEASE_HEARTBEAT_SECONDS,
        lease_ttl_seconds: float = _DEFAULT_LEASE_TTL_SECONDS,
        recovery_max_attempts: int = _DEFAULT_RECOVERY_MAX_ATTEMPTS,
        recovery_retry_interval_seconds: float = (
            _DEFAULT_RECOVERY_RETRY_INTERVAL_SECONDS
        ),
        lease_role: str = LEASE_ROLE_BRIDGE,
        on_ownership_lost: Optional[Callable[[], None]] = None,
        engineering_principals: tuple = (),
    ) -> None:
        self._db_path = str(db_path)
        self._config: BridgeConfig = load_workers(config_path)
        from .secure_execution import SecureExecution
        self.secure_execution = (SecureExecution(self._config.secure_execution)
                                 if self._config.secure_execution is not None else None)
        self._store = JobStore(db_path)
        try:
            SecureExecution.bind_store(self._store, self.secure_execution)
        except Exception:
            self._store.close()
            raise
        from .organization import Organization
        self.organization = Organization(self._store, engineering_principals)
        if self.secure_execution is not None and self.secure_execution.roles:
            configured = self.secure_execution.roles
            principals = self.organization._principals
            if any(pid not in principals or not principals[pid].projects or principals[pid].role not in
                   {'chief_engineer', 'engineering_manager', 'worker'} for pid in configured) or {
                       pid for pid in configured if principals[pid].role == 'worker'
                   } != set(self.secure_execution.config.worker_principals):
                self._store.close()
                raise ValueError('confined OpenCode roles must match the server principal registry')
        self.organization.secure_execution = self.secure_execution
        self._manager = JobManager(self._store)
        #: Phase 4B durable task layer (additive; direct-mode jobs without a
        #: task_id are unaffected).
        self._task_store = TaskStore(self._store)
        self._restore_project_grants()
        from .organization_live import ActivationCoordinator
        self._live = ActivationCoordinator(self)
        from .organization_live_handoff import EngineeringHandoffCoordinator
        self._handoffs = EngineeringHandoffCoordinator(self)
        self.organization.set_commit_hook(lambda _project_id: (self._handoffs.wakeup(), self._live.wakeup()))
        self._tasks = TaskManager(self._task_store, self._manager)
        #: Phase 4D: cost-first telemetry counters (shares the JobStore
        #: connection/lock; additive to the existing event log).
        self._metrics = MetricsStore(self._store)
        self._lease_heartbeat_seconds = float(lease_heartbeat_seconds)
        self._lease_ttl_seconds = float(lease_ttl_seconds)
        self._recovery_max_attempts = max(1, int(recovery_max_attempts))
        self._recovery_retry_interval = float(recovery_retry_interval_seconds)
        #: Phase 4C: role recorded in the lease payload; ``"daemon"`` marks
        #: the persistent runtime owner, ``"bridge"`` the in-process runtime.
        self._lease_role = lease_role
        #: Phase 4C: invoked once when this service is fenced by a live
        #: takeover (the persistent daemon uses it to stop serving).
        self._on_ownership_lost = on_ownership_lost
        #: job_id -> recovery bookkeeping (attempts/first/last/reason) for
        #: jobs whose worker session could not be located at startup.
        self._pending_recovery: dict[str, dict[str, Any]] = {}
        self._recovery_task: Optional[asyncio.Task[None]] = None
        #: ``lease_id`` of the lease this process owns; ``None`` until
        #: startup claims/takes over the lease. Every dispatch point
        #: re-checks it against the lease file, so a bridge taken over by a
        #: live peer stops dispatching even while still alive (decision D3).
        self._lease_id: Optional[str] = None
        self._lease_started_at: Optional[str] = None
        self._ownership_lost = False
        self._lease_task: Optional[asyncio.Task[None]] = None
        #: Phase 4C: set when a *live persistent daemon* owns this database
        #: (lease role ``daemon``). The in-process service then serves reads
        #: only and refuses every dispatching operation — it must never
        #: compete with the daemon for scheduling or recovery.
        self._daemon_owned = False
        self._daemon_owner_pid: Optional[int] = None
        #: Phase 4C: set when a lease claim was *skipped* because a live
        #: runtime peer owns the database. Such a read-only peer never
        #: dispatches (startup or sweeps); a service that never claimed a
        #: lease at all (standalone/embedded use) keeps full behavior.
        self._read_only_peer = False
        self._scheduler = Scheduler(
            self._manager,
            inference_groups=self._config.inference_groups,
            dispatch_allowed=self._project_dispatch_allowed,
        )
        #: Pending event-driven dispatch sweeps (decision D4); kept referenced
        #: so the event loop does not garbage-collect them mid-flight.
        self._sweep_tasks: set[asyncio.Task[None]] = set()
        for worker in self._config.workers:
            adapter = self._build_adapter(worker)
            self._scheduler.register(worker, adapter)

        # Phase 4E: principal-engineer interface + cost-first controls. These
        # components are built once per service and shared by the principal
        # workflow, the manager dispatcher, and the MCP/runtime surfaces so
        # escalation budget accounting and integration authorization are
        # consistent everywhere. Defaults are safe by construction: with no
        # ``cost:`` registry section the policy is economy-hybrid with
        # external inference disabled and zero automatic budget.
        self._manager_store = ManagerStore(self._store)
        self._budget_store = BudgetStore(self._store)
        self._cost_policy: CostPolicyConfig = self._config.cost or CostPolicyConfig()
        self._budget = BudgetTracker(
            self._budget_store, self._cost_policy, metrics=self._metrics
        )
        self._integration_auth = IntegrationAuthPolicy(
            mode=self._config.integration_auth_mode
        )
        self._escalation = EscalationTracker(
            self._manager_store,
            self._store,
            self._metrics,
            task_store=self._task_store,
            budget_tracker=self._budget,
        )
        self._applier = DecisionApplier(
            self._tasks,
            self._task_store,
            self._escalation,
            job_store=self._store,
            integration_auth=self._integration_auth,
        )
        # Phase 4F.2: the safe Git integration executor. Requests are durable
        # rows; the owning daemon drives ``process_pending_integrations`` in
        # its integration loop, and the MCP surface exposes explicit
        # operator-initiated integration via ``integrate_task``. The executor
        # shares the service's authorization policy and escalation tracker so
        # decision-time and execution-time checks are identical.
        self._integration_executor = IntegrationExecutor(
            task_store=self._task_store,
            job_store=self._store,
            auth_policy=self._integration_auth,
            task_manager=self._tasks,
            escalation_tracker=self._escalation,
        )
        self._principal_store = PrincipalStore(self._store)
        self._principal_workflow = PrincipalWorkflow(
            job_store=self._store,
            task_store=self._task_store,
            task_manager=self._tasks,
            manager_store=self._manager_store,
            principal_store=self._principal_store,
            metrics=self._metrics,
            applier=self._applier,
            escalation_tracker=self._escalation,
            packet_budget_bytes=self._cost_policy.max_context_bytes,
            packets_dir=os.path.join(
                os.path.dirname(os.path.abspath(self._db_path)),
                "principal_packets",
            ),
        )

    # -------------------------------------------------------------- accessors

    @property
    def manager(self) -> JobManager:
        return self._manager

    @property
    def store(self) -> JobStore:
        return self._store

    @property
    def task_store(self) -> TaskStore:
        return self._task_store

    @property
    def tasks(self) -> TaskManager:
        return self._tasks

    @property
    def metrics(self) -> MetricsStore:
        return self._metrics

    @property
    def scheduler(self) -> Scheduler:
        return self._scheduler

    @property
    def config(self) -> BridgeConfig:
        return self._config

    @property
    def live(self) -> ActivationCoordinator:
        return self._live

    @property
    def handoffs(self):
        return self._handoffs

    def register_live_binding(self, binding: Any, adapter: Any) -> None:
        """Register an operator-configured V2 role binding for this runtime."""
        self._live.register_binding(binding, adapter)

    @property
    def integration_executor(self) -> IntegrationExecutor:
        """The Phase 4F.2 safe Git integration executor (request-driven)."""
        return self._integration_executor

    @property
    def lease_path(self) -> str:
        """File claiming startup-recovery ownership for this database."""
        return self._db_path + ".lease"

    @property
    def lease_role(self) -> str:
        """The role this service records when it owns the lease (4C)."""
        return self._lease_role

    @property
    def daemon_owned(self) -> bool:
        """True when a live persistent daemon owns this database (Phase 4C).

        While set, this in-process service serves reads only: every
        dispatching operation is refused so it can never compete with the
        daemon for scheduling, recovery, or worker execution.
        """
        return self._daemon_owned

    # ------------------------------------------------------------ bridge lease

    @contextmanager
    def _lease_claim_lock(self) -> Iterator[None]:
        """Serialize lease claims across processes (Phase 4C).

        The claim decision (read the lease, decide owner, write the lease)
        runs under an exclusive ``flock`` on ``<db>.lease.lock`` so two
        runtimes starting simultaneously cannot both conclude they own the
        database. The lock file is persistent and never removed; the
        heartbeat path writes without the lock (last-writer-wins, documented
        in :meth:`_write_lease`) and every dispatch point re-reads the lease,
        so the lock only guards the claim decision itself. On platforms
        without ``fcntl`` the claim degrades to the previous best-effort
        behavior.
        """
        if fcntl is None:
            yield
            return
        try:
            handle = open(self.lease_path + ".lock", "a+")
        except OSError:
            logger.warning(
                "could not open lease claim lock for %s; claiming without "
                "cross-process serialization",
                self.lease_path,
            )
            yield
            return
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()

    def _read_lease(self) -> Optional[dict[str, Any]]:
        try:
            with open(self.lease_path, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    @staticmethod
    def _pid_alive(pid: Any) -> bool:
        try:
            os.kill(int(pid), 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True  # exists, but owned by another user
        except (OSError, ValueError, TypeError):
            return False
        return True

    def _write_lease(self) -> None:
        """Atomically (re)write the lease file with a fresh heartbeat.

        The payload is the v2 lease: ``lease_id`` (ownership token),
        ``pid``, ``started_at`` (first claim), ``heartbeat_at`` (refreshed
        by the heartbeat loop) and ``ttl_seconds``. Note the read-compare-
        write of the heartbeat is not an atomic CAS; a takeover landing in
        that window is momentarily overwritten but reasserted by the new
        owner's next heartbeat, and every dispatch point re-reads the file,
        so a stale owner cannot dispatch (decision D3).
        """
        payload = json.dumps(
            {
                "lease_id": self._lease_id,
                "pid": os.getpid(),
                "role": self._lease_role,
                "started_at": self._lease_started_at or utc_now(),
                "heartbeat_at": utc_now(),
                "ttl_seconds": self._lease_ttl_seconds,
            }
        )
        tmp = self.lease_path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as handle:
                handle.write(payload)
            os.replace(tmp, self.lease_path)
        except OSError:
            logger.warning("could not write bridge lease %s", self.lease_path)

    def _release_lease(self) -> None:
        """Remove the lease file only while this process still owns it.

        A stale owner (taken over by a live peer) must not delete the new
        owner's lease. Legacy payloads without a ``lease_id`` fall back to
        the pid check.
        """
        lease = self._read_lease()
        if lease is None:
            return
        file_id = lease.get("lease_id")
        if isinstance(file_id, str) and file_id:
            owned = file_id == self._lease_id
        else:
            owned = lease.get("pid") == os.getpid()
        if owned:
            try:
                os.remove(self.lease_path)
            except OSError:
                pass

    def _lease_is_stale(self, lease: dict[str, Any]) -> bool:
        """True when a lease's heartbeat is older than the TTL.

        Legacy payloads without ``heartbeat_at`` are never stale on their
        own — they are only taken over when their pid is dead (checked by
        the caller), which preserves the old conservative behaviour.
        """
        heartbeat = lease.get("heartbeat_at")
        if not isinstance(heartbeat, str):
            return False
        try:
            stamp = datetime.fromisoformat(heartbeat)
        except ValueError:
            return True  # Unparseable heartbeat: the owner is not updating.
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - stamp).total_seconds()
        return age > self._lease_ttl_seconds

    def _claim_lease(self) -> Optional[str]:
        """Claim (or take over) startup-recovery ownership.

        Returns ``None`` when this process is the owner and should run
        recovery and dispatch, or a skip-reason string when a *live* runtime
        process owns the lease with a fresh heartbeat and this process must
        serve read-only. Ownership rules (decision D3):

        * no lease file, or the owner pid is dead -> claim/take over;
        * owner pid alive with a fresh heartbeat -> read-only (legacy
          payloads without ``heartbeat_at`` count as fresh);
        * owner pid alive but heartbeat older than the TTL -> take over;
          the previous owner's next ownership check fences it;
        * owner pid == own pid -> same-process services share one
          ``lease_id`` instead of fencing each other — except that a
          ``daemon``-role service never shares: any live, non-stale lease
          is a startup conflict (Phase 4C exclusivity), and a same-process
          ``daemon`` lease makes an in-process bridge read-only.

        Phase 4C addition: when the live foreign owner records the ``daemon``
        lease role, this in-process service also sets ``daemon_owned`` — its
        dispatching operations are refused outright so a legacy MCP runtime
        can never compete with the persistent daemon (§5 ownership
        protections). The claim decision runs under a cross-process ``flock``
        so two runtimes starting simultaneously cannot both claim.
        """
        with self._lease_claim_lock():
            return self._claim_lease_unlocked()

    def _claim_lease_unlocked(self) -> Optional[str]:
        lease = self._read_lease()
        if lease is not None:
            owner = lease.get("pid")
            owner_alive = isinstance(owner, int) and self._pid_alive(owner)
            lease_is_daemon = lease.get("role") == LEASE_ROLE_DAEMON
            if (
                self._lease_role == LEASE_ROLE_DAEMON
                and owner_alive
                and not self._lease_is_stale(lease)
            ):
                # Phase 4C: the persistent daemon demands exclusive runtime
                # ownership. Any live, non-stale lease — any role, any pid,
                # even one written by this same process — is a startup
                # conflict; a daemon never shares the runtime.
                logger.error(
                    "runtime ownership conflict: live runtime peer (pid %s) "
                    "owns %s",
                    owner,
                    self._db_path,
                )
                return f"live runtime peer pid {owner}"
            live_foreign = owner_alive and (
                owner != os.getpid() or lease_is_daemon
            )
            if live_foreign and not self._lease_is_stale(lease):
                self._read_only_peer = True
                if lease_is_daemon:
                    self._daemon_owned = True
                    self._daemon_owner_pid = owner
                    logger.warning(
                        "bridge startup: live persistent daemon (pid %s) owns "
                        "the runtime for %s; this in-process service will "
                        "serve reads only and refuse dispatch",
                        owner,
                        self._db_path,
                    )
                    return f"live daemon pid {owner}"
                logger.info(
                    "bridge startup: live bridge (pid %s) owns recovery for %s; "
                    "skipping reconcile/recover/dispatch",
                    owner,
                    self._db_path,
                )
                return f"live bridge pid {owner}"
            existing_id = lease.get("lease_id")
            if (
                isinstance(owner, int)
                and owner == os.getpid()
                and isinstance(existing_id, str)
                and existing_id
            ):
                # Another service in this process already owns the lease.
                self._lease_id = existing_id
                started = lease.get("started_at")
                self._lease_started_at = (
                    started if isinstance(started, str) and started else utc_now()
                )
            else:
                self._lease_id = uuid.uuid4().hex
                self._lease_started_at = utc_now()
        else:
            self._lease_id = uuid.uuid4().hex
            self._lease_started_at = utc_now()
        self._ownership_lost = False
        self._write_lease()
        return None

    @property
    def _is_owner(self) -> bool:
        return self._lease_id is not None

    def _mark_ownership_lost(self, new_owner: Any) -> None:
        if not self._ownership_lost:
            logger.error(
                "bridge ownership lost (lease now held by %s); this process "
                "will not dispatch new work",
                new_owner,
            )
            if self._on_ownership_lost is not None:
                try:
                    self._on_ownership_lost()
                except Exception:
                    logger.exception("ownership-lost callback failed")
        self._ownership_lost = True

    def _check_ownership(self) -> bool:
        """True when this process may dispatch; fences a stale owner (D3).

        The lease file is re-read on every check, so a takeover by another
        bridge — even between heartbeats — stops dispatch immediately. A
        missing file is re-claimed with the same ``lease_id`` unless
        somebody else wrote their own in the meantime.
        """
        if not self._is_owner:
            return True  # Read-only service: no recovery ownership to lose.
        if self._ownership_lost:
            return False
        lease = self._read_lease()
        if lease is None:
            self._write_lease()
            lease = self._read_lease()
            if lease is None or lease.get("lease_id") != self._lease_id:
                self._mark_ownership_lost(None)
                return False
            return True
        if lease.get("lease_id") != self._lease_id:
            self._mark_ownership_lost(lease.get("lease_id"))
            return False
        return True

    async def _heartbeat_loop(self) -> None:
        """Refresh ``heartbeat_at`` until this process loses ownership."""
        while True:
            await asyncio.sleep(self._lease_heartbeat_seconds)
            lease = self._read_lease()
            if lease is None:
                # File removed (e.g. clean shutdown of a co-owning service
                # in this process): re-claim with the same lease id.
                self._write_lease()
                continue
            if lease.get("lease_id") != self._lease_id:
                self._mark_ownership_lost(lease.get("lease_id"))
                return
            self._write_lease()

    # ------------------------------------------------------------- lifecycle

    def claim_ownership(self) -> Optional[str]:
        """Acquire exclusive runtime ownership (Phase 4C startup step 3).

        Returns ``None`` when this service owns the lease (and the heartbeat
        loop is now running) or a skip-reason string when a live runtime peer
        owns the database. Ownership must be claimed *before* any scheduler
        or recovery activity; the persistent daemon treats any skip reason as
        a fatal startup conflict, and the in-process service serves read-only.

        Requires a running event loop (it starts the heartbeat task).
        """
        skip_reason = self._claim_lease()
        if skip_reason is None:
            self._lease_task = asyncio.create_task(self._heartbeat_loop())
        return skip_reason

    async def run_startup_recovery(self) -> dict[str, Any]:
        """Run the recovery and dispatch phases (Phase 4C startup steps 5-7).

        The caller must already own the lease (``claim_ownership()`` returned
        ``None``); the phases re-check ownership between every step, so a
        mid-recovery takeover fences this process and the result carries a
        ``skipped`` reason.
        """
        if not self._is_owner:
            raise RuntimeError(
                "run_startup_recovery() requires runtime ownership; call "
                "claim_ownership() first"
            )
        return await self._run_recovery_phases()

    async def startup(self) -> dict[str, Any]:
        """Recover interrupted jobs, repair the task layer, dispatch QUEUED.

        Phase 4B replaces the destructive reconcile-and-fail recovery with
        evidence-based reconciliation:

        1. **Adapter recovery** (collect-or-reattach): each adapter classifies
           the non-terminal jobs it owns — collecting results from sessions
           that settled while the bridge was down, reattaching watchers to
           sessions still running, honoring surviving cancel requests, and
           marking unlocatable sessions *pending* for bounded retries.
           Recoverable work is never aborted merely because the bridge
           restarted.
        2. **Legacy recovery** for jobs whose adapter could not classify them
           (stateless adapters such as the mock): RUNNING -> FAILED
           (infrastructure-classified), ASSIGNED -> QUEUED.
        3. **Task-layer repair**: claims whose job never materialized are
           released; tasks whose job finished without the task transitioning
           are re-applied.
        4. **Dispatch** queued jobs.

        Recovery ownership is claimed through a lease file next to the
        database (``<db>.lease``); a live peer's fresh lease makes this
        process serve read-only (decision D3). Ownership is re-checked
        before every recovery phase and dispatch sweep.

        Phase 4C splits the same sequence into :meth:`claim_ownership`
        (step 3) and :meth:`run_startup_recovery` (steps 5-7) so the
        persistent daemon can publish its HTTP health endpoint between the
        two; ``startup()`` preserves the original combined behavior exactly.
        """
        skip_reason = self.claim_ownership()
        if skip_reason is not None:
            return self._startup_result(0, skipped=skip_reason)
        return await self._run_recovery_phases()

    async def _run_recovery_phases(self) -> dict[str, Any]:
        stale_jobs = [
            job
            for job in self._manager.list_jobs()
            if job.state
            in (JobState.RUNNING, JobState.ASSIGNED, JobState.CANCEL_REQUESTED)
        ]
        recoverable_jobs = []
        suspended_jobs = []
        for job in stale_jobs:
            task = self._task_store.get_task(job.task_id) if job.task_id else None
            project = self._task_store.get_project(task.project_id) if task and task.project_id else None
            if project is not None and (project.metadata or {}).get("execution_suspended"):
                suspended_jobs.append(job)
            else:
                recoverable_jobs.append(job)
        for job in suspended_jobs:
            if job.task_id:
                try:
                    await self.cancel_task(job.task_id, reason="project execution was suspended during restart recovery")
                except Exception:
                    logger.exception("could not cancel suspended recovery job %s", job.job_id)
        stale_jobs = recoverable_jobs
        unresolved = {job.job_id for job in stale_jobs}
        reconciled = 0
        collected = 0
        reattached = 0
        pending = 0
        for worker_id, adapter in self._scheduler.adapters.items():
            if not self._check_ownership():
                return self._startup_result(
                    reconciled, skipped=LOST_DURING_STARTUP
                )
            jobs = [j for j in stale_jobs if j.worker_id == worker_id]
            if not jobs:
                continue
            try:
                report = await adapter.recover_jobs(jobs)
            except Exception:
                logger.exception(
                    "job recovery failed for worker %s; legacy recovery applies",
                    worker_id,
                )
                continue
            unresolved -= report.resolved
            reconciled += len(report.cancelled)
            collected += len(report.collected)
            reattached += len(report.reattached)
            pending += len(report.pending)
            self._apply_recovery_report(worker_id, report)

        if not self._check_ownership():
            return self._startup_result(reconciled, skipped=LOST_DURING_STARTUP)
        recovered = self._manager.recover_interrupted(job_ids=unresolved)
        if not self._check_ownership():
            return self._startup_result(
                reconciled, recovered, skipped=LOST_DURING_STARTUP
            )
        repaired = self._tasks.reconcile_tasks()
        if self._pending_recovery:
            self._recovery_task = asyncio.create_task(self._recovery_loop())
        dispatched = await self._scheduler.dispatch_queued()
        return self._startup_result(
            reconciled,
            recovered,
            dispatched,
            reattached=reattached,
            collected=collected,
            pending=pending,
            tasks_repaired=repaired["released"] + repaired["replayed"],
        )

    def _apply_recovery_report(
        self, worker_id: str, report: RecoveryReport
    ) -> None:
        """Persist recovery events, pending bookkeeping, and cancel
        confirmations from one adapter recovery report."""
        for job_id in report.reattached:
            self._store.append_event(
                kind="job.reattached",
                entity_type="job",
                entity_id=job_id,
                payload={"worker_id": worker_id},
            )
            self._manager.append_log(
                job_id, "INFO", "recovery: watcher reattached to live session"
            )
        for job_id in report.collected:
            self._store.append_event(
                kind="job.recovered_from_restart",
                entity_type="job",
                entity_id=job_id,
                payload={"action": "collected", "worker_id": worker_id},
            )
        for job_id in report.cancelled:
            reason = report.reasons.get(job_id, "cancel request honored")
            try:
                job = self._manager.get_job(job_id)
                if job.state is JobState.CANCEL_REQUESTED:
                    self._manager.confirm_cancel(job_id)
            except Exception:
                logger.exception(
                    "could not confirm cancel for recovered job %s", job_id
                )
            self._store.append_event(
                kind="job.recovered_from_restart",
                entity_type="job",
                entity_id=job_id,
                payload={"action": "cancel_honored", "worker_id": worker_id},
            )
            self._manager.append_log(job_id, "INFO", f"recovery: {reason}")
        for job_id in report.pending:
            reason = report.reasons.get(job_id, "session not located")
            self._mark_recovery_pending(job_id, reason, attempts=1)
            self._store.append_event(
                kind="job.recovered_from_restart",
                entity_type="job",
                entity_id=job_id,
                payload={
                    "action": "pending",
                    "worker_id": worker_id,
                    "reason": reason,
                },
            )
            self._manager.append_log(
                job_id, "WARN", f"recovery pending: {reason}"
            )

    def _mark_recovery_pending(
        self, job_id: str, reason: str, attempts: int
    ) -> None:
        """Record bounded-reconciliation bookkeeping in job metadata (which
        survives restarts, so a second restart resumes the same budget)."""
        try:
            job = self._manager.get_job(job_id)
        except Exception:
            return
        metadata = dict(job.metadata)
        now = utc_now()
        previous = metadata.get("recovery") or {}
        metadata["recovery"] = {
            "pending": True,
            "attempts": attempts,
            "first_at": previous.get("first_at") or now,
            "last_at": now,
            "reason": reason,
        }
        try:
            self._store.set_metadata(job_id, metadata)
            self._pending_recovery[job_id] = metadata["recovery"]
        except Exception:
            logger.exception("could not persist recovery bookkeeping for %s", job_id)

    async def _recovery_loop(self) -> None:
        """Bounded retry loop for jobs whose worker session could not be
        located. Each tick re-runs adapter classification; a job that stays
        unlocatable for ``recovery_max_attempts`` attempts is failed with an
        explicit infrastructure-classified error — never silently, never
        with a fabricated success."""
        while True:
            await asyncio.sleep(self._recovery_retry_interval)
            if not self._pending_recovery:
                return
            await self._retry_pending_recovery()

    async def _retry_pending_recovery(self) -> None:
        for job_id in list(self._pending_recovery):
            if not self._check_ownership():
                logger.warning(
                    "ownership lost; stopping recovery retries for %s", job_id
                )
                return
            try:
                job = self._manager.get_job(job_id)
            except Exception:
                self._pending_recovery.pop(job_id, None)
                continue
            if job.state in TERMINAL_STATES:
                self._pending_recovery.pop(job_id, None)
                continue
            adapter = self._scheduler.adapters.get(job.worker_id or "")
            if adapter is None or not getattr(
                adapter, "supports_recovery", False
            ):
                self._exhaust_recovery(
                    job,
                    "no recovery-capable adapter owns this job",
                    attempts=(
                        self._pending_recovery.get(job_id) or {}
                    ).get("attempts"),
                )
                continue
            try:
                report = await adapter.recover_jobs([job])
            except Exception:
                logger.exception("recovery retry failed for %s", job_id)
                report = RecoveryReport()
            if job_id in report.collected:
                self._pending_recovery.pop(job_id, None)
                self._store.append_event(
                    kind="job.recovered_from_restart",
                    entity_type="job",
                    entity_id=job_id,
                    payload={"action": "collected", "retry": True},
                )
                continue
            if job_id in report.reattached:
                self._pending_recovery.pop(job_id, None)
                self._store.append_event(
                    kind="job.reattached",
                    entity_type="job",
                    entity_id=job_id,
                    payload={"retry": True},
                )
                continue
            if job_id in report.cancelled:
                self._pending_recovery.pop(job_id, None)
                try:
                    if job.state is JobState.CANCEL_REQUESTED:
                        self._manager.confirm_cancel(job_id)
                except Exception:
                    logger.exception(
                        "could not confirm cancel for %s", job_id
                    )
                continue
            # Still unlocatable: consume a retry; exhaust the budget.
            info = self._pending_recovery.get(job_id) or {"attempts": 0}
            info["attempts"] = int(info.get("attempts", 0)) + 1
            info["last_at"] = utc_now()
            self._mark_recovery_pending(
                job_id, info.get("reason", ""), attempts=info["attempts"]
            )
            if info["attempts"] >= self._recovery_max_attempts:
                self._exhaust_recovery(
                    job, info.get("reason", ""), attempts=info["attempts"]
                )

    def _exhaust_recovery(
        self, job, reason: str, attempts: Optional[int] = None
    ) -> None:
        """Fail a job whose worker session stayed unlocatable within the
        bounded reconciliation window (explicit, classified, logged)."""
        self._pending_recovery.pop(job.job_id, None)
        if attempts is None:
            attempts = (job.metadata.get("recovery") or {}).get("attempts", 0)
        error = (
            "interrupted by server restart; worker session could not be "
            f"located after {attempts or self._recovery_max_attempts} "
            f"reconciliation attempts; re-submit the task"
        )
        try:
            self._manager.fail_job(
                job.job_id, error,
                error_class=ERROR_CLASS_INFRASTRUCTURE,
            )
        except InvalidTransitionError:
            logger.info(
                "recovery exhaustion: job %s already terminal", job.job_id
            )
        except Exception:
            logger.exception("recovery exhaustion failed for %s", job.job_id)
            return
        self._manager.append_log(
            job.job_id, "ERROR", f"recovery exhausted: {reason or 'session not located'}"
        )
        self._store.append_event(
            kind="job.recovered_from_restart",
            entity_type="job",
            entity_id=job.job_id,
            payload={"action": "exhausted", "reason": reason},
            severity="warning",
        )

    def _startup_result(
        self,
        reconciled: int,
        recovered: Optional[dict[str, int]] = None,
        dispatched: int = 0,
        skipped: Optional[str] = None,
        reattached: int = 0,
        collected: int = 0,
        pending: int = 0,
        tasks_repaired: int = 0,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "reconciled": reconciled,
            "recovered": (recovered["requeued"] + recovered["failed"])
            if recovered
            else 0,
            "dispatched": dispatched,
            # Phase 4B recovery outcomes (additive keys).
            "reattached": reattached,
            "collected": collected,
            "pending": pending,
            "tasks_repaired": tasks_repaired,
        }
        if skipped is not None:
            result["skipped"] = skipped
        return result

    async def shutdown(self) -> None:
        for task in list(self._sweep_tasks):
            task.cancel()
        if self._recovery_task is not None:
            self._recovery_task.cancel()
            try:
                await self._recovery_task
            except asyncio.CancelledError:
                pass
            self._recovery_task = None
        if self._lease_task is not None:
            self._lease_task.cancel()
            try:
                await self._lease_task
            except asyncio.CancelledError:
                pass
            self._lease_task = None
        self._release_lease()
        await self._live.shutdown()
        await self._handoffs.shutdown()
        await self._scheduler.shutdown()
        self._store.close()

    # ------------------------------------------------------------- operations

    def list_workers(self) -> WorkerListResponse:
        statuses = self._scheduler.list_workers()
        return WorkerListResponse(workers=statuses, count=len(statuses))

    async def start_job(
        self,
        task: str,
        repo_path: str,
        worker_id: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> JobStartedResponse:
        """Create a job, validate the target worker, and dispatch it."""
        if not isinstance(task, str) or not task.strip():
            raise ValueError("task must be a non-empty string")
        if not isinstance(repo_path, str) or not repo_path.strip():
            raise ValueError("repo_path must be a non-empty string")
        if worker_id is not None and worker_id not in self._scheduler.adapters:
            known = ", ".join(sorted(self._scheduler.adapters)) or "(none)"
            raise ValueError(
                f"unknown worker_id {worker_id!r}; known workers: {known}"
            )
        if self._daemon_owned:
            # Phase 4C: a live persistent daemon owns this database; this
            # in-process service must never compete for dispatch.
            raise OwnershipLostError(
                "orchestration runtime is owned by the persistent daemon"
                + (
                    f" (pid {self._daemon_owner_pid})"
                    if self._daemon_owner_pid is not None
                    else ""
                )
                + "; in-process dispatch is disabled while the daemon is "
                "live — run in daemon-backed mode "
                "(AGENT_BRIDGE_RUNTIME_MODE=daemon)"
            )
        if self._is_owner and not self._check_ownership():
            # Decision D3: a stale owner must not dispatch after takeover.
            raise OwnershipLostError(
                "bridge ownership lost: another bridge instance holds the "
                "lease for this database; retry against the active bridge"
            )

        job = self._manager.create_job(
            task=task,
            repo_path=repo_path,
            worker_id=worker_id,
            metadata=metadata,
        )
        dispatched = await self._scheduler.dispatch_job(job)
        return JobStartedResponse(
            job_id=dispatched.job_id,
            state=dispatched.state,
            worker_id=dispatched.worker_id,
            status_message=dispatched.status_message or "",
            created_at=dispatched.created_at,
        )

    async def job_status(self, job_id: str) -> JobStatusResponse:
        job = self._manager.get_job(job_id)
        return self._status_response(job)

    async def list_jobs(
        self, *, offset: int = 0, limit: int = 100,
        project_id: Optional[str] = None, worker_id: Optional[str] = None,
        state: Optional[str] = None, task_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Return compact, bounded records from the authoritative job store."""
        if limit < 1 or limit > 500 or offset < 0:
            raise ValueError("limit must be 1..500 and offset must be non-negative")
        requested_state = JobState(state) if state else None
        task_ids = None
        if project_id:
            task_ids = {task.task_id for task in self._task_store.list_tasks(project_id=project_id)}
        if task_id:
            task_ids = {task_id}
        jobs = self._store.list_jobs(
            offset=offset, limit=limit + 1, worker_id=worker_id, state=requested_state,
            task_ids=task_ids,
        )
        has_more = len(jobs) > limit
        jobs = jobs[:limit]
        records = []
        for job in jobs:
            logs = self._manager.get_logs(job.job_id, limit=1)
            result = job.result or {}
            worktree = self._store.get_worktree(job.job_id)
            progress = (collect_worktree(worktree.path, base=worktree.base)
                        if worktree and job.state not in TERMINAL_STATES
                        else {"status": "not_collected", "reason": "terminal job or no registered worktree"})
            telemetry_event = self._store.latest_event(entity_type="job", entity_id=job.job_id, kind="telemetry.activity")
            telemetry = telemetry_event.payload if telemetry_event else {}
            records.append({
                "job_id": job.job_id, "task_id": job.task_id, "worker_id": job.worker_id,
                "description": job.task, "state": job.state.value,
                "created_at": job.created_at, "started_at": job.started_at,
                "completed_at": job.completed_at, "status_message": job.status_message,
                "failure_reason": job.error,
                "result_status": "failed" if job.error else ("completed" if job.result else None),
                "last_activity": logs[-1].ts if logs else job.started_at or job.created_at,
                "worktree": worktree, "progress": progress,
                "model": result.get("model_used"),
                "session_id": job.metadata.get("session_id") or telemetry.get("session_id"),
                "inference": telemetry.get("inference"),
                "verification_status": job.metadata.get("verification_status"),
                "integration_status": job.metadata.get("integration_status"),
                "error_class": job.error_class,
            })
        return {"jobs": records, "cursor": offset + len(jobs), "has_more": has_more, "count": len(records)}

    def _status_response(self, job) -> JobStatusResponse:
        return JobStatusResponse(
            job_id=job.job_id,
            state=job.state,
            worker_id=job.worker_id,
            task=job.task,
            repo_path=job.repo_path,
            created_at=job.created_at,
            started_at=job.started_at,
            completed_at=job.completed_at,
            error=job.error,
            status_message=job.status_message,
            is_terminal=job.state in TERMINAL_STATES,
            worktree=self._store.get_worktree(job.job_id),
            error_class=job.error_class,
            task_id=job.task_id,
        )

    async def job_result(self, job_id: str) -> JobResultResponse:
        job = self._manager.get_job(job_id)
        result = JobResult.model_validate(job.result) if job.result else None
        return JobResultResponse(
            job_id=job.job_id,
            state=job.state,
            result=result,
            error=job.error,
            status_message=job.status_message,
            worktree=self._store.get_worktree(job_id),
        )

    async def cancel_job(self, job_id: str) -> CancelResponse:
        accepted, job, message = await self._scheduler.cancel(job_id)
        return CancelResponse(
            job_id=job_id,
            accepted=accepted,
            state=job.state,
            message=message,
        )

    async def get_job_logs(self, job_id: str, limit: int = 200) -> list[JobLogRecord]:
        """Detailed log records for a job; kept out of status responses."""
        return self._manager.get_logs(job_id, limit=limit)

    # ------------------------------------------------- Phase 4B: batch + events

    async def job_status_many(
        self, job_ids: list[str]
    ) -> JobStatusManyResponse:
        """Batched status: one round-trip for many jobs (direct-mode cost
        cut). Unknown ids are reported in ``missing``, never raised."""
        seen: set[str] = set()
        statuses: list[JobStatusResponse] = []
        missing: list[str] = []
        for job_id in job_ids:
            if job_id in seen:
                continue
            seen.add(job_id)
            job = self._store.get_job(job_id)
            if job is None:
                missing.append(job_id)
                continue
            statuses.append(self._status_response(job))
        return JobStatusManyResponse(statuses=statuses, missing=missing)

    async def job_await(
        self, job_id: str, timeout_seconds: float = 20.0
    ) -> JobAwaitResponse:
        """Bounded wait for a terminal state.

        The MCP client registers this bridge with a 30 s tool timeout, so
        the wait is capped at 25 s: a timed-out wait returns the current
        status with ``pending=True`` rather than dropping the connection.
        """
        job = self._manager.get_job(job_id)  # raises for unknown ids
        if job.state in TERMINAL_STATES:
            return JobAwaitResponse(status=self._status_response(job), pending=False)
        timeout_seconds = max(0.0, min(float(timeout_seconds), _AWAIT_MAX_SECONDS))
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            await asyncio.sleep(_AWAIT_POLL_SECONDS)
            job = self._store.get_job(job_id)
            if job is None or job.state in TERMINAL_STATES:
                break
        if job is None:
            raise ValueError(f"unknown job_id: {job_id}")
        return JobAwaitResponse(
            status=self._status_response(job),
            pending=job.state not in TERMINAL_STATES,
        )

    async def worker_events(
        self,
        since_cursor: int = 0,
        kinds: Optional[list[str]] = None,
        limit: int = 100,
    ) -> EventBatchResponse:
        """Compact append-only event deltas for manager-style consumers."""
        events = self._store.list_events(
            since_cursor=since_cursor, kinds=kinds, limit=limit
        )
        has_more = self._store.has_more_events(
            since_cursor=since_cursor, kinds=kinds, limit=limit
        )
        cursor = events[-1].id if events else max(int(since_cursor), 0)
        return EventBatchResponse(events=events, cursor=cursor, has_more=has_more)

    # ------------------------------------------------------ Phase 4B: tasks

    def create_project(self, name: str, repo_path: str) -> Project:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("name must be a non-empty string")
        if not isinstance(repo_path, str) or not repo_path.strip():
            raise ValueError("repo_path must be a non-empty string")
        name = name.strip()
        repo_path = repo_path.strip()
        for existing in self._task_store.list_projects():
            if existing.name == name:
                raise ValueError(f"project name is already registered: {name}")
        project = Project(
            project_id=f"proj-{uuid.uuid4().hex[:12]}",
            name=name,
            repo_path=repo_path,
        )
        self._task_store.insert_project(project)
        return project

    def _restore_project_grants(self) -> None:
        """Restore server-recorded role grants before any V2 auth checks."""
        for project in self._task_store.list_projects():
            bindings = (project.metadata or {}).get("engineering_bindings", {})
            if not isinstance(bindings, dict):
                continue
            for principal_id in bindings.values():
                principal = self.organization._principals.get(principal_id)
                if principal is not None:
                    principal.grant_project(project.project_id)
            owner_id = (project.metadata or {}).get("registration_owner")
            owner = self.organization._principals.get(owner_id) if owner_id else None
            if owner is not None:
                owner.grant_project(project.project_id)

    def provision_project(
        self,
        project_id: str,
        *,
        delivery_branch: str,
        verification_command: str = "",
    ) -> Project:
        """Provision the configured local organization for one project.

        This is a trusted runtime operation. It selects only principals and
        routes already loaded from the operator-owned runtime configuration;
        request data cannot name credentials, endpoints, or models.
        """
        if not isinstance(delivery_branch, str) or not re.fullmatch(
            r"refs/heads/[A-Za-z0-9][A-Za-z0-9._/-]{0,127}", delivery_branch
        ):
            raise ValueError("delivery_branch must be a valid refs/heads branch")
        if not isinstance(verification_command, str) or len(verification_command) > 1000:
            raise ValueError("verification_command must be bounded text")
        project = self._task_store.get_project(project_id)
        if project is None:
            raise ValueError(f"unknown project: {project_id}")
        existing = (project.metadata or {}).get("engineering_bindings")
        if existing:
            if project.metadata.get("integration_target_branch") != delivery_branch:
                raise ValueError("project already has a different delivery branch")
            return project

        principals = self.organization._principals
        bindings = self._project_engineering_bindings()
        metadata = {
            "engineering_bindings": bindings,
            "integration_target_branch": delivery_branch,
            "verification_command": verification_command.strip(),
            "autonomous_integration": False,
            "execution_isolation": "runtime-configured",
        }
        updated = self._task_store.update_project_metadata(project_id, metadata)
        if updated is None:
            raise ValueError(f"unknown project: {project_id}")
        for principal_id in set(bindings.values()):
            principals[principal_id].grant_project(project_id)
        self._store.append_event(
            kind="project.provisioned", entity_type="project", entity_id=project_id,
            project_id=project_id, payload={"roles": bindings, "delivery_branch": delivery_branch},
        )
        return updated

    def _project_engineering_bindings(self):
        principals = self.organization._principals
        candidates = {role: sorted(p.principal_id for p in principals.values() if p.role == role)
                      for role in ("chief_engineer", "engineering_manager", "worker")}
        secure = self.secure_execution
        bindings: dict[str, str] = {}
        if secure is not None:
            roles = secure.roles
            bindings["chief_engineer"] = next(
                (pid for pid in roles if principals.get(pid) and principals[pid].role == "chief_engineer"), ""
            )
            bindings["engineering_manager"] = next(
                (pid for pid in roles if principals.get(pid) and principals[pid].role == "engineering_manager"), ""
            )
            for slot in ("a", "b"):
                bindings[f"worker_{slot}"] = next(
                    (pid for pid, role in roles.items()
                     if role.worker_slot == slot and principals.get(pid) and principals[pid].role == "worker"), ""
                )
        else:
            bindings = {
                "chief_engineer": candidates["chief_engineer"][0] if candidates["chief_engineer"] else "",
                "engineering_manager": candidates["engineering_manager"][0] if candidates["engineering_manager"] else "",
                "worker_a": candidates["worker"][0] if candidates["worker"] else "",
                "worker_b": candidates["worker"][1] if len(candidates["worker"]) > 1 else "",
            }
        if any(not value for value in bindings.values()) or len(set(bindings.values())) != len(bindings):
            raise ValueError("runtime lacks distinct Chief, Manager, Worker A and Worker B bindings")
        return bindings

    def register_project(
        self,
        *,
        name: str,
        repo_path: str,
        mode: str,
        delivery_branch: str,
        verification_command: str,
        owner_principal_id: str,
        registration_mode: str = "existing",
        managed_repository: bool = False,
        managed_repository_root: str = "",
    ) -> Project:
        """Create and provision a project for an authenticated product owner."""
        owner = self.organization._principals.get(owner_principal_id)
        if owner is None or owner.role != "product_owner":
            raise PermissionError("project registration requires a product owner")
        if registration_mode not in {"new", "existing"} or mode not in {"direct", "hierarchical", "graph-autonomous"}:
            raise ValueError("Invalid registration or orchestration mode")
        if not re.fullmatch(r"refs/heads/[A-Za-z0-9][A-Za-z0-9._/-]{0,127}", delivery_branch) or len(verification_command) > 1000:
            raise ValueError("Invalid delivery branch or verification command")
        from .repository_readiness import create_managed_repository, repository_readiness

        isolated = self.secure_execution is not None
        existing = next((item for item in self._task_store.list_projects() if item.name == name), None)
        if existing and (not existing.metadata.get("unregistered") or existing.metadata.get("registration_owner") != owner_principal_id):
            raise ValueError("project name is already registered")
        self._project_engineering_bindings()
        if existing and registration_mode == "new" and not repo_path and existing.metadata.get("managed_repository"):
            repo_path = existing.repo_path
            managed_repository_root = existing.metadata["managed_repository_root"]
        elif registration_mode == "new":
            if repo_path or managed_repository_root or not managed_repository:
                raise ValueError("New managed repositories must be created by the runtime in its configured storage")
            path, root, readiness = create_managed_repository(name, delivery_branch, isolated=isolated)
            repo_path, managed_repository_root = str(path), str(root)
        else:
            if managed_repository or managed_repository_root:
                raise ValueError("An existing external repository cannot be registered as managed")
        if not (registration_mode == "new" and not existing):
            git, readiness = repository_readiness(repo_path, delivery_branch, isolated=isolated)
            repo_path = str(git.path)
        if existing and (existing.repo_path != repo_path or existing.metadata.get("integration_target_branch") != delivery_branch
                         or existing.metadata.get("registration_mode") != registration_mode):
            raise ValueError("Re-registration must preserve the repository, delivery branch, and registration mode")
        if any(item.repo_path == repo_path and item != existing for item in self._task_store.list_projects()):
            raise ValueError("Repository is already registered")
        if existing is not None:
            if not (existing.metadata or {}).get("unregistered"):
                raise ValueError("project is already registered")
            project = self._task_store.update_project_metadata(existing.project_id, {
                "unregistered": False,
                "execution_suspended": False,
                "execution_suspension_reason": "",
            })
            if project is None:
                raise ValueError(f"unknown project: {existing.project_id}")
            project = self.set_project_mode(project.project_id, mode)
        else:
            project = self.create_project(name=name, repo_path=repo_path)
            project = self.set_project_mode(project.project_id, mode)
        project = self.provision_project(
            project.project_id,
            delivery_branch=delivery_branch,
            verification_command=verification_command,
        )
        for principal_id in (project.metadata or {}).get("engineering_bindings", {}).values():
            principal = self.organization._principals.get(principal_id)
            if principal is not None:
                principal.grant_project(project.project_id)
        owner.grant_project(project.project_id)
        project = self._task_store.update_project_metadata(
            project.project_id, {"registration_owner": owner_principal_id, "registration_mode": registration_mode,
                                 "managed_repository": registration_mode == "new", "managed_repository_root": managed_repository_root,
                                 "repository_readiness": readiness}
        )
        if project is None:
            raise ValueError(f"unknown project: {project.project_id}")
        return project

    def _project_activity(self, project_id: str) -> dict[str, int]:
        conn = self._store.connection
        active_tasks = conn.execute(
            "SELECT count(*) FROM tasks WHERE project_id = ? AND state IN (?, ?, ?, ?, ?)",
            (project_id, "QUEUED", "RUNNING", "AWAITING_REVIEW", "AWAITING_INTEGRATION", "CHANGES_REQUESTED"),
        ).fetchone()[0]
        open_integrations = conn.execute(
            "SELECT count(*) FROM integrations WHERE task_id IN (SELECT task_id FROM tasks WHERE project_id = ?) AND status IN (?, ?, ?)",
            (project_id, "requested", "merging", "verifying"),
        ).fetchone()[0]
        active_activations = 0
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'v2_activations'").fetchone():
            active_activations = conn.execute(
                "SELECT count(*) FROM v2_activations WHERE project_id = ? AND status NOT IN ('completed', 'failed', 'stopped', 'reconciled')",
                (project_id,),
            ).fetchone()[0]
        return {"active_tasks": active_tasks, "open_integrations": open_integrations, "active_activations": active_activations}

    def unregister_project(self, project_id: str, owner_principal_id: str = "") -> Project:
        project = self._task_store.get_project(project_id)
        if project is None:
            raise ValueError(f"unknown project: {project_id}")
        owner = self.organization._principals.get(owner_principal_id)
        if owner is None or owner.role != "product_owner" or not (
            project_id in owner.projects or (project.metadata or {}).get("registration_owner") == owner_principal_id
        ):
            raise PermissionError("project lifecycle requires the registered product owner")
        activity = self._project_activity(project_id)
        if any(activity.values()):
            raise ValueError(f"project has active work: {activity}")
        updated = self._task_store.update_project_metadata(project_id, {
            "unregistered": True,
            "execution_suspended": True,
            "execution_suspension_reason": "project unregistered",
        })
        if updated is None:
            raise ValueError(f"unknown project: {project_id}")
        for principal in self.organization._principals.values():
            if principal.role != "product_owner":
                principal.revoke_project(project_id)
        self._store.append_event(kind="project.unregistered", entity_type="project", entity_id=project_id, project_id=project_id, payload={})
        return updated

    def delete_project(
        self, project_id: str, *, remove_history: bool, remove_artifacts: bool, remove_repository: bool, owner_principal_id: str = ""
    ) -> Project:
        project = self._task_store.get_project(project_id)
        if project is None:
            raise ValueError(f"unknown project: {project_id}")
        if not (project.metadata or {}).get("unregistered"):
            raise ValueError("project must be unregistered before permanent deletion")
        owner = self.organization._principals.get(owner_principal_id)
        if owner is None or owner.role != "product_owner" or not (
            project_id in owner.projects or (project.metadata or {}).get("registration_owner") == owner_principal_id
        ):
            raise PermissionError("project lifecycle requires the registered product owner")
        activity = self._project_activity(project_id)
        if any(activity.values()):
            raise ValueError(f"project has active work: {activity}")
        metadata = project.metadata or {}
        if remove_repository and not (metadata.get("registration_mode") == "new" and metadata.get("managed_repository_root")):
            raise PermissionError("repository deletion is permitted only for system-managed repositories")
        if remove_repository:
            path = os.path.realpath(project.repo_path)
            root = metadata.get("managed_repository_root", "")
            runtime_root = os.getenv("DAB_MANAGED_REPOSITORY_ROOT", "")
            if runtime_root and root and path.startswith(os.path.realpath(root) + os.sep):
                path = os.path.join(os.path.realpath(runtime_root), os.path.relpath(path, os.path.realpath(root)))
            if os.path.isdir(path):
                shutil.rmtree(path)
        if remove_history:
            conn = self._store.connection
            task_ids = [row[0] for row in conn.execute("SELECT task_id FROM tasks WHERE project_id = ?", (project_id,)).fetchall()]
            milestone_ids = [row[0] for row in conn.execute("SELECT milestone_id FROM milestones WHERE project_id = ?", (project_id,)).fetchall()]
            integration_ids = [row[0] for row in conn.execute("SELECT integration_id FROM integrations WHERE task_id IN (SELECT task_id FROM tasks WHERE project_id = ?)", (project_id,)).fetchall()]
            with conn:
                for table, column, values in (("v2_integration_intents", "integration_id", integration_ids), ("integrations", "integration_id", integration_ids), ("reviews", "task_id", task_ids), ("task_attempts", "task_id", task_ids), ("task_deps", "task_id", task_ids), ("task_deps", "depends_on", task_ids), ("tasks", "task_id", task_ids), ("milestone_dependencies", "milestone_id", milestone_ids), ("milestones", "milestone_id", milestone_ids)):
                    if values:
                        marks = ",".join("?" for _ in values)
                        conn.execute(f"DELETE FROM {table} WHERE {column} IN ({marks})", values)
                for table in ("events", "escalations", "principal_packets", "principal_responses", "manager_decisions", "manager_batches", "organization_requests", "engineering_responsibilities", "deliverable_submissions", "deliverable_decisions", "consolidated_packages", "package_review_decisions", "milestone_verification_evidence", "milestone_acceptance_decisions", "communications", "communication_receipts", "v2_activations", "v2_action_receipts", "v2_activation_reconciliations"):
                    columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
                    if "project_id" in columns:
                        conn.execute(f"DELETE FROM {table} WHERE project_id = ?", (project_id,))
                conn.execute("DELETE FROM projects WHERE project_id = ?", (project_id,))
        else:
            self._task_store.update_project_metadata(project_id, {"permanently_deleted": True, "history_retained": True})
        for principal in self.organization._principals.values():
            principal.revoke_project(project_id)
        self._store.append_event(kind="project.deleted", entity_type="project", entity_id=project_id, project_id=project_id, payload={"history_removed": remove_history, "repository_removed": remove_repository})
        return project

    def set_project_mode(self, project_id: str, mode: str) -> Project:
        """Set a project's orchestration mode (Phase 4D). Only projects in
        ``hierarchical`` mode engage the engineering manager; the mode is a
        property of the project row, so direct/hierarchical/graph-autonomous
        projects coexist in one runtime."""
        return self._tasks.set_project_mode(project_id, mode)

    def set_project_execution(self, project_id: str, suspended: bool, reason: str = "") -> Project:
        if not isinstance(suspended, bool):
            raise ValueError("suspended must be a boolean")
        project = self._task_store.update_project_metadata(project_id, {
            "execution_suspended": suspended,
            "execution_suspension_reason": str(reason).strip()[:500],
        })
        if project is None:
            raise ValueError(f"unknown project: {project_id}")
        self._store.append_event(
            kind="project.execution_suspended" if suspended else "project.execution_resumed",
            entity_type="project", entity_id=project_id,
            payload={"reason": str(reason).strip()[:500]},
        )
        return project

    def _project_dispatch_allowed(self, job: Any) -> bool:
        task_id = getattr(job, "task_id", None)
        task = self._task_store.get_task(task_id) if task_id else None
        project = self._task_store.get_project(task.project_id) if task and task.project_id else None
        return not bool((project.metadata if project else {}).get("execution_suspended"))

    def update_project_metadata(
        self, project_id: str, updates: dict[str, Any]
    ) -> Project:
        """Set operator-controlled project metadata keys (Phase 4F.2).

        Closed key set (:data:`PROJECT_METADATA_KEYS`): ``autonomous_integration``
        and ``verification_command``. Unknown keys and wrong-typed values are
        rejected; an empty ``verification_command`` clears verification.
        """
        if not isinstance(updates, dict) or not updates:
            raise ValueError("updates must be a non-empty dict")
        for key, value in updates.items():
            if key not in PROJECT_METADATA_KEYS:
                raise ValueError(
                    f"unsupported project metadata key {key!r}; supported: "
                    f"{', '.join(sorted(PROJECT_METADATA_KEYS))}"
                )
            expected = PROJECT_METADATA_KEYS[key]
            if expected is bool:
                if not isinstance(value, bool):
                    raise ValueError(
                        f"project metadata {key!r} must be a boolean"
                    )
            elif not isinstance(value, str):
                raise ValueError(
                    f"project metadata {key!r} must be a string"
                )
        project = self._task_store.update_project_metadata(project_id, updates)
        if project is None:
            raise ValueError(f"unknown project: {project_id}")
        self._store.append_event(
            kind="project.metadata_updated",
            entity_type="project",
            entity_id=project_id,
            payload={"updates": updates},
        )
        return project

    def list_projects(self) -> dict[str, Any]:
        """All projects with their metadata (operator discovery):
        orchestration mode, autonomous-integration opt-in, verification
        command. Read-only; never blocks dispatch."""
        projects = [p for p in self._task_store.list_projects() if not (p.metadata or {}).get("unregistered")]
        return {
            "projects": [p.model_dump(mode="json") for p in projects],
            "count": len(projects),
        }

    def list_escalations(
        self,
        project_id: Optional[str] = None,
        status: Optional[str] = None,
    ) -> dict[str, Any]:
        """Escalation records, oldest first (operator visibility).
        Read-only; never blocks dispatch."""
        records = self._manager_store.list_escalations(
            project_id=project_id, status=status
        )
        return {
            "escalations": [r.model_dump(mode="json") for r in records],
            "count": len(records),
        }

    def list_integrations(
        self,
        status: Optional[str] = None,
        task_id: Optional[str] = None,
        project_id: Optional[str] = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        """Integration records, newest first (operator visibility): requests,
        outcomes, and the executor's evidence. Read-only; never blocks
        dispatch."""
        records = self._task_store.list_integrations(
            status=status, task_id=task_id, project_id=project_id, limit=limit
        )
        return {
            "integrations": [r.model_dump(mode="json") for r in records],
            "count": len(records),
        }

    async def integrate_task(
        self, task_id: str, decided_by: str = "operator"
    ) -> Integration:
        """Explicitly integrate one task through the safe executor.

        Blocking git work runs off the event loop; the executor serializes
        concurrent calls internally. Raises for gate/identity problems;
        execution failures are recorded on the integration row and the task
        escalates.
        """
        return await asyncio.to_thread(
            self._integration_executor.integrate, task_id, decided_by=decided_by
        )

    def create_task(self, **kwargs: Any) -> Task:
        return self._tasks.create_task(**kwargs)

    def list_tasks(
        self,
        project_id: Optional[str] = None,
        state: Optional[str] = None,
        limit: int = 100,
    ) -> TaskListResponse:
        tasks = self._task_store.list_tasks(
            project_id=project_id,
            state=TaskState(state) if state else None,
        )
        tasks = tasks[: max(1, int(limit))]
        return TaskListResponse(tasks=tasks, count=len(tasks))

    def get_task(self, task_id: str) -> Task:
        task = self._task_store.get_task_or_raise(task_id)
        return task

    def add_task_dependency(self, task_id: str, depends_on: str) -> None:
        self._tasks.add_dependency(task_id, depends_on)

    def bridge_metrics(self) -> dict[str, int]:
        """Return the cost-first telemetry snapshot (Phase 4D): maintained
        counters merged with counts derived from the durable event log and job
        token totals. Read-only; never blocks dispatch."""
        return self._metrics.all()

    # --------------------------------------------- Phase 4E: principal layer

    @staticmethod
    def _principal_packet_summary(record: Any) -> dict[str, Any]:
        """A compact, transport-safe summary of one persisted packet record.
        Never includes rendered markdown or raw context — packets are read
        from their file or re-rendered on demand."""
        return {
            "packet_id": record.packet_id,
            "project_id": record.project_id,
            "kind": record.kind,
            "status": record.status,
            "milestone_id": record.request.milestone_id,
            "escalation_id": record.request.escalation_id,
            "objective": record.request.objective,
            "decision_requested": record.request.decision_requested,
            "fingerprint": record.fingerprint,
            "path": record.path,
            "created_at": record.created_at,
            "answered_at": record.answered_at,
        }

    def principal_pending(self, project_id: Optional[str] = None) -> dict[str, Any]:
        """List principal packets awaiting a response (status ``rendered``),
        oldest first. Read-only; never blocks dispatch."""
        records = self._principal_store.list_packets(
            project_id=project_id, status="rendered"
        )
        return {
            "packets": [self._principal_packet_summary(r) for r in records],
            "count": len(records),
        }

    def principal_export(
        self,
        kind: str,
        project_id: str,
        *,
        milestone_id: Optional[str] = None,
        escalation_id: Optional[str] = None,
        objective: str = "",
        decision_requested: str = "",
        requirements: Optional[list[str]] = None,
        alternatives: Optional[list[str]] = None,
        permitted: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Render, fingerprint, persist, and write out one principal packet.
        Returns the packet summary plus the full markdown (bounded by the
        cost policy's ``max_context_bytes``; truncation is reported via
        ``omitted``, never silent)."""
        result = self._principal_workflow.export_packet(
            kind,
            project_id,
            milestone_id=milestone_id,
            escalation_id=escalation_id,
            objective=objective,
            decision_requested=decision_requested,
            requirements=requirements,
            alternatives=alternatives,
            permitted=permitted,
        )
        return {
            "packet_id": result.packet.packet_id,
            "fingerprint": result.packet.fingerprint,
            "kind": result.packet.kind,
            "project_id": result.packet.project_id,
            "omitted": result.omitted,
            "path": result.path,
            "markdown": result.markdown,
        }

    def principal_submit(self, packet_id: str, response: Any) -> dict[str, Any]:
        """Validate and apply one submitted principal response. Rejections
        are returned as ``accepted=False`` with a reason (never raised); a
        rejected response consumes the packet's response slot, so a corrected
        decision requires re-exporting a fresh packet."""
        result = self._principal_workflow.submit_response(packet_id, response)
        return {
            "packet_id": result.packet_id,
            "response_id": result.response_id,
            "accepted": result.accepted,
            "reason": result.reason,
            "applied": result.applied,
            "failures": result.failures,
        }

    def principal_status(
        self,
        packet_id: Optional[str] = None,
        project_id: Optional[str] = None,
        status: Optional[str] = None,
    ) -> dict[str, Any]:
        """One packet's record plus its response (when ``packet_id`` is
        given), or a filtered packet list. Read-only."""
        if packet_id is not None:
            record = self._principal_store.get_packet(packet_id)
            if record is None:
                raise KeyError(f"unknown principal packet: {packet_id}")
            response = self._principal_store.get_response_by_packet(packet_id)
            return {
                "packet": self._principal_packet_summary(record),
                "response": response,
            }
        records = self._principal_store.list_packets(
            project_id=project_id, status=status
        )
        return {
            "packets": [self._principal_packet_summary(r) for r in records],
            "count": len(records),
        }

    # ------------------------------------------------ Phase 4E: cost controls

    def cost_status(self) -> dict[str, Any]:
        """The effective cost policy, current-period usage (measured /
        estimated / operator-reported / unknown kept distinct), remaining
        budget, and the honesty note. Read-only."""
        return self._budget.status()

    def cost_policy_set(self, key: str, value: Optional[str] = None) -> dict[str, Any]:
        """Set (or, with ``value=None``, clear) one runtime cost-policy
        override and return the merged effective policy.

        The key set is closed (:data:`~agent_bridge.manager.cost.OVERRIDE_KEYS`).
        Validation is all-or-nothing: a malformed or contradictory override
        is removed from the store again and raises, so persisted overrides
        can never diverge from what enforcement actually applies
        (:meth:`~agent_bridge.manager.cost.BudgetTracker.apply_overrides`).
        """
        if key not in OVERRIDE_KEYS:
            raise ValueError(
                f"unknown cost-policy override key {key!r}; allowed keys: "
                + ", ".join(sorted(OVERRIDE_KEYS))
            )
        if value is None:
            self._budget_store.delete_override(key)
        else:
            self._budget_store.set_override(key, str(value))
        try:
            self._budget.apply_overrides()
        except ValueError:
            self._budget_store.delete_override(key)
            raise
        self._store.append_event(
            kind="cost.policy_changed",
            entity_type="cost_policy",
            entity_id=key,
            payload={
                "key": key,
                "value": value,
                "overrides": self._budget_store.get_overrides(),
            },
        )
        return self._budget.effective_policy()

    def build_manager_dispatcher(
        self, adapter: Any, **kwargs: Any
    ) -> Any:
        """Construct a Phase 4D ``ManagerDispatcher`` wired to this service's
        task layer, event log, metrics, and escalation store.

        The dispatcher is event-driven and runs above the runtime; it is NOT
        started automatically here. Callers (the persistent daemon, or a
        simulation/test harness) own its lifecycle via
        ``ManagerDispatcher.run_until_stop`` / ``poll_once``.

        ``submit_task`` defaults to this service's task submission path; pass
        an explicit callable to override (e.g. when the dispatcher runs inside
        the owning daemon rather than a read-only peer).

        The manager store, escalation tracker, and decision applier are the
        service's shared Phase 4E instances, so dispatcher-driven decisions
        enforce the same integration-authorization policy and escalation
        budget accounting as the principal workflow.
        """
        from .manager.dispatcher import ManagerDispatcher

        submit = kwargs.pop("submit_task", None) or self.submit_task
        return ManagerDispatcher(
            job_store=self._store,
            task_store=self._task_store,
            task_manager=self._tasks,
            manager_store=self._manager_store,
            metrics=self._metrics,
            applier=self._applier,
            adapter=adapter,
            submit_task=submit,
            **kwargs,
        )

    async def submit_task(
        self,
        task_id: str,
        worker_id: Optional[str] = None,
        notes: Optional[str] = None,
    ) -> TaskSubmitResponse:
        """Claim a READY task, create its job, and dispatch it. The claim is
        atomic, so concurrent submitters yield exactly one attempt; a
        dispatch that cannot place the job leaves it QUEUED for the sweep."""
        if worker_id is not None and worker_id not in self._scheduler.adapters:
            known = ", ".join(sorted(self._scheduler.adapters)) or "(none)"
            raise ValueError(
                f"unknown worker_id {worker_id!r}; known workers: {known}"
            )
        if self._daemon_owned:
            # Phase 4C: a live persistent daemon owns this database; this
            # in-process service must never compete for dispatch.
            raise OwnershipLostError(
                "orchestration runtime is owned by the persistent daemon"
                + (
                    f" (pid {self._daemon_owner_pid})"
                    if self._daemon_owner_pid is not None
                    else ""
                )
                + "; in-process dispatch is disabled while the daemon is "
                "live — run in daemon-backed mode "
                "(AGENT_BRIDGE_RUNTIME_MODE=daemon)"
            )
        if self._is_owner and not self._check_ownership():
            raise OwnershipLostError(
                "bridge ownership lost: another bridge instance holds the "
                "lease for this database; retry against the active bridge"
            )
        task_record = self._task_store.get_task(task_id)
        if task_record is None:
            raise ValueError(f"unknown task: {task_id}")
        if task_record.project_id:
            project = self._task_store.get_project(task_record.project_id)
            if project and project.metadata.get("execution_suspended"):
                raise ValueError("project execution is suspended; resume it before dispatch")
        try:
            task, attempt, job = self._tasks.submit_attempt(
                task_id, worker_id=worker_id, notes=notes
            )
        except TaskNotFoundError as exc:
            raise ValueError(str(exc)) from exc
        except TaskConflictError as exc:
            raise ValueError(str(exc)) from exc
        try:
            dispatched = await self._scheduler.dispatch_job(job)
        except Exception:
            # The claim stands; the job stays QUEUED and the sweep retries.
            dispatched = job
            logger.exception("dispatch after task claim failed for %s", job.job_id)
        message = ""
        if dispatched.state is JobState.QUEUED:
            message = "task claimed; job queued (no worker capacity yet)"
        elif dispatched.state in (JobState.ASSIGNED, JobState.RUNNING):
            message = f"task claimed; job {dispatched.job_id} dispatched"
        else:
            message = f"task claimed; job {dispatched.job_id} state {dispatched.state.value}"
        return TaskSubmitResponse(
            task=task,
            attempt=attempt,
            job=JobStartedResponse(
                job_id=dispatched.job_id,
                state=dispatched.state,
                worker_id=dispatched.worker_id,
                status_message=dispatched.status_message or "",
                created_at=dispatched.created_at,
            ),
            message=message,
        )

    async def cancel_task(
        self, task_id: str, reason: str = "cancelled by user"
    ) -> Task:
        """Cancel a task and its in-flight job (if any). Cancelling the task
        first means a job that finishes mid-cancel still maps to CANCELLED,
        never to a review state."""
        task = self._tasks.cancel_task(task_id, reason=reason)
        attempt = self._task_store.latest_attempt(task_id)
        if attempt is not None and attempt.job_id:
            job = self._store.get_job(attempt.job_id)
            if job is not None and job.state not in TERMINAL_STATES:
                try:
                    await self._scheduler.cancel(attempt.job_id)
                except Exception:
                    logger.exception(
                        "could not cancel job %s for task %s",
                        attempt.job_id,
                        task_id,
                    )
        return task

    # --------------------------------------------------------------- adapters

    def _build_adapter(self, worker: WorkerConfig) -> WorkerAdapter:
        if worker.adapter == "mock":
            return MockWorker(
                worker.worker_id,
                delay_seconds=self._config.mock_defaults.delay_seconds,
                on_event=self._on_event,
                on_finish=self._on_finish,
            )
        if worker.adapter == "opencode":
            return self._build_opencode_adapter(worker)
        raise ConfigError(
            f"unsupported adapter {worker.adapter!r} for worker {worker.worker_id!r}"
        )

    def _build_opencode_adapter(self, worker: WorkerConfig) -> WorkerAdapter:
        opts = (worker.metadata or {}).get("opencode") or {}
        url = opts.get("url")
        if not isinstance(url, str) or not url.strip():
            raise ConfigError(
                f"worker {worker.worker_id!r}: adapter 'opencode' requires "
                "metadata.opencode.url (the OpenCode server base URL)"
            )
        worktrees = self._build_worktree_manager(worker)
        tuning: dict[str, Any] = {}
        for key in ("poll_seconds", "quiet_seconds", "stall_timeout"):
            if key not in opts:
                continue
            try:
                tuning[key] = float(opts[key])
            except (TypeError, ValueError) as exc:
                raise ConfigError(
                    f"worker {worker.worker_id!r}: metadata.opencode.{key} "
                    f"must be a number"
                ) from exc
        return OpenCodeAdapter(
            worker.worker_id,
            url=url,
            username_env=opts.get("username_env", DEFAULT_USERNAME_ENV),
            password_env=opts.get("password_env", DEFAULT_PASSWORD_ENV),
            worktrees=worktrees,
            on_event=self._on_event,
            on_telemetry=self._on_telemetry,
            on_finish=self._on_finish,
            on_availability_changed=self._on_worker_availability,
            **tuning,
        )

    def _build_worktree_manager(self, worker: WorkerConfig) -> Optional[WorktreeManager]:
        opts = (worker.metadata or {}).get("worktree")
        if opts is None:
            return None
        if not isinstance(opts, dict):
            raise ConfigError(
                f"worker {worker.worker_id!r}: metadata.worktree must be a mapping"
            )
        root = opts.get("root")
        if not isinstance(root, str) or not root.strip():
            raise ConfigError(
                f"worker {worker.worker_id!r}: metadata.worktree.root is required "
                "when worktree isolation is configured"
            )
        base = opts.get("base")
        if base is not None and not isinstance(base, str):
            raise ConfigError(
                f"worker {worker.worker_id!r}: metadata.worktree.base must be a string"
            )
        return WorktreeManager(worktree_root=root, store=self._store, base=base)

    # -------------------------------------------------------------- callbacks

    def _on_event(self, job_id: str, level: str, message: str) -> None:
        try:
            self._manager.append_log(job_id, level, message)
        except Exception:
            logger.exception("failed to persist worker event for job %s", job_id)

    def _on_telemetry(self, record: dict[str, Any]) -> None:
        """Persist only bounded, structured execution metadata."""
        try:
            job_id = str(record.get("job_id") or "")
            if not job_id:
                return
            safe = dict(record)
            safe.pop("timeline", None)
            self._store.append_event(
                kind="telemetry.activity", entity_type="job", entity_id=job_id,
                payload=safe, severity="info",
            )
        except Exception:
            logger.exception("failed to persist telemetry for job %s", record.get("job_id"))

    def _on_finish(
        self,
        job_id: str,
        result: Optional[dict[str, Any]],
        error: Optional[str],
        cancelled: bool,
    ) -> None:
        try:
            if cancelled:
                self._manager.confirm_cancel(job_id)
            elif error is not None:
                self._manager.fail_job(
                    job_id, error,
                    error_class=classify_job_error(error),
                )
            else:
                self._manager.complete_job(job_id, result or {})
        except InvalidTransitionError:
            # Recovery race: a job collected during startup reconciliation
            # may still sit in ASSIGNED because the service never observed
            # the RUNNING transition. Repair the edge, then finalize; a
            # genuinely duplicate finalize is logged, never raised.
            try:
                job = self._manager.get_job(job_id)
            except Exception:
                job = None
            if (
                not error
                and not cancelled
                and job is not None
                and job.state is JobState.ASSIGNED
            ):
                try:
                    self._manager.mark_running(job_id)
                    self._manager.complete_job(job_id, result or {})
                except Exception:
                    logger.exception(
                        "recovery repair failed for job %s", job_id
                    )
            else:
                logger.info(
                    "duplicate finalize ignored for job %s (state=%s)",
                    job_id,
                    job.state if job else "unknown",
                )
        except Exception:
            logger.exception("failed to finalize job %s", job_id)
        # Phase 4B: the task layer consumes terminal job outcomes; task
        # bookkeeping must never break job finalization.
        try:
            self._tasks.on_job_finished(job_id)
        except Exception:
            logger.exception(
                "task-layer reaction to job %s finished state failed", job_id
            )
        # A terminal transition frees worker/inference-group capacity: drain
        # the queue event-driven instead of waiting for the next submit or
        # restart (decision D4).
        self._trigger_sweep()

    def _trigger_sweep(self) -> None:
        """Schedule an event-driven dispatch sweep off the caller's path.

        With no running event loop there is nothing to schedule — the startup
        and submit-time sweeps still cover the queue. Sweep failures are
        logged, never raised into worker callbacks.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._sweep())
        self._sweep_tasks.add(task)
        task.add_done_callback(self._sweep_tasks.discard)

    async def _sweep(self) -> None:
        # Phase 4C: a read-only peer (a second in-process bridge, or any
        # process facing a live persistent daemon) never dispatches —
        # duplicate worker job dispatch is prevented by ownership, not just
        # by the atomic QUEUED -> ASSIGNED transition. A service that never
        # claimed a lease (standalone/embedded use) keeps full behavior.
        if self._read_only_peer:
            return
        # Decision D3: the check re-reads the lease file, so a stale owner
        # (taken over by a live peer) stops dispatching immediately.
        if not self._check_ownership():
            return
        try:
            await self._scheduler.dispatch_queued()
        except Exception:
            logger.exception("dispatch sweep failed")

    def _on_worker_availability(
        self, worker_id: str, available: bool
    ) -> None:
        """Adapter health callback: record the transition in the event log;
        a recovered worker drains the queue."""
        try:
            self._store.append_event(
                kind="worker.unavailable" if not available else "worker.recovered",
                entity_type="worker",
                entity_id=worker_id,
                payload={},
                severity="warning" if not available else "info",
            )
        except Exception:
            logger.exception(
                "failed to persist availability event for worker %s", worker_id
            )
        if available:
            self._trigger_sweep()
