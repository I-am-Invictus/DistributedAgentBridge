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
from .organization_agent_actions import ActionEnvelope, ActionRejected, EngineeringActionProcessor, action_protocol
from .organization_live_prompt import CONTEXT_MARKER, build_isolated_instruction
from .secure_execution import IsolatedTurnCancelled, IsolatedTurnFailed
from .repository_readiness import RepositoryNotReady, repository_readiness
from .verified_git import IntegrationPrecheckError, VerifiedGit
from .worktrees import WorktreeManager

logger = logging.getLogger(__name__)
CORRECTION_LIMIT = 2
CORRECTION_ORIGIN = "correction:"
MAX_ACTIVATION_RESULT_CHARS = 64 * 1024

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
        self._isolated_turns: set[asyncio.Task] = set()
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
        secure = getattr(self.service, 'secure_execution', None)
        if secure is not None and principal_id in secure.roles:
            principal = self.service.organization._principals.get(principal_id)
            if principal is not None and principal.role == role:
                config = secure.roles[principal_id]
                return LiveRoleBinding(principal_id, role, config.endpoint_key, '/tmp', frozenset()), None
        item = self._bindings.get(principal_id)
        if item is None or item[0].role != role:
            raise ActivationConflict("no authorized execution binding for role principal")
        return item

    def has_binding(self, principal_id: str) -> bool:
        secure = getattr(self.service, 'secure_execution', None)
        return principal_id in self._bindings or (secure is not None and principal_id in secure.roles)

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
            existing = self.ledger.find_by_origin(project_id, SLOT_KIND_CHIEF_TURN, request_id, 0)
            result = await self._claim_and_dispatch(
                binding, adapter, project_id=project_id, origin_id=request_id,
                origin_revision=0, instruction=exact,
            )
            if adapter is None and existing is None:
                self.service.store.append_event(kind='v2.chief.input', entity_type='principal',
                    entity_id=principal.principal_id, project_id=project_id,
                    payload={'instruction': instruction, 'activation_id': result.activation_id})
            return result

    async def _claim_and_dispatch(self, binding: LiveRoleBinding, adapter: V2OpenCodeAdapter,
                                  *, project_id: str, origin_id: str, origin_revision: int,
                                  instruction: str, responsibility_id: str | None = None,
                                  expected_revision: int | None = None) -> Activation:
        if adapter is None:
            secure = self.service.secure_execution
            configured = secure.roles[binding.principal_id]
            principal = self.service.organization._principals[binding.principal_id]
            self._authorize(principal, roles=frozenset({binding.role}), project_id=project_id)
            existing = self.ledger.find_by_origin(project_id, _ROLE_SLOT[binding.role], origin_id, origin_revision)
            if existing is None and binding.role == "engineering_manager" and responsibility_id:
                record = self.service.organization._responsibility(project_id, responsibility_id)
                if record.kind == "review" and record.state == "acknowledged":
                    instruction = await self._review_instruction(project_id, record, instruction)
            prompt = (build_isolated_instruction(self.service, principal, project_id, instruction,
                        responsibility_id=responsibility_id) if existing is None else None)
            activation = self.ledger.claim(
                project_id=project_id, slot_kind=_ROLE_SLOT[binding.role],
                origin_id=origin_id, origin_revision=origin_revision, principal_id=binding.principal_id,
                role=binding.role, context_digest=(existing.context_digest if existing else
                                                   canonical_digest({'instruction': prompt})),
                endpoint_key=configured.endpoint_key, model=configured.model,
                responsibility_id=responsibility_id, expected_responsibility_revision=expected_revision,
            )
            if activation.status != STATUS_CLAIMED:
                return activation
            if prompt is None:
                return activation
            manifest = {'activation': activation.activation_id, 'project': project_id,
                        'principal': binding.principal_id, 'endpoint': configured.endpoint_key,
                        'model': configured.model}
            return self._launch_isolated(activation, manifest, prompt)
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

    async def _review_instruction(self, project_id, record, instruction):
        organization = self.service.organization
        project = organization._project(project_id)
        command = project.metadata.get("verification_command")
        secure = self.service.secure_execution
        submit = organization._latest_submission(record.task_id)
        if not command or not submit or submit.submission_id != record.submission_id:
            return instruction
        # Keep this a review preview, never an integration or a delivery-branch update.
        rows = self.service.store.connection.execute(
            "SELECT task_id, authorized_files FROM tasks WHERE project_id = ? AND milestone_id = ? "
            "AND state != 'CANCELLED' ORDER BY task_id LIMIT 5", (project_id, record.milestone_id)
        ).fetchall()
        if len(rows) > 4:
            return instruction
        candidates = [(s, json.loads(row[1])) for row in rows
                      if (s := organization._latest_submission(row[0])) is not None]
        if not candidates or any(not s.git_base or not s.artifact_ref.startswith("git:") for s, _ in candidates):
            return instruction

        def verify():
            from contextlib import ExitStack
            git = VerifiedGit(project.repo_path, executor=secure)
            base = submit.git_base
            if any(s.git_base != base for s, _ in candidates):
                return None
            commits = [s.artifact_ref[4:] for s, _ in candidates]
            for commit, (_, files) in zip(commits, candidates):
                git.validate_source(commit, base, base, files)
            with ExitStack() as stages:
                tip = commits[0]
                for commit, (_, files) in zip(commits[1:], candidates[1:]):
                    _, tip, _ = stages.enter_context(git.staged(commit, tip, files, "Review preview"))
                result = git.verify_revision(command, tip, binding={"project": project_id, "purpose": "review",
                                                                    "candidates": commits})
            output = result.get("stdout", "") + result.get("stderr", "")
            failure_lines = list(dict.fromkeys(line for line in output.splitlines()
                if line.startswith(("AssertionError:", "AttributeError:", "ImportError:", "ModuleNotFoundError:",
                                    "ConfigError:", "OSError:", "FAILED", "Ran ")) or ".ConfigError:" in line))
            return {key: result.get(key) for key in ("status", "exit_code", "execution_id", "failure")} | {
                "command": command, "candidates": commits, "tested_revision": tip,
                "all_assignments_submitted": len(candidates) == len(rows),
                "failure_and_count_excerpt": "\n".join(failure_lines)[:650],
                "output_tail": output[-1000:],
            }

        try:
            result = await asyncio.to_thread(verify)
        except IntegrationPrecheckError as exc:
            result = {"status": "unavailable", "reason": str(exc)[:300]}
        return json.dumps(json.loads(instruction) | {"trusted_review_verification": result}) if result else instruction

    def process_execution_result(self, activation_id: str, observation: ExecutionObservation, *, decision_prompt=None) -> Activation:
        """Apply one exact-session observation for R4/R5 result processing."""
        activation = self.ledger.get_activation(activation_id)
        if activation.session_id != observation.session_id:
            raise ActivationConflict("execution result belongs to a different session")
        outcome = json.dumps({
            "state": observation.state.value,
            # Retain the bounded adapter result intact so structured action
            # validation can distinguish a complete plan from transport loss.
            "result": observation.result[:MAX_ACTIVATION_RESULT_CHARS] if observation.result else None,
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
            try:
                text = observation.result or ''
                snapshot = json.loads(decision_prompt.split(CONTEXT_MARKER, 1)[1]) if decision_prompt else {}
                expected = snapshot.get("action_kind")
                if self._is_chief_reply(activation, text) and expected in {None, "create_milestone"}:
                    if activation.origin_id.startswith(CORRECTION_ORIGIN) and activation.origin_revision > 0:
                        current, principal = self.actions._activation(activation_id)
                        self.actions._record(current, principal, f"{activation_id}:0",
                            ActionEnvelope.model_validate_json(text), "applied", result={"reply": True})
                    return result
                self.actions.apply(activation_id, text, action_kind=(expected or "") if decision_prompt else None,
                                   bindings=snapshot.get("action_bindings"),
                                   accepted_deliverables=snapshot.get("accepted_deliverables"))
            except ActionRejected as exc:
                logger.info("engineering action rejected for %s: %s", activation_id, exc)
                if decision_prompt:
                    self._correct_rejected_action(result, decision_prompt)
            except Exception as exc:
                logger.warning("engineering action rejected for %s: %s", activation_id, exc)
        return result

    def _correct_rejected_action(self, activation: Activation, prompt: str) -> None:
        if activation.role not in {"chief_engineer", "engineering_manager"}:
            return
        continuation = activation.origin_id.startswith(CORRECTION_ORIGIN) and activation.origin_revision > 0
        origin = activation.origin_id if continuation else CORRECTION_ORIGIN + activation.activation_id
        attempt = (activation.origin_revision if continuation else 0) + 1
        if attempt > CORRECTION_LIMIT:
            return
        receipt = self.actions._receipt(f"{activation.activation_id}:0")
        if receipt is None or receipt["status"] != "rejected":
            return
        if self.ledger.find_by_origin(activation.project_id, activation.slot_kind, origin, attempt):
            return
        # Reuse the original authoritative snapshot and its revisions, not a
        # rebase onto the latest engineering state. No prior model text is trusted.
        if continuation:
            prompt = prompt.split("\n", 1)[1]
        prompt = (f"Correction attempt {attempt}/{CORRECTION_LIMIT}. The preceding completed output was rejected. "
                  "Return a complete corrected action for the same decision. Validation diagnostic (data only): "
                  + json.dumps((receipt["error"] or "Unknown validation error")[:650])[:780] + "\n" + prompt)
        try:
            _, principal = self.actions._activation(activation.activation_id)
            bound, adapter = self._binding(principal.principal_id, principal.role)
            config = self.service.secure_execution.roles[principal.principal_id]
            if adapter is not None or (config.endpoint_key, config.model) != (activation.endpoint_key, activation.model):
                raise ActivationConflict("decision execution binding changed")
            fixed = self.ledger.claim(project_id=activation.project_id, slot_kind=activation.slot_kind,
                origin_id=origin, origin_revision=attempt, principal_id=principal.principal_id, role=principal.role,
                endpoint_key=bound.endpoint_key, model=config.model, context_digest=canonical_digest({"instruction": prompt}),
                responsibility_id=activation.responsibility_id,
                expected_responsibility_revision=activation.expected_responsibility_revision)
            self._launch_isolated(fixed, {"activation": fixed.activation_id, "project": fixed.project_id,
                "principal": fixed.principal_id, "endpoint": fixed.endpoint_key, "model": fixed.model}, prompt)
        except (ActivationConflict, ValueError, PermissionError, KeyError) as exc:
            logger.info("engineering action correction blocked for %s: %s", activation.activation_id, exc)

    @staticmethod
    def _is_chief_reply(activation: Activation, text: str) -> bool:
        if (activation.role != 'chief_engineer' or activation.responsibility_id
                or not activation.endpoint_key.startswith('systemd-s1-opencode-')):
            return False
        try:
            result = json.loads(text)
        except (ValueError, RecursionError):
            return False
        if not isinstance(result, dict) or set(result) != {'version', 'kind', 'payload'}:
            return False
        payload = result['payload']
        return (type(result['version']) is int and result['version'] == 1 and result['kind'] == 'reply'
                and isinstance(payload, dict) and set(payload) == {'message'}
                and isinstance(payload['message'], str) and bool(payload['message'].strip()))

    async def stop(self, principal: EngineeringPrincipal, activation_id: str) -> Activation:
        if getattr(self.service, 'secure_execution', None) is not None:
            return await self._stop_unlocked(principal, activation_id)
        async with self._dispatch_lock:
            return await self._stop_unlocked(principal, activation_id)

    async def _stop_unlocked(self, principal: EngineeringPrincipal, activation_id: str) -> Activation:
        activation = self.ledger.get_activation(activation_id)
        self._authorize(principal, roles=frozenset({"product_owner", "runtime_service"}), project_id=activation.project_id)
        if principal.role == "product_owner" and activation.project_id not in principal.projects:
            raise PermissionError("principal is not authorized for this project")
        secure = getattr(self.service, "secure_execution", None)
        if secure is not None and activation.session_id:
            if activation.status not in {STATUS_CLAIMED, STATUS_SENDING, STATUS_AMBIGUOUS}:
                return activation
            confirmed = await asyncio.to_thread(secure.cancel, "worker", activation.session_id)
            current = self.ledger.get_activation(activation_id)
            if current.status not in {STATUS_CLAIMED, STATUS_SENDING, STATUS_AMBIGUOUS}:
                return current
            if confirmed:
                return self.ledger.stop(activation_id, outcome="isolated unit cancellation confirmed")
            return self.ledger.mark_ambiguous(activation_id, outcome="cancellation not confirmed; inspect isolated execution")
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
        if activation.status == STATUS_CLAIMED and not activation.session_id:
            return self.ledger.stop(activation_id, outcome="operator stop before session")
        return activation

    def _reconciliation_evidence(self, activation: Activation) -> dict[str, Any]:
        secure = getattr(self.service, "secure_execution", None)
        if secure is None or activation.role != "worker":
            raise ActivationConflict("operator reconciliation requires secure Worker execution")
        execution = secure.inspect_worker(activation.activation_id)
        conn = self.service.store.connection
        receipt = conn.execute(
            "SELECT 1 FROM v2_action_receipts WHERE activation_id = ? LIMIT 1",
            (activation.activation_id,),
        ).fetchone() is not None
        submission = False
        integration = False
        if activation.responsibility_id:
            responsibility = conn.execute(
                "SELECT task_id FROM engineering_responsibilities WHERE project_id = ? "
                "AND responsibility_id = ?",
                (activation.project_id, activation.responsibility_id),
            ).fetchone()
            task_id = responsibility["task_id"] if responsibility else None
            if task_id:
                submission = conn.execute(
                    "SELECT 1 FROM deliverable_submissions WHERE task_id = ? LIMIT 1",
                    (task_id,),
                ).fetchone() is not None
                integration = conn.execute(
                    "SELECT 1 FROM v2_integration_intents WHERE project_id = ? "
                    "AND task_id = ? LIMIT 1", (activation.project_id, task_id),
                ).fetchone() is not None
        checks = {
            "execution_terminated": execution["active_state"] in {"inactive", "dead", "failed"},
            "no_action_receipt": not receipt and not execution["action_exists"],
            "no_submission": not submission,
            "no_candidate": not submission and not execution["candidate_exists"],
            "no_transfer": not execution["transfer_exists"],
            "no_integration_intent": not integration,
            "no_committed_action": not receipt,
        }
        return {"checks": checks, "execution": execution,
                "authoritative": {"action_receipt": receipt, "submission": submission,
                                  "integration_intent": integration}}

    async def reconcile_ambiguous(
        self, principal: EngineeringPrincipal, activation_id: str, *,
        request_id: str, authorization: str, expected_status: str,
        responsibility_id: str | None, expected_responsibility_revision: int | None,
    ) -> tuple[Activation, dict[str, Any]]:
        """Operator-authorized retirement after independent stale-run checks."""
        self._authorize(principal, roles=frozenset({"product_owner", "runtime_service"}),
                        project_id=self.ledger.get_activation(activation_id).project_id)
        if authorization != "retire_ambiguous":
            raise PermissionError("explicit retire_ambiguous authorization is required")
        activation = self.ledger.get_activation(activation_id)
        evidence = self._reconciliation_evidence(activation)
        evidence_digest = canonical_digest({
            "activation_id": activation.activation_id,
            "session_id": activation.session_id,
            "status": activation.status,
            "responsibility_id": activation.responsibility_id,
            "expected_responsibility_revision": activation.expected_responsibility_revision,
            "evidence": evidence,
        })
        result, record = self.ledger.reconcile_ambiguous(
            activation.activation_id, request_id=request_id, operator_id=principal.principal_id,
            expected_status=expected_status,
            expected_responsibility_id=responsibility_id,
            expected_responsibility_revision=expected_responsibility_revision,
            checks=evidence["checks"], evidence_digest=evidence_digest,
        )
        record["checks"] = evidence["checks"]
        record["execution"] = evidence["execution"]
        record["authoritative"] = evidence["authoritative"]
        return result, record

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
                    "SELECT responsibility_id, project_id, owner_id, owner_role, revision, task_id, state "
                    "FROM engineering_responsibilities WHERE state IN ('assigned','acknowledged') "
                    "ORDER BY created_at, responsibility_id LIMIT 200"
                ).fetchall()
                pending = []
                for row in rows:
                    project = self.service.task_store.get_project(row["project_id"])
                    if not project or not project.metadata.get(ACTIVATION_OPT_IN_KEY) or project.metadata.get("execution_suspended") or project.metadata.get("unregistered"):
                        continue
                    try:
                        item = self._binding(row['owner_id'], row['owner_role'])
                    except ActivationConflict:
                        item = None
                    secure = getattr(self.service, "secure_execution", None)
                    isolated = (secure is not None and row["owner_role"] == "worker"
                                and row["owner_id"] in secure.config.worker_principals)
                    if not isolated and (item is None or item[0].role != row["owner_role"]):
                        self._record_dispatch_block(row, "prerequisite_missing", "No authorized execution binding for this role principal")
                        continue
                    existing = self.ledger.find_by_origin(row["project_id"], _ROLE_SLOT.get(row["owner_role"], ""), row["responsibility_id"], row["revision"])
                    if existing is not None:
                        continue
                    principal = self.service.organization._principals.get(row["owner_id"])
                    if principal is None:
                        continue
                    pending.append((row, self._dispatch_secure_worker(row, principal) if isolated else
                                    self._dispatch_responsibility(row, principal, item)))
                if pending:
                    results = await asyncio.gather(*(work for _, work in pending), return_exceptions=True)
                    for (row, _), result in zip(pending, results, strict=True):
                        if isinstance(result, RepositoryNotReady):
                            self._record_dispatch_block(row, "repository_readiness", result.result["reason"],
                                                        **{k: result.result[k] for k in ("repository", "prerequisite", "recommendation")})
                        elif isinstance(result, ActivationConflict) and "activation capacity exceeded" in str(result):
                            self._record_dispatch_block(row, "capacity_blocked", str(result))
                        elif isinstance(result, (IntegrationPrecheckError, ActivationConflict, org.OrganizationConflict, PermissionError, ValueError, KeyError, OSError)):
                            self._record_dispatch_block(row, "dispatch_failed", str(result))
                        elif isinstance(result, Exception):
                            logger.error("unexpected V2 dispatch error for %s", row["responsibility_id"], exc_info=result)
                            self._record_dispatch_block(row, "dispatch_failed", "Unexpected runtime dispatch error; no cause classified")
        finally:
            current = asyncio.current_task()
            if self._wake_task is current:
                self._wake_task = None
            if self._wake_pending:
                self._wake_pending = False
                self.wakeup()

    def _record_dispatch_block(self, row, code, reason, **details):
        rid, pid = row["responsibility_id"], row["project_id"]
        payload = {"revision": row["revision"], "code": code, "reason": reason[:500], **details}
        previous = self.service.store.connection.execute(
            "SELECT payload FROM events WHERE project_id=? AND entity_id=? AND kind='v2.dispatch.blocked' ORDER BY id DESC LIMIT 1",
            (pid, rid),
        ).fetchone()
        if not previous or json.loads(previous[0]) != payload:
            self.service.store.append_event(kind="v2.dispatch.blocked", entity_type="responsibility", entity_id=rid,
                                            project_id=pid, payload=payload)

    async def _dispatch_secure_worker(self, row, principal, *, origin_id=None, origin_revision=None, operator_note="",
                                      checkpoint_origin=None) -> None:
        secure = self.service.secure_execution
        pid, rid, revision = row["project_id"], row["responsibility_id"], row["revision"]
        self._authorize(principal, roles=frozenset({"worker"}), project_id=pid)
        project = self.service.organization._project(pid)
        target = project.metadata.get("integration_target_branch")
        git, readiness = repository_readiness(project.repo_path, target, isolated=True)
        base = readiness["revision"]
        task = self.service.task_store.get_task(row["task_id"])
        if task is None or task.project_id != pid or VerifiedGit(task.repo_path).path != git.path:
            raise ActivationConflict("secure Worker task does not bind the project repository")
        start_revision = base
        previous = self.service.organization._latest_submission(row["task_id"])
        if previous is not None:
            if not previous.artifact_ref.startswith("git:") or not previous.git_base:
                raise ActivationConflict("correction submission has no exact Git provenance")
            candidate = previous.artifact_ref[4:]
            if previous.git_base != base or not git.ancestor(base, candidate) or git.ancestor(candidate, base):
                raise ActivationConflict("correction submission is not a verified child of the delivery base")
            start_revision = candidate
        if checkpoint_origin is not None:
            existing = self.ledger.find_by_origin(pid, SLOT_KIND_WORKER_TURN, origin_id, origin_revision)
            if existing is not None:
                return existing
            expected = {"project": pid, "principal": principal.principal_id, "responsibility": rid,
                        "revision": revision, "repo": git.identity(), "activation": checkpoint_origin.activation_id,
                        "base": base, "files": task.authorized_files}

            def current():
                if not self.lease.owns() or git.ref(target) != base:
                    raise ActivationConflict("checkpoint assignment base or runtime lease changed")
                if self.service.organization._project(pid).metadata.get("execution_suspended"):
                    raise ActivationConflict("checkpoint project execution is suspended")
                item = self.service.organization._responsibility(pid, rid)
                if (item.owner_id, item.revision, item.state) != (principal.principal_id, revision, "acknowledged"):
                    raise ActivationConflict("checkpoint responsibility is no longer current")

            start_revision = secure.checkpoint(git, checkpoint_origin, expected, current)
        context = self.service.organization.role_context(principal, org.ContextQuery(project_id=pid, responsibility_id=rid))
        instruction = json.dumps({"responsibility": context.model_dump(mode="json"),
                                  "responsibility_record": dict(self.service.organization._responsibility(pid, rid)),
                                   "base": base, "start_revision": start_revision, "operator_retry_note": operator_note,
                                   "checkpoint_origin": checkpoint_origin.activation_id if checkpoint_origin else None,
                                  "action_protocol": action_protocol("worker")}, sort_keys=True)
        if secure.roles:
            instruction = build_isolated_instruction(self.service, principal, pid, instruction, responsibility_id=rid)
        if len(instruction.encode()) > 12000:
            raise ActivationConflict("secure Worker context exceeds the configured bound")
        activation = self.ledger.claim(project_id=pid, slot_kind=SLOT_KIND_WORKER_TURN,
            origin_id=origin_id or rid,
            origin_revision=revision if origin_revision is None else origin_revision,
            principal_id=principal.principal_id, role="worker",
             context_digest=canonical_digest({"instruction": instruction}),
             endpoint_key=secure.roles[principal.principal_id].endpoint_key if secure.roles else 'systemd-s1',
             model=secure.roles[principal.principal_id].model if secure.roles else 'operator-worker-command',
             responsibility_id=rid, expected_responsibility_revision=revision)
        if activation.status != STATUS_CLAIMED:
            return
        binding = {"project": pid, "principal": principal.principal_id, "responsibility": rid,
                   "revision": revision, "repo": git.identity(), "activation": activation.activation_id,
                   "base": base, "start_revision": start_revision, "files": task.authorized_files}
        if not secure.roles:
            identity, _ = secure._journal('worker', binding)
            self.ledger.mark_sending(activation.activation_id, session_id=identity)
            await self._run_isolated(activation, identity, binding, instruction, git=git)
            return activation
        else:
            return self._launch_isolated(activation, binding, instruction, git=git)

    def _launch_isolated(self, activation, binding, instruction, *, git=None):
        secure = self.service.secure_execution
        try:
            identity, _ = secure._journal('worker', binding)
        except (OSError, ValueError) as exc:
            return self.ledger.stop(activation.activation_id,
                outcome=f'isolated turn not launched: journal unavailable ({type(exc).__name__})')
        armed = self.ledger.mark_sending(activation.activation_id, session_id=identity)
        task = asyncio.create_task(self._run_isolated(activation, identity, binding, instruction, git=git))
        self._isolated_turns.add(task)
        task.add_done_callback(self._isolated_turns.discard)
        return armed

    async def _run_isolated(self, activation, identity, binding, instruction, *, git=None):
        secure = self.service.secure_execution
        try:
            if not self.lease.owns():
                raise ActivationConflict("ownership lost before isolated execution")
            if git is None:
                _, text = await asyncio.to_thread(secure.turn, binding, instruction, activation.role)
            else:
                _, text = await asyncio.to_thread(secure.worker, git, binding, instruction)
            _, directory = secure._journal('worker', binding)
            if (directory / 'cancelled').exists():
                self.ledger.stop(activation.activation_id, outcome='isolated execution fenced by operator')
                return
            self.process_execution_result(activation.activation_id, ExecutionObservation(
                ExecutionState.SUCCEEDED, identity, result=text),
                decision_prompt=instruction if activation.role != 'worker' or secure.roles else None)
        except IsolatedTurnCancelled as exc:
            try:
                self.ledger.stop(activation.activation_id, outcome=str(exc))
            except ActivationConflict:
                pass
        except IsolatedTurnFailed as exc:
            try:
                self.process_execution_result(activation.activation_id, ExecutionObservation(
                    ExecutionState.FAILED, identity, diagnostic=str(exc)))
            except ActivationConflict:
                pass
        except Exception as exc:
            logger.warning("isolated activation unresolved: %s", exc)
            try:
                self.ledger.mark_ambiguous(activation.activation_id, outcome=str(exc)[:1200])
            except ActivationConflict:
                pass

    async def _dispatch_responsibility(self, row, principal, item, *, origin_id=None, origin_revision=None, operator_note="") -> None:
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
            org.ContextQuery(
                project_id=row["project_id"], responsibility_id=row["responsibility_id"],
                budget_bytes=12000 if row["owner_role"] == "engineering_manager" else 8192,
            ),
        )
        if hasattr(context, "model_dump"):
            context = context.model_dump(mode="json")
        instruction = json.dumps({
            "responsibility": context,
            "operator_retry_note": operator_note,
            "responsibility_record": dict(self.service.organization._responsibility(
                row["project_id"], row["responsibility_id"])),
            "directive": "execute the assigned responsibility and return exactly one typed engineering action",
        }, sort_keys=True, separators=(",", ":"))
        return await self._claim_and_dispatch(
            binding, adapter, project_id=row["project_id"],
            origin_id=origin_id or row["responsibility_id"],
            origin_revision=row["revision"] if origin_revision is None else origin_revision,
            instruction=instruction, responsibility_id=row["responsibility_id"],
            expected_revision=row["revision"],
        )

    def _retry_target(self, failed):
            activation_id = failed.activation_id
            reconciled = self.service.store.connection.execute(
                "SELECT 1 FROM v2_activation_reconciliations WHERE activation_id = ? "
                "AND status = 'applied' LIMIT 1", (activation_id,)
            ).fetchone() is not None
            rejected_action = None
            if self.actions is not None:
                rejected_action = self.actions._receipt(f"{activation_id}:0")
            retryable_completed = failed.status == STATUS_COMPLETED and rejected_action is not None \
                and rejected_action["status"] == "rejected"
            if failed.status != STATUS_FAILED and not (failed.status == STATUS_STOPPED and reconciled) \
                    and not retryable_completed:
                raise ActivationConflict("only a terminal failed, rejected, or reconciled execution may be retried")
            if failed.role not in {"chief_engineer", "engineering_manager", "worker"} or not failed.responsibility_id:
                raise ActivationConflict("only failed bound engineering turns may be retried")
            if rejected_action is not None and rejected_action["status"] != "rejected":
                raise ActivationConflict("an engineering action receipt exists; inspect it instead of retrying")
            row = self.service.store.connection.execute(
                "SELECT responsibility_id, project_id, owner_id, owner_role, revision, task_id, state "
                "FROM engineering_responsibilities WHERE project_id = ? AND responsibility_id = ?",
                (failed.project_id, failed.responsibility_id),
            ).fetchone()
            if row is None or row["owner_id"] != failed.principal_id or row["owner_role"] != failed.role \
                    or row["revision"] != failed.expected_responsibility_revision \
                    or row["state"] not in {"assigned", "acknowledged"}:
                raise ActivationConflict("failed execution responsibility is no longer retryable")
            project = self.service.organization._project(failed.project_id)
            if (project.metadata.get("execution_suspended") or not project.metadata.get(ACTIVATION_OPT_IN_KEY)
                    or project.metadata.get("unregistered") or not self.lease.owns()):
                raise ActivationConflict("execution is not enabled for this project and runtime")
            if self.service.store.connection.execute(
                "SELECT 1 FROM v2_activations WHERE project_id=? AND responsibility_id=? "
                "AND expected_responsibility_revision=? AND (status IN ('claimed','sending','ambiguous') "
                "OR substr(origin_id,1,6)='retry:') LIMIT 1",
                (failed.project_id, failed.responsibility_id, row["revision"]),
            ).fetchone():
                raise ActivationConflict("an execution is outstanding or the one operator retry for this revision was used")
            latest = self.service.store.connection.execute(
                "SELECT activation_id FROM v2_activations WHERE project_id=? AND responsibility_id=? "
                "AND expected_responsibility_revision=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (failed.project_id, failed.responsibility_id, row["revision"]),
            ).fetchone()
            if latest[0] != activation_id:
                raise ActivationConflict("only the latest execution of the current revision may be retried")
            return row, self._binding(failed.principal_id, failed.role)

    def recovery_options(self, activation):
        secure = getattr(self.service, "secure_execution", None)
        options = []
        checkpoint = "not_observed"
        if secure and activation.role == "worker" and activation.session_id and activation.responsibility_id:
            try:
                identity, journal, _ = secure.assignment(activation.activation_id)
                if identity == activation.session_id:
                    if (journal / "checkpoint.json").is_file():
                        checkpoint = "recorded"
                    elif any((journal / name).is_file() for name in ("failure.json", "action.json")):
                        checkpoint = "export_may_be_available"
            except (OSError, ValueError, IntegrationPrecheckError):
                pass
        if secure and activation.role == "worker" and activation.status == STATUS_AMBIGUOUS:
            options.append("reconcile")
        if activation.status in {STATUS_CLAIMED, STATUS_SENDING}:
            options.append("stop")
        try:
            row, (_, adapter) = self._retry_target(activation)
        except ActivationConflict as exc:
            return {"actions": options, "checkpoint": checkpoint, "retry_unavailable": str(exc)}
        options.append("retry")
        if adapter is None and secure and secure.roles and row["state"] == "acknowledged":
            options.append("supplement")
        if adapter is None and row["state"] == "acknowledged" and checkpoint != "not_observed":
            options.append("checkpoint")
        return {"actions": options, "checkpoint": checkpoint}

    async def retry_failed_activation(self, principal: EngineeringPrincipal, activation_id: str, *, operator_note="",
                                       recover_checkpoint=False, request_id=None) -> Activation:
        """Retry one failed or operator-reconciled turn without replaying an action."""
        failed = self.ledger.get_activation(activation_id)
        self._authorize(principal, roles=frozenset({"product_owner", "runtime_service"}), project_id=failed.project_id)
        async with self._dispatch_lock:
            retry_origin = f"retry:{failed.activation_id}"
            existing = self.ledger.find_by_origin(failed.project_id, _ROLE_SLOT.get(failed.role, ""), retry_origin, 0)
            authorization = {"actor": principal.principal_id, "request_id": request_id,
                             "responsibility_id": failed.responsibility_id,
                             "revision": failed.expected_responsibility_revision,
                             "operator_note": operator_note, "recover_checkpoint": recover_checkpoint}
            if existing:
                audited = self.service.store.connection.execute(
                    "SELECT payload FROM events WHERE project_id=? AND kind='v2.activation.retry_authorized' "
                    "AND entity_id=? ORDER BY id DESC LIMIT 1", (failed.project_id, activation_id),
                ).fetchone()
                if audited and json.loads(audited[0]) == authorization:
                    return existing
                raise ActivationConflict("a retry was already authorized for this execution")
            row, (bound, adapter) = self._retry_target(failed)
            if recover_checkpoint and (failed.role != "worker" or adapter is not None or row["state"] != "acknowledged"):
                raise ActivationConflict("checkpoint recovery requires a confined acknowledged Worker assignment")
            if operator_note and (row["state"] != "acknowledged" or adapter is not None
                                  or not getattr(getattr(self.service, "secure_execution", None), "roles", None)):
                raise ActivationConflict("operator notes require an acknowledged assignment and a confined role binding")
            self.service.store.append_event(kind="v2.activation.retry_authorized", entity_type="activation",
                entity_id=activation_id, project_id=failed.project_id, payload=authorization)
            if failed.role == "worker" and adapter is None:
                return await self._dispatch_secure_worker(
                    row, self.service.organization._principals[failed.principal_id],
                    origin_id=retry_origin, origin_revision=0, operator_note=operator_note,
                    checkpoint_origin=failed if recover_checkpoint else None,
                )
            return await self._dispatch_responsibility(
                row, self.service.organization._principals[failed.principal_id], (bound, adapter),
                origin_id=retry_origin, origin_revision=0, operator_note=operator_note,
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
                secure = getattr(self.service, 'secure_execution', None)
                if secure is not None and activation.status == STATUS_SENDING:
                    self.ledger.mark_ambiguous(activation.activation_id,
                        outcome='interrupted isolated execution; inspect durable artifact before retrying')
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
        turns = tuple(self._isolated_turns)
        if turns:
            secure = self.service.secure_execution
            active = [item.session_id for item in self.ledger.list_activations(status=STATUS_SENDING, limit=500)
                      if item.session_id and item.lease_generation == self.lease.generation
                      and item.endpoint_key.startswith('systemd-s1-opencode-')]
            await asyncio.gather(*(asyncio.to_thread(secure.cancel, 'worker', identity) for identity in active))
            await asyncio.gather(*turns, return_exceptions=True)
        for _, adapter in self._bindings.values():
            await adapter.shutdown()
