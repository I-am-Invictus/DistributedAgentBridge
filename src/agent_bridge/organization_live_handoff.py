"""Deterministic handoffs between durable V2 engineering responsibilities.

This module consumes the existing append-only event log.  It does not make
lifecycle decisions and never calls an inference endpoint.  A consumer cursor
and the existing communication request idempotency key make replay safe across
process restarts and failures between communication creation and cursor ack.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import replace
from typing import Any

from . import organization as org
from .runtime.identity import EngineeringPrincipal
from .organization import OrganizationConflict
from .verified_git import IntegrationPrecheckError, VerifiedGit

logger = logging.getLogger(__name__)

CONSUMER = "v2.engineering_handoffs"
MAX_EVENTS = 200
MAX_MESSAGE_CHARS = 4000


class EngineeringHandoffCoordinator:
    """Project durable lifecycle effects into communications and activation wakeups."""

    def __init__(self, service: Any) -> None:
        self.service = service
        self.store = service.store
        self.organization = service.organization
        self._lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._pending = False

    @staticmethod
    def _principal(principals: dict[str, EngineeringPrincipal], principal_id: str) -> EngineeringPrincipal | None:
        principal = principals.get(principal_id)
        return principal if isinstance(principal, EngineeringPrincipal) else None

    def _communication_for_assignment(self, event) -> None:
        payload = event.payload
        recipient_id = payload.get("owner_id")
        sender_id = payload.get("actor")
        if not isinstance(recipient_id, str) or not isinstance(sender_id, str):
            return
        sender = self._principal(self.organization._principals, sender_id)
        recipient = self._principal(self.organization._principals, recipient_id)
        if sender is None or recipient is None:
            return
        # An assignment communication is actionable only when the runtime has
        # an operator-configured execution binding for its recipient.  This
        # also leaves unconfigured principals visibly assigned rather than
        # manufacturing an outbox message that cannot be delivered.
        project = self.organization._project(event.project_id)
        live = getattr(self.service, "live", None)
        if (live is not None and not (live.has_binding(recipient_id) if hasattr(live, 'has_binding')
                                      else recipient_id in getattr(live, '_bindings', {}))
                and (recipient.role != "product_owner" or not project.metadata.get("autonomous_integration"))):
            return
        if recipient.projects and event.project_id not in recipient.projects:
            return
        # The message is a bounded rendering of committed event fields, not a
        # generated progress report or an inferred conversation.
        content = json.dumps({
            "event": event.kind,
            "responsibility_id": event.entity_id,
            "milestone_id": payload.get("milestone_id"),
            "task_id": payload.get("task_id"),
            "responsibility_revision": payload.get("revision"),
        }, sort_keys=True, separators=(",", ":"))
        content = content[:MAX_MESSAGE_CHARS]
        request_id = f"handoff:{event.id}"
        responsibility = self.store.connection.execute(
            "SELECT 1 FROM engineering_responsibilities WHERE project_id = ? AND responsibility_id = ?",
            (event.project_id, event.entity_id),
        ).fetchone()
        milestone_id = payload.get("milestone_id")
        if not isinstance(milestone_id, str) or self.store.connection.execute(
                "SELECT 1 FROM milestones WHERE project_id = ? AND milestone_id = ?",
                (event.project_id, milestone_id)).fetchone() is None:
            milestone_id = None
        task_id = payload.get("task_id")
        if not isinstance(task_id, str) or self.store.connection.execute(
                "SELECT 1 FROM tasks WHERE project_id = ? AND task_id = ?",
                (event.project_id, task_id)).fetchone() is None:
            task_id = None
        params = org.SendCommunication(
            project_id=event.project_id,
            request_id=request_id,
            recipient_id=recipient_id,
            communication_type="engineering_handoff",
            content=content,
            related_event_id=event.id,
            idempotency_key=f"{CONSUMER}:{event.id}",
            milestone_id=milestone_id,
            task_id=task_id,
            responsibility_id=event.entity_id if responsibility else None,
        )
        self.organization.send_communication(sender, params)

    def _send_event_communication(self, event, recipient_id: str | None, communication_type: str,
                                  *, task_id: str | None = None, evidence_id: str | None = None) -> None:
        sender_id = event.payload.get("actor")
        if not isinstance(sender_id, str) or not isinstance(recipient_id, str) or sender_id == recipient_id:
            return
        sender = self._principal(self.organization._principals, sender_id)
        recipient = self._principal(self.organization._principals, recipient_id)
        if sender is None or recipient is None or event.project_id not in recipient.projects:
            return
        project = self.organization._project(event.project_id)
        live = getattr(self.service, "live", None)
        if (live is not None and not (live.has_binding(recipient_id) if hasattr(live, 'has_binding')
                                      else recipient_id in getattr(live, '_bindings', {}))
                and (recipient.role != "product_owner" or not project.metadata.get("autonomous_integration"))):
            return
        content = json.dumps({
            "event": event.kind, "event_id": event.id, "entity_id": event.entity_id,
            "payload": event.payload,
        }, sort_keys=True, separators=(",", ":"))[:MAX_MESSAGE_CHARS]
        milestone_id = event.payload.get("milestone_id")
        if not isinstance(milestone_id, str) or self.store.connection.execute(
                "SELECT 1 FROM milestones WHERE project_id = ? AND milestone_id = ?",
                (event.project_id, milestone_id)).fetchone() is None:
            milestone_id = None
        if task_id is not None and self.store.connection.execute(
                "SELECT 1 FROM tasks WHERE project_id = ? AND task_id = ?", (event.project_id, task_id)
        ).fetchone() is None:
            task_id = None
        self.organization.send_communication(sender, org.SendCommunication(
            project_id=event.project_id, request_id=f"communication:{event.id}",
            recipient_id=recipient_id, communication_type=communication_type,
            content=content, related_event_id=event.id,
            idempotency_key=f"{CONSUMER}:communication:{event.id}",
            milestone_id=milestone_id, task_id=task_id, evidence_id=evidence_id,
        ))

    def _decision_recipient(self, event) -> tuple[str | None, str | None, str | None]:
        """Resolve recipients only from committed submission/package state."""
        payload = event.payload
        if event.kind == "v2.deliverable.submitted":
            row = self.store.connection.execute(
                "SELECT task_id, worker_id FROM deliverable_submissions WHERE submission_id = ?",
                (event.entity_id,),
            ).fetchone()
            if row is None:
                return None, None, None
            manager = self.store.connection.execute(
                "SELECT owner_id, milestone_id FROM engineering_responsibilities "
                "WHERE milestone_id = (SELECT milestone_id FROM tasks WHERE task_id = ?) "
                "AND kind = 'planning' AND state = 'completed' ORDER BY created_at LIMIT 1",
                (row[0],),
            ).fetchone()
            return (manager[0] if manager else None, row[0], "worker_submission")
        if event.kind == "v2.deliverable.reviewed":
            row = self.store.connection.execute(
                "SELECT s.worker_id, s.task_id FROM deliverable_submissions s WHERE s.submission_id = ?",
                (event.entity_id,),
            ).fetchone()
            return (row[0], row[1], "manager_review") if row else (None, None, None)
        if event.kind == "v2.package.reviewed":
            if payload.get("verdict") == "correct":
                row = self.store.connection.execute(
                    "SELECT owner_id FROM engineering_responsibilities WHERE package_id = ? "
                    "AND owner_role = 'engineering_manager' ORDER BY updated_at DESC LIMIT 1",
                    (payload.get("package_id"),),
                ).fetchone()
                return (row[0] if row else None, None, "chief_correction")
            po = sorted(p.principal_id for p in self.organization._principals.values()
                        if p.role == "product_owner" and event.project_id in p.projects)
            return (po[0] if po else None, None, "chief_approval")
        if event.kind in {"v2.integration.merged", "v2.milestone.verified"}:
            po = sorted(p.principal_id for p in self.organization._principals.values()
                        if p.role == "product_owner" and event.project_id in p.projects)
            return (po[0] if po else None, None,
                    "verified_integration" if event.kind.endswith("merged") else "verification")
        return None, None, None

    def _decision_communication(self, event) -> None:
        recipient, task_id, communication_type = self._decision_recipient(event)
        if recipient and communication_type:
            self._send_event_communication(event, recipient, communication_type, task_id=task_id)

    def _chief_continuation(self, event) -> tuple[EngineeringPrincipal, str, str] | None:
        """Return one explicit next-turn prompt for the Chief action sequence."""
        if event.kind != "v2.action.processed" or event.payload.get("status") != "applied":
            return None
        action_id = event.payload.get("action_id")
        if not isinstance(action_id, str):
            return None
        receipt = self.store.connection.execute(
            "SELECT principal_id, role, action_kind, result FROM v2_action_receipts WHERE action_id = ?",
            (action_id,),
        ).fetchone()
        if receipt is None or receipt[1] != "chief_engineer" or receipt[3] is None:
            return None
        try:
            result = json.loads(receipt[3])
            milestone = result.get("milestone") or {}
        except (TypeError, ValueError):
            return None
        status = milestone.get("status")
        if status == "planned":
            target = "ready"
        elif status == "ready":
            target = "planning"
        else:
            return None
        milestone_id = milestone.get("milestone_id")
        revision = milestone.get("revision")
        principal = self._principal(self.organization._principals, receipt[0])
        if principal is None or not isinstance(milestone_id, str) or not isinstance(revision, int):
            return None
        prompt = json.dumps({
            "milestone_id": milestone_id,
            "expected_revision": revision,
            "current_status": status,
            "directive": f"Explicitly authorize the milestone transition to {target}; return one advance_milestone action, or do not advance.",
            "source_action_id": action_id,
            "action_protocol": {"one_action": True},
        }, sort_keys=True, separators=(",", ":"))
        return principal, f"{action_id}:{target}", prompt

    def _action_continuation(self, event) -> tuple[EngineeringPrincipal, str, str, str | None, int | None] | None:
        if event.kind != "v2.action.processed" or event.payload.get("status") != "applied":
            return None
        action_id = event.payload.get("action_id")
        if not isinstance(action_id, str):
            return None
        receipt = self.store.connection.execute(
            "SELECT principal_id, role, action_kind, result FROM v2_action_receipts WHERE action_id = ?",
            (action_id,),
        ).fetchone()
        if receipt is None or receipt[3] is None or receipt[2] != "acknowledge_responsibility":
            return None
        try:
            result = json.loads(receipt[3])
        except (TypeError, ValueError):
            return None
        mapping = {
            ("engineering_manager", "planning"): "start_execution",
            ("engineering_manager", "review"): "review_deliverable",
            ("engineering_manager", "consolidation"): "consolidate_deliverables",
            ("worker", "work"): "submit_deliverable",
            ("chief_engineer", "consolidation"): "review_consolidation",
        }
        if result.get("state") != "acknowledged":
            return None
        kind = mapping.get((receipt[1], result.get("kind")))
        if kind is None:
            return None
        principal = self._principal(self.organization._principals, receipt[0])
        if principal is None:
            return None
        responsibility_id = result.get("responsibility_id")
        revision = result.get("revision")
        if not isinstance(responsibility_id, str) or not isinstance(revision, int):
            return None
        context = self.organization.role_context(
            principal, org.ContextQuery(project_id=event.project_id, responsibility_id=responsibility_id),
        )
        if hasattr(context, "model_dump"):
            context = context.model_dump(mode="json")
        instruction = json.dumps({
            "responsibility": context, "responsibility_record": result,
            "source_action_id": action_id,
            "directive": f"continue this exact responsibility with one {kind} action",
            "permitted_action": kind, "action_protocol": {"one_action": True},
        }, sort_keys=True, separators=(",", ":"))
        return principal, f"{action_id}:{kind}", instruction, responsibility_id, revision

    async def _schedule_chief_continuation(self, event) -> bool:
        continuation = self._chief_continuation(event)
        if continuation is None:
            return True
        principal, origin_id, instruction = continuation
        try:
            await self.service.live._claim_and_dispatch(
                *self.service.live._binding(principal.principal_id, principal.role),
                project_id=event.project_id,
                origin_id=origin_id,
                origin_revision=0,
                instruction=instruction,
            )
        except Exception:
            logger.exception("chief continuation could not be dispatched")
            return False
        return True

    async def _schedule_action_continuation(self, event) -> bool:
        continuation = self._action_continuation(event)
        if continuation is None:
            return True
        principal, origin_id, instruction, responsibility_id, revision = continuation
        secure = getattr(self.service, 'secure_execution', None)
        if secure is not None and (principal.role == 'worker' or principal.principal_id in secure.roles):
            # Isolated turns are scheduled from the current responsibility revision.
            return True
        try:
            binding, adapter = self.service.live._binding(principal.principal_id, principal.role)
            if principal.role == "worker":
                worktree = self.service.live._assignment_worktrees.get(responsibility_id)
                if worktree is None:
                    raise OrganizationConflict("worker continuation has no durable assignment worktree")
                binding = replace(binding, working_directory=worktree.path)
            await self.service.live._claim_and_dispatch(
                binding, adapter,
                project_id=event.project_id, origin_id=origin_id, origin_revision=0,
                instruction=instruction, responsibility_id=responsibility_id,
                expected_revision=revision,
            )
        except Exception:
            logger.exception("responsibility continuation could not be dispatched")
            return False
        return True

    async def _auto_deliver(self, project_id: str, package_id: str, package_revision: int,
                            decision_id: str, milestone_id: str, chief_id: str, *, recovering=False) -> None:
        project = self.organization._project(project_id)
        if not project.metadata.get("autonomous_integration"):
            return
        chief = self._principal(self.organization._principals, chief_id)
        if chief is None or chief.role != "chief_engineer":
            raise OrganizationConflict("approved package has no authorized Chief principal")
        if not self.service.live.lease.owns():
            raise OrganizationConflict("runtime lease is not owned for automatic delivery")
        package = self.organization._package(project_id, package_id, package_revision)
        milestone_id = package.milestone_id
        milestone = self.organization._milestone(project_id, milestone_id)
        if milestone.status != "verification":
            return
        if project.metadata.get("execution_suspended"):
            raise OrganizationConflict("project execution is suspended")
        target_ref = project.metadata.get("integration_target_branch")
        command = project.metadata.get("verification_command")
        if not isinstance(target_ref, str) or not isinstance(command, str):
            raise OrganizationConflict("automatic delivery is not configured")
        git = VerifiedGit(project.repo_path)
        if recovering and self.store.connection.execute(
            "SELECT 1 FROM v2_integration_intents v JOIN integrations i USING(integration_id) "
            "WHERE v.project_id=? AND v.package_decision_id=? "
            "AND i.status NOT IN ('merged','verification_failed','v2_requested') LIMIT 1",
            (project_id, decision_id),
        ).fetchone():
            raise OrganizationConflict("package includes an integration that requires Chief reconciliation")
        pending = []
        for submission_id in sorted(package.submission_ids):
            row = self.store.connection.execute(
                "SELECT s.*, t.task_id FROM deliverable_submissions s JOIN tasks t USING(task_id) "
                "WHERE s.submission_id = ? AND t.project_id = ?", (submission_id, project_id),
            ).fetchone()
            if row is None:
                raise OrganizationConflict("approved package references a missing submission")
            intent = self.store.connection.execute(
                "SELECT v.integration_id, i.status FROM v2_integration_intents v "
                "JOIN integrations i USING(integration_id) WHERE v.project_id = ? AND v.submission_id = ?",
                (project_id, submission_id),
            ).fetchone()
            if intent is None:
                target_tip = git.ref(target_ref)
                if not target_tip:
                    raise OrganizationConflict("automatic delivery target has no tip")
                result = self.organization.request_integration(chief, org.RequestIntegration(
                    project_id=project_id, request_id=f"r5b:integration:{decision_id}:{submission_id}",
                    milestone_id=milestone_id, expected_revision=milestone.revision,
                    package_id=package_id, package_revision=package_revision,
                    package_decision_id=decision_id, submission_id=submission_id,
                    target_tip=target_tip, source_base=row["git_base"],
                ))
                integration_id = result["integration"]["integration_id"]
                status = result["integration"]["status"]
            else:
                integration_id, status = intent[0], intent[1]
            if status == "merged":
                continue
            if status == "verification_failed" and recovering:
                recovered = self.organization.retry_failed_integration(
                    chief, project_id, integration_id
                )
                status = recovered.integration.status
            if status != "v2_requested":
                raise OrganizationConflict(f"automatic integration is blocked in state {status}")
            pending.append(integration_id)
        # Request the complete approved set before running any one intent. The
        # integration executor then stages and verifies the package, not an
        # independently incomplete worker checkout.
        for integration_id in pending[:1]:
            result = await asyncio.to_thread(
                self.organization.run_integration, chief,
                org.RunIntegration(project_id=project_id, integration_id=integration_id),
                ownership_guard=self.service.live.lease.owns,
            )
            integration = result.integration if hasattr(result, "integration") else result["integration"]
            integration_status = integration.status if hasattr(integration, "status") else integration["status"]
            if integration_status != "merged":
                raise OrganizationConflict(f"automatic integration did not produce verified landing: {integration_status}")
        if not self.service.live.lease.owns():
            raise OrganizationConflict("runtime lease was lost before automatic verification")
        target_tip = git.ref(target_ref)
        if not target_tip:
            raise OrganizationConflict("delivery target disappeared before verification")
        owners = sorted(p.principal_id for p in self.organization._principals.values()
                        if p.role == "product_owner" and project_id in p.projects)
        if not owners:
            raise OrganizationConflict("automatic verification has no Product Owner")
        checks = [{"requirement": requirement, "source": "runtime", "status": "passed",
                   "revision": target_tip, "command": command}
                  for requirement in milestone.verification_requirements]
        await asyncio.to_thread(
            self.organization.verify_milestone, chief,
            org.VerifyMilestone(
                project_id=project_id, request_id=f"r5b:verify:{decision_id}",
                milestone_id=milestone_id, expected_revision=milestone.revision,
                package_id=package_id, package_revision=package_revision,
                package_decision_id=decision_id, product_owner_id=owners[0], checks=checks,
            ),
        )

    async def _deliver_event(self, event, *, recovering=False):
        payload = event.payload
        pid, decision = event.project_id, payload["decision_id"]
        package_id = payload["package_id"] if recovering else event.entity_id
        mid = self.organization._package(pid, package_id, payload["package_revision"]).milestone_id
        chief = payload["chief_id"] if recovering else payload["actor"]
        project = self.organization._project(pid)
        milestone = self.organization._milestone(pid, mid)
        if not project.metadata.get("autonomous_integration") or milestone.status != "verification":
            return
        if recovering and milestone.revision != payload["milestone_revision"]:
            return
        if self.store.connection.execute(
            "SELECT 1 FROM events WHERE project_id=? AND entity_id=? AND kind='v2.delivery.failed' "
            "AND json_extract(payload, '$.source_event_id')=? LIMIT 1", (pid, mid, event.id),
        ).fetchone():
            return
        try:
            if recovering:
                if self.store.connection.execute(
                    "SELECT 1 FROM events WHERE project_id=? AND entity_id=? AND kind='v2.delivery.retry_started' "
                    "AND json_extract(payload, '$.source_event_id')=? LIMIT 1", (pid, mid, event.id),
                ).fetchone():
                    raise OrganizationConflict("delivery recovery was interrupted; Chief inspection is required before any further attempt")
                self.store.append_event(kind="v2.delivery.retry_started", entity_type="milestone", entity_id=mid,
                                        project_id=pid, payload={"source_event_id": event.id})
            await self._auto_deliver(pid, package_id, payload["package_revision"], decision, mid, chief, recovering=recovering)
        except (OrganizationConflict, IntegrationPrecheckError) as exc:
            states = {row[0] for row in self.store.connection.execute(
                "SELECT i.status FROM v2_integration_intents v JOIN integrations i USING(integration_id) "
                "WHERE v.project_id=? AND v.package_decision_id=?", (pid, decision),
            )}
            retryable = not recovering and bool(states) and states <= {"merged", "verification_failed", "v2_requested"}
            retryable = retryable and ("verification_failed" in states or states == {"merged"})
            self.store.append_event(kind="v2.delivery.failed", entity_type="milestone", entity_id=mid, project_id=pid,
                payload={"source_event_id": event.id, "milestone_id": mid, "milestone_revision": milestone.revision,
                         "package_id": package_id, "package_revision": payload["package_revision"],
                         "decision_id": decision, "chief_id": chief, "retryable": retryable, "reason": str(exc)[:500]})

    async def reconcile(self) -> int:
        """Process committed events once, replaying safely after interruption."""
        async with self._lock:
            cursor = self.store.get_consumer_cursor(CONSUMER)
            events = self.store.list_events(since_cursor=cursor, limit=MAX_EVENTS)
            processed = 0
            for event in events:
                if event.project_id is not None:
                    if event.kind == "v2.responsibility.assigned":
                        try:
                            self._communication_for_assignment(event)
                        except Exception:
                            logger.exception("handoff communication failed for event %s", event.id)
                            break
                    if event.kind in {"v2.deliverable.submitted", "v2.deliverable.reviewed",
                                      "v2.package.reviewed", "v2.integration.merged", "v2.milestone.verified"}:
                        self._decision_communication(event)
                    if not await self._schedule_chief_continuation(event):
                        break
                    if not await self._schedule_action_continuation(event):
                        break
                    if event.kind == "v2.package.reviewed" and event.payload.get("verdict") == "approve":
                        await self._deliver_event(event)
                    elif event.kind == "v2.delivery.retry_requested":
                        await self._deliver_event(event, recovering=True)
                self.store.set_consumer_cursor(CONSUMER, event.id)
                processed += 1
            return processed

    def wakeup(self) -> None:
        """Schedule one coalesced reconciliation without blocking a commit."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._task is not None and not self._task.done():
            self._pending = True
            return
        self._task = loop.create_task(self._run_wakeup())

    async def _run_wakeup(self) -> None:
        try:
            await self.reconcile()
        except Exception:
            logger.exception("deterministic handoff reconciliation is blocked")
        finally:
            self._task = None
            if self._pending:
                self._pending = False
                self.wakeup()

    async def shutdown(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None


__all__ = ["CONSUMER", "EngineeringHandoffCoordinator"]
