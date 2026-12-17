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
from typing import Any

from . import organization as org
from .organization_activation import SLOT_KIND_CHIEF_TURN
from .runtime.identity import EngineeringPrincipal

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
        live = getattr(self.service, "live", None)
        if live is not None and recipient_id not in getattr(live, "_bindings", {}):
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

    async def _schedule_chief_continuation(self, event) -> None:
        continuation = self._chief_continuation(event)
        if continuation is None:
            return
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
            # A failed continuation is observable in the activation ledger; do
            # not retry it here or turn an invalid action into an inference loop.
            logger.exception("chief continuation could not be dispatched")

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
                    await self._schedule_chief_continuation(event)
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
