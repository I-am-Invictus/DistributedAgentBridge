"""Runtime-owned V2 activation scheduling and execution.

This module is intentionally an orchestration boundary.  Durable
responsibilities remain authoritative; the activation ledger records attempts,
and the OpenCode adapter is the only component that performs network I/O.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
from dataclasses import dataclass
from typing import Any, Optional

from .adapters.v2_opencode import (
    ExecutionBinding,
    ExecutionObservation,
    ExecutionState,
    V2OpenCodeAdapter,
)
from .organization_activation import (
    ACTIVATION_OPT_IN_KEY,
    Activation,
    ActivationConflict,
    ActivationLedger,
    SLOT_KIND_CHIEF_TURN,
    SLOT_KIND_MANAGER_TURN,
    SLOT_KIND_WORKER_TURN,
    STATUS_AMBIGUOUS,
    STATUS_CLAIMED,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_SENDING,
    STATUS_STOPPED,
    canonical_digest,
)
from .runtime.identity import EngineeringPrincipal, authorize
from . import organization as org
from .organization_agent_actions import EngineeringActionProcessor, action_protocol
from .verified_git import VerifiedGit
from .worktrees import WorktreeManager

logger = logging.getLogger(__name__)

_ROLE_SLOT = {
    "chief_engineer": SLOT_KIND_CHIEF_TURN,
    "engineering_manager": SLOT_KIND_MANAGER_TURN,
    "worker": SLOT_KIND_WORKER_TURN,
}
_TERMINAL_OBSERVATIONS = {
    ExecutionState.SUCCEEDED,
    ExecutionState.FAILED,
    ExecutionState.CANCELLED,
}


class ServiceLeaseGuard:
    """Adapt BridgeService's uncached lease check to the R1 contract."""

    def __init__(self, service: Any) -> None:
        self._service = service

    @property
    def generation(self) -> str:
        return str(getattr(self._service, "_lease_id", "") or "unleased")

    def owns(self) -> bool:
        try:
            if getattr(self._service, "_daemon_owned", False):
                return False
            if getattr(self._service, "_is_owner", False):
                return bool(self._service._check_ownership())
            # Embedded services are deliberately allowed to use deterministic
            # tests and explicit callers without a file lease.
            return not bool(getattr(self._service, "_read_only_peer", False))
        except Exception:
            return False


@dataclass(frozen=True)
class LiveRoleBinding:
    """Server-owned role binding; no endpoint/model comes from a request."""

    principal_id: str
    role: str
    endpoint_key: str
    working_directory: str
    capabilities: frozenset[str]
    context_budget: int = 12000


class ActivationCoordinator:
    """Claim, dispatch, observe, and reconcile V2 activation slots."""

    def __init__(self, service: Any, *, max_active_per_project: int = 4,
                 max_active_per_principal: int = 2) -> None:
        self.service = service
        self.lease = ServiceLeaseGuard(service)
        self.ledger = ActivationLedger(
            service.store,
            lease=self.lease,
            max_active_per_project=max_active_per_project,
            max_active_per_principal=max_active_per_principal,
        )
        self._bindings: dict[str, tuple[LiveRoleBinding, V2OpenCodeAdapter]] = {}
        self._wake_task: Optional[asyncio.Task[None]] = None
        self._wake_pending = False
        self._dispatch_lock = asyncio.Lock()
        self._assignment_worktrees = WorktreeManager(
            worktree_root=os.path.join(os.path.dirname(os.path.abspath(service.store.db_path)), "v2-worker-worktrees"),
            store=service.store,
        )
        # Small coordinator fakes used by the transport tests do not expose
        # the organization boundary; real BridgeService instances always do.
        self.actions = (EngineeringActionProcessor(service)
                        if hasattr(service, "organization") else None)

    def register_binding(self, binding: LiveRoleBinding, adapter: V2OpenCodeAdapter) -> None:
        if getattr(self.service, "secure_execution", None) is not None:
            raise ValueError("legacy live bindings cannot be registered in secure execution mode")
        if binding.role not in _ROLE_SLOT:
            raise ValueError(f"unsupported live role: {binding.role}")
        self._bindings[binding.principal_id] = (binding, adapter)

    def _binding(self, principal_id: str, role: str) -> tuple[LiveRoleBinding, V2OpenCodeAdapter]:
        item = self._bindings.get(principal_id)
        if item is None or item[0].role != role:
            raise ActivationConflict("no authorized execution binding for role principal")
        return item

    @staticmethod
    def _authorize(principal: EngineeringPrincipal, *, roles: frozenset[str], project_id: str) -> None:
        authorize(principal, roles=roles, project_id=project_id)

    def _instruction(self, principal: EngineeringPrincipal, project_id: str,
                     text: str, responsibility_id: str | None = None) -> str:
        if not isinstance(text, str) or not text.strip() or len(text) > 12000:
            raise ValueError("instruction must be bounded non-empty text")
        context = {
            "project_id": project_id,
            "principal_id": principal.principal_id,
            "role": principal.role,
            "responsibility_id": responsibility_id,
            "instruction": text.strip(),
            "action_protocol": action_protocol(principal.role),
        }
        return json.dumps(context, sort_keys=True, separators=(",", ":"))

    async def start_chief_turn(self, principal: EngineeringPrincipal, *, project_id: str,
                               request_id: str, instruction: str) -> Activation:
        self._authorize(principal, roles=frozenset({"chief_engineer"}), project_id=project_id)
        if not request_id or len(request_id) > 128:
            raise ValueError("request_id must be a bounded non-empty identifier")
        binding, adapter = self._binding(principal.principal_id, principal.role)
        exact = self._instruction(principal, project_id, instruction)
        async with self._dispatch_lock:
            return await self._claim_and_dispatch(
                binding, adapter, project_id=project_id, origin_id=request_id,
                origin_revision=0, instruction=exact,
            )

    async def _claim_and_dispatch(self, binding: LiveRoleBinding, adapter: V2OpenCodeAdapter,
                                  *, project_id: str, origin_id: str, origin_revision: int,
                                  instruction: str, responsibility_id: str | None = None,
                                  expected_revision: int | None = None) -> Activation:
        bound = adapter.bind(
            principal_id=binding.principal_id, role=binding.role,
            endpoint_key=binding.endpoint_key, working_directory=binding.working_directory,
            capabilities=binding.capabilities, context_budget=binding.context_budget,
        )
        digest = canonical_digest({"instruction": instruction})
        activation = self.ledger.claim(
            project_id=project_id, slot_kind=_ROLE_SLOT[binding.role],
            origin_id=origin_id, origin_revision=origin_revision,
            principal_id=binding.principal_id, role=binding.role,
            context_digest=digest, endpoint_key=bound.endpoint_key, model=bound.model,
            responsibility_id=responsibility_id,
            expected_responsibility_revision=expected_revision,
        )
        if activation.status != STATUS_CLAIMED:
            return activation
        try:
            handle = await adapter.create_session(bound)
            try:
                self.ledger.mark_sending(activation.activation_id, session_id=handle.session_id)
            except ActivationConflict:
                # Session creation does not issue inference. If a project or
                # responsibility fence changed before the send-intention
                # commit, retire the still-unarmed claim so it cannot strand
                # capacity or be mistaken for a retryable prompt.
                current = self.ledger.get_activation(activation.activation_id)
                if current.status == STATUS_CLAIMED and self.lease.owns():
                    return self.ledger.stop(
                        activation.activation_id,
                        outcome="dispatch fenced before delivery",
                    )
                return current
            # The file lease and SQLite transaction cannot be atomic. This
            # second read fences the physical HTTP request.
            if not self.lease.owns():
                return self.ledger.mark_ambiguous(activation.activation_id, outcome="lease lost before delivery")
            observation = await adapter.deliver(handle, instruction)
            if observation.state is ExecutionState.DELIVERY_AMBIGUOUS:
                return self.ledger.mark_ambiguous(activation.activation_id, outcome=observation.diagnostic)
            observation = await adapter.observe_until_terminal(handle)
            return self.process_execution_result(activation.activation_id, observation)
        except ActivationConflict:
            raise
        except Exception as exc:
            logger.exception("activation dispatch failed; preserving uncertainty")
            try:
                return self.ledger.mark_ambiguous(activation.activation_id, outcome=str(exc)[:1200])
            except ActivationConflict:
                return self.ledger.get_activation(activation.activation_id)

    def process_execution_result(self, activation_id: str, observation: ExecutionObservation) -> Activation:
        """Apply one exact-session observation for R4/R5 result processing."""
        activation = self.ledger.get_activation(activation_id)
        if activation.session_id != observation.session_id:
            raise ActivationConflict("execution result belongs to a different session")
        outcome = json.dumps({
            "state": observation.state.value,
            "result": observation.result[:6000] if observation.result else None,
            "diagnostic": observation.diagnostic[:1200] if observation.diagnostic else None,
            "evidence": [str(item)[:100] for item in observation.evidence[:40]],
            "usage": (observation.usage.__dict__ if observation.usage else None),
        }, sort_keys=True)
        if observation.state is ExecutionState.SUCCEEDED:
            result = self.ledger.mark_completed(activation_id, outcome=outcome)
        elif observation.state is ExecutionState.FAILED:
            result = self.ledger.mark_failed(activation_id, outcome=outcome)
        elif observation.state is ExecutionState.CANCELLED:
            result = self.ledger.stop(activation_id, outcome=outcome)
        else:
            result = self.ledger.mark_ambiguous(activation_id, outcome=outcome)
        if result.status in {STATUS_COMPLETED, STATUS_FAILED, STATUS_STOPPED}:
            self.wakeup()
        if result.status == STATUS_COMPLETED and observation.state is ExecutionState.SUCCEEDED and self.actions is not None:
            # Action application is deterministic and never repairs or retries
            # model output.  A rejected action is retained as a durable receipt
            # while the observed model execution remains completed.
            try:
                self.actions.apply(activation_id, observation.result or "")
            except Exception as exc:
                logger.warning("engineering action rejected for %s: %s", activation_id, exc)
        return result

    async def stop(self, principal: EngineeringPrincipal, activation_id: str) -> Activation:
        async with self._dispatch_lock:
            return await self._stop_unlocked(principal, activation_id)

    async def _stop_unlocked(self, principal: EngineeringPrincipal, activation_id: str) -> Activation:
        activation = self.ledger.get_activation(activation_id)
        self._authorize(principal, roles=frozenset({"product_owner", "runtime_service"}), project_id=activation.project_id)
        if principal.role == "product_owner" and activation.project_id not in principal.projects:
            raise PermissionError("principal is not authorized for this project")
        secure = getattr(self.service, "secure_execution", None)
        if secure is not None and activation.role == "worker" and activation.session_id:
            await asyncio.to_thread(secure.cancel, "worker", activation.session_id)
            return self.ledger.stop(activation_id, outcome="operator fenced isolated Worker")
        item = self._bindings.get(activation.principal_id)
        if item and activation.session_id and activation.status in {STATUS_CLAIMED, STATUS_SENDING, STATUS_AMBIGUOUS}:
            binding, adapter = item
            bound = adapter.bind(principal_id=binding.principal_id, role=binding.role,
                                 endpoint_key=binding.endpoint_key, working_directory=binding.working_directory,
                                 capabilities=binding.capabilities, context_budget=binding.context_budget)
            handle = adapter.observe_existing(bound, activation.session_id)
            observed = await adapter.cancel(handle)
            if observed.state is ExecutionState.CANCELLED:
                return self.ledger.stop(activation_id, outcome="confirmed cancellation")
            return self.ledger.mark_ambiguous(activation_id, outcome="cancellation uncertain")
        return self.ledger.stop(activation_id, outcome="operator stop before session")

    def status(self, activation_id: str) -> Activation:
        return self.ledger.get_activation(activation_id)

    def list(self, **filters: Any) -> list[Activation]:
        return self.ledger.list_activations(**filters)

    def set_activation_enabled(self, principal: EngineeringPrincipal, project_id: str, enabled: bool) -> Any:
        self._authorize(principal, roles=frozenset({"product_owner", "runtime_service"}), project_id=project_id)
        project = self.service.task_store.update_project_metadata(
            project_id, {ACTIVATION_OPT_IN_KEY: bool(enabled)}
        )
        if project is None:
            raise ValueError(f"unknown project: {project_id}")
        self.service.store.append_event(kind="v2.activation_enabled", entity_type="project",
                                        entity_id=project_id, payload={"enabled": bool(enabled), "principal_id": principal.principal_id})
        if enabled:
            self.wakeup()
        return project

    def wakeup(self) -> None:
        if self._wake_task is not None and not self._wake_task.done():
            self._wake_pending = True
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._wake_task = loop.create_task(self._reconcile_and_dispatch())

    async def _reconcile_and_dispatch(self) -> None:
        try:
            handoffs = getattr(self.service, "handoffs", None)
            if handoffs is not None:
                await handoffs.reconcile()
            await self.scan_and_dispatch()
        except sqlite3.ProgrammingError:
            # Embedded callers may close the store directly.  No durable work
            # can be reconciled after that boundary, and the task must not
            # leak an unhandled exception during teardown.
            return
        except Exception:
            logger.exception("live handoff or activation reconciliation is blocked")

    async def scan_and_dispatch(self) -> None:
        try:
            async with self._dispatch_lock:
                rows = self.service.store.connection.execute(
                    "SELECT responsibility_id, project_id, owner_id, owner_role, revision, task_id "
                    "FROM engineering_responsibilities WHERE state IN ('assigned','acknowledged') "
                    "ORDER BY created_at, responsibility_id LIMIT 200"
                ).fetchall()
                pending = []
                for row in rows:
                    item = self._bindings.get(row["owner_id"])
                    secure = getattr(self.service, "secure_execution", None)
                    isolated = (secure is not None and row["owner_role"] == "worker"
                                and row["owner_id"] in secure.config.worker_principals)
                    if not isolated and (item is None or item[0].role != row["owner_role"]):
                        continue
                    existing = self.ledger.find_by_origin(row["project_id"], _ROLE_SLOT.get(row["owner_role"], ""), row["responsibility_id"], row["revision"])
                    if existing is not None:
                        continue
                    principal = self.service.organization._principals.get(row["owner_id"])
                    if principal is None:
                        continue
                    try:
                        pending.append(self._dispatch_secure_worker(row, principal) if isolated else
                                       self._dispatch_responsibility(row, principal, item))
                    except (ActivationConflict, PermissionError, KeyError, ValueError):
                        continue
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
        finally:
            current = asyncio.current_task()
            if self._wake_task is current:
                self._wake_task = None
            if self._wake_pending:
                self._wake_pending = False
                self.wakeup()

    async def _dispatch_secure_worker(self, row, principal) -> None:
        secure = self.service.secure_execution
        pid, rid, revision = row["project_id"], row["responsibility_id"], row["revision"]
        self._authorize(principal, roles=frozenset({"worker"}), project_id=pid)
        project = self.service.organization._project(pid)
        git = VerifiedGit(project.repo_path, hardened=True)
        target = project.metadata.get("integration_target_branch")
        base = git.ref(target) if isinstance(target, str) and target.startswith("refs/heads/") else None
        if not base:
            raise ActivationConflict("secure Worker requires an authorized target tip")
        task = self.service.task_store.get_task(row["task_id"])
        if task is None or task.project_id != pid or VerifiedGit(task.repo_path).path != git.path:
            raise ActivationConflict("secure Worker task does not bind the project repository")
        context = self.service.organization.role_context(principal, org.ContextQuery(project_id=pid, responsibility_id=rid))
        instruction = json.dumps({"responsibility": context.model_dump(mode="json"),
                                  "responsibility_record": dict(self.service.organization._responsibility(pid, rid)),
                                  "base": base, "action_protocol": action_protocol("worker")}, sort_keys=True)
        if len(instruction.encode()) > 12000:
            raise ActivationConflict("secure Worker context exceeds the configured bound")
        activation = self.ledger.claim(project_id=pid, slot_kind=SLOT_KIND_WORKER_TURN,
            origin_id=rid, origin_revision=revision, principal_id=principal.principal_id, role="worker",
            context_digest=canonical_digest({"instruction": instruction}), endpoint_key="systemd-s1",
            model="operator-worker-command", responsibility_id=rid, expected_responsibility_revision=revision)
        if activation.status != STATUS_CLAIMED:
            return
        binding = {"project": pid, "principal": principal.principal_id, "responsibility": rid,
                   "revision": revision, "repo": git.identity(), "activation": activation.activation_id,
                   "base": base, "files": task.authorized_files}
        identity, _ = secure._journal("worker", binding)
        self.ledger.mark_sending(activation.activation_id, session_id=identity)
        try:
            if not self.lease.owns():
                raise ActivationConflict("ownership lost before isolated execution")
            _, text = await asyncio.to_thread(secure.worker, git, binding, instruction)
            self.process_execution_result(activation.activation_id, ExecutionObservation(
                ExecutionState.SUCCEEDED, identity, result=text))
        except Exception as exc:
            logger.warning("isolated activation unresolved: %s", exc)
            try:
                self.ledger.mark_ambiguous(activation.activation_id, outcome=str(exc)[:1200])
            except ActivationConflict:
                pass

    async def _dispatch_responsibility(self, row, principal, item) -> None:
        binding, adapter = item
        if row["owner_role"] == "worker":
            project = self.service.organization._project(row["project_id"])
            target = project.metadata.get("integration_target_branch")
            git = VerifiedGit(project.repo_path)
            base = git.ref(target) if isinstance(target, str) and target.startswith("refs/heads/") else None
            if not base:
                base = git.run("rev-parse", "HEAD").stdout.decode().strip()
            info = self._assignment_worktrees.create_for_assignment(
                project.repo_path, row["responsibility_id"], base,
            )
            binding = LiveRoleBinding(
                principal_id=binding.principal_id, role=binding.role,
                endpoint_key=binding.endpoint_key, working_directory=info.path,
                capabilities=binding.capabilities, context_budget=binding.context_budget,
            )
        context = self.service.organization.role_context(
            principal,
            org.ContextQuery(project_id=row["project_id"], responsibility_id=row["responsibility_id"]),
        )
        if hasattr(context, "model_dump"):
            context = context.model_dump(mode="json")
        instruction = json.dumps({
            "responsibility": context,
            "responsibility_record": dict(self.service.organization._responsibility(
                row["project_id"], row["responsibility_id"])),
            "directive": "execute the assigned responsibility and return exactly one typed engineering action",
        }, sort_keys=True, separators=(",", ":"))
        await self._claim_and_dispatch(
            binding, adapter, project_id=row["project_id"],
            origin_id=row["responsibility_id"], origin_revision=row["revision"],
            instruction=instruction, responsibility_id=row["responsibility_id"],
            expected_revision=row["revision"],
        )

    async def startup_recovery(self) -> None:
        """Observe persisted sessions; never create a replacement session."""
        for activation in self.ledger.list_unresolved(limit=500):
            item = self._bindings.get(activation.principal_id)
            if not activation.session_id:
                # A claimed activation has not persisted a send intention, so
                # no prompt could have been issued. Retire it after restart
                # rather than letting its origin permanently block scheduling.
                if activation.status == STATUS_CLAIMED and self.lease.owns():
                    try:
                        self.ledger.stop(activation.activation_id, outcome="unarmed claim recovered at startup")
                    except ActivationConflict:
                        pass
                continue
            if item is None:
                continue
            binding, adapter = item
            try:
                bound = adapter.bind(principal_id=binding.principal_id, role=binding.role,
                                     endpoint_key=binding.endpoint_key, working_directory=binding.working_directory,
                                     capabilities=binding.capabilities, context_budget=binding.context_budget)
                handle = adapter.observe_existing(bound, activation.session_id)
                observation = await adapter.retrieve_result(handle)
                if observation.state in _TERMINAL_OBSERVATIONS:
                    try:
                        self.process_execution_result(activation.activation_id, observation)
                    except ActivationConflict:
                        logger.info("stale activation result retained: %s", activation.activation_id)
            except Exception:
                logger.exception("could not observe persisted activation %s", activation.activation_id)
        handoffs = getattr(self.service, "handoffs", None)
        if handoffs is not None:
            try:
                await handoffs.reconcile()
            except Exception:
                logger.exception("startup handoff reconciliation is blocked")

    async def shutdown(self) -> None:
        if self._wake_task is not None and not self._wake_task.done():
            self._wake_task.cancel()
            try:
                await self._wake_task
            except asyncio.CancelledError:
                pass
        for _, adapter in self._bindings.values():
            await adapter.shutdown()
