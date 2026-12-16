"""The manager dispatcher (Phase 4D; Phase 4A §8.3, §9.3).

The dispatcher is the runtime's half of the event-driven manager loop. It is
fully deterministic — it never performs inference itself; the only LLM step is
the single :meth:`ManagerAdapter.invoke` per batch. Responsibilities:

1. **Watch** un-acked, decision-relevant events since each project's cursor
   (per-project consumer rows in ``manager_state``).
2. **Gate** on orchestration mode: only projects registered ``hierarchical``
   are managed (Phase 4A §13.3); direct-mode projects are never touched.
3. **Debounce**: optionally wait a quiet window so a burst of completions
   collapses into one invocation (§9.3).
4. **Render** a bounded :class:`ManagerPacket` for one project.
5. **Invoke** the manager adapter (stateless-per-batch, §9.2).
6. **Persist the decision before acking** (§9.3), keyed by a deterministic
   ``batch_id`` so a redelivered batch is idempotent (§8.4).
7. **Apply** the decision to the task layer and submit any requested tasks.
8. **Ack** the cursor, emit ``manager.*`` events, and update cost-first
   metrics.

The manager is never active between batches: the dispatcher holds no session
and the adapter owns the (per-batch) session lifecycle.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from ..models import EventRecord, TaskState, utc_now
from ..taskstore import TaskStore
from ..tasks import TaskManager
from .adapter import ManagerAdapter
from .decisions import AppliedDecision, DecisionApplier
from .metrics import MetricsStore
from .models import (
    EscalationItem,
    ManagerDecision,
    ManagerPacket,
    ReviewItem,
    TaskDelta,
)
from .packet import DEFAULT_PACKET_BUDGET_BYTES, render_manager_packet
from .store import ManagerStore

logger = logging.getLogger(__name__)

#: Decision-relevant event kinds that trigger a manager invocation by default
#: (Phase 4A §8.3). These are all task-layer or escalation events, which carry
#: ``project_id`` directly. Job outcomes are *not* default triggers: the task
#: layer deterministically translates every terminal job outcome into a task
#: event (a completed job -> ``task.review_requested``; an exhausted budget ->
#: ``task.failed_attempts``), so driving on task events avoids redundant
#: invocations (cost-first). Job-level kinds remain configurable for
#: deployments that want them; the dispatcher resolves a job event's project
#: via job -> task -> project when it does.
DEFAULT_MANAGER_EVENT_KINDS: tuple[str, ...] = (
    "task.review_requested",
    "task.integration_pending",
    "task.failed_attempts",
    "task.blocked",
    "task.escalated",
    "escalation.created",
    "deadline.exceeded",
)

#: Orchestration mode value that engages the manager (Phase 4A §13.3).
HIERARCHICAL_MODE = "hierarchical"


@dataclass
class BatchOutcome:
    """Result of one :meth:`ManagerDispatcher.poll_once` call."""

    invoked: bool = False
    project_id: Optional[str] = None
    batch_id: Optional[str] = None
    #: True when the batch was a redelivery whose decision already existed.
    redelivered: bool = False
    #: True when events were consumed (cursor acked) without any invocation —
    #: e.g. only non-qualifying events, or no hierarchical project.
    consumed_without_invocation: bool = False
    decision: Optional[ManagerDecision] = None
    applied: Optional[AppliedDecision] = None
    cursor_start: int = 0
    cursor_end: int = 0
    event_count: int = 0
    qualifying_count: int = 0
    error: Optional[str] = None


class ManagerDispatcher:
    """Drives the event-driven engineering-manager loop for one database."""

    def __init__(
        self,
        *,
        job_store,
        task_store: TaskStore,
        task_manager: TaskManager,
        manager_store: ManagerStore,
        metrics: MetricsStore,
        applier: DecisionApplier,
        adapter: ManagerAdapter,
        manager_kinds: tuple[str, ...] = DEFAULT_MANAGER_EVENT_KINDS,
        debounce_seconds: float = 0.0,
        packet_budget_bytes: int = DEFAULT_PACKET_BUDGET_BYTES,
        batch_event_limit: int = 200,
        consumer_prefix: str = "manager",
        submit_task: Optional[Callable[[str, Optional[str]], Awaitable[None]]] = None,
        available_workers: Optional[Callable[[], list[str]]] = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._job_store = job_store
        self._task_store = task_store
        self._task_manager = task_manager
        self._manager_store = manager_store
        self._metrics = metrics
        self._applier = applier
        self._adapter = adapter
        self._manager_kinds = tuple(manager_kinds)
        self._debounce_seconds = float(debounce_seconds)
        self._packet_budget = int(packet_budget_bytes)
        self._batch_event_limit = int(batch_event_limit)
        self._consumer_prefix = consumer_prefix
        self._submit_task = submit_task
        self._available_workers = available_workers
        self._sleep = sleep
        self._monotonic = monotonic
        self._job_project_cache: dict[str, Optional[str]] = {}

    # ------------------------------------------------------------- cursors

    def _consumer(self, project_id: str) -> str:
        return f"{self._consumer_prefix}:{project_id}"

    def get_cursor(self, project_id: str) -> int:
        return self._job_store.get_consumer_cursor(self._consumer(project_id))

    def set_cursor(self, project_id: str, cursor: int) -> None:
        self._job_store.set_consumer_cursor(self._consumer(project_id), cursor)

    # ------------------------------------------------------ project gating

    def hierarchical_projects(self) -> list[str]:
        """Ids of projects registered in hierarchical orchestration mode."""
        ids: list[str] = []
        for project in self._task_store.list_projects():
            mode = (project.metadata or {}).get("orchestration_mode")
            if mode == HIERARCHICAL_MODE and not (project.metadata or {}).get("execution_suspended"):
                ids.append(project.project_id)
        return sorted(ids)

    def _event_belongs_to(self, event: EventRecord, project_id: str) -> bool:
        if event.project_id == project_id:
            return True
        # Job events carry no project_id; resolve via job -> task -> project.
        if event.entity_type == "job":
            if event.entity_id in self._job_project_cache:
                return self._job_project_cache[event.entity_id] == project_id
            resolved = self._resolve_job_project(event.entity_id)
            self._job_project_cache[event.entity_id] = resolved
            return resolved == project_id
        return False

    def _resolve_job_project(self, job_id: str) -> Optional[str]:
        try:
            job = self._job_store.get_job(job_id)
        except Exception:
            return None
        if job is None or not job.task_id:
            return None
        task = self._task_store.get_task(job.task_id)
        return task.project_id if task is not None else None

    # ------------------------------------------------------- packet building

    def _build_packet(
        self, project_id: str, events: list[EventRecord], batch_id: str
    ) -> ManagerPacket:
        qualifying = [e for e in events if self._is_qualifying(e, project_id)]
        cursor_start = events[0].id if events else 0
        cursor_end = events[-1].id if events else 0

        task_deltas: list[TaskDelta] = []
        seen_tasks: set[str] = set()
        for event in qualifying:
            if event.entity_type != "task":
                continue
            task = self._task_store.get_task(event.entity_id)
            payload = event.payload or {}
            transition = None
            if "from" in payload and "to" in payload:
                transition = f"{payload['from']}->{payload['to']}"
            task_deltas.append(
                TaskDelta(
                    task_id=event.entity_id,
                    state=payload.get("to") or (task.state.value if task else ""),
                    title=task.title if task else "",
                    transition=transition,
                    project_id=project_id,
                )
            )
            seen_tasks.add(event.entity_id)

        review_items = self._build_review_items(project_id)
        escalation_items = self._build_escalation_items(project_id)
        ready_tasks = [
            TaskDelta(
                task_id=t.task_id,
                state=t.state.value,
                title=t.title,
                project_id=project_id,
            )
            for t in self._task_store.list_tasks(
                project_id=project_id, state=TaskState.READY
            )
            if not self._task_store.is_v2_task(t.task_id)
        ]
        workers = self._available_workers() if self._available_workers else []

        return ManagerPacket(
            batch_id=batch_id,
            project_id=project_id,
            cursor_start=cursor_start,
            cursor_end=cursor_end,
            task_deltas=task_deltas,
            review_items=review_items,
            escalation_items=escalation_items,
            available_workers=list(workers),
            ready_tasks=ready_tasks,
        )

    def _is_qualifying(self, event: EventRecord, project_id: str) -> bool:
        return event.kind in self._manager_kinds and self._event_belongs_to(
            event, project_id
        )

    def _build_review_items(self, project_id: str) -> list[ReviewItem]:
        items: list[ReviewItem] = []
        for task in self._task_store.list_tasks(
            project_id=project_id, state=TaskState.AWAITING_REVIEW
        ):
            if self._task_store.is_v2_task(task.task_id):
                continue
            attempt = self._task_store.latest_attempt(task.task_id)
            job = None
            if attempt is not None and attempt.job_id:
                try:
                    job = self._job_store.get_job(attempt.job_id)
                except Exception:
                    job = None
            summary = ""
            files_changed: list[str] = []
            model_used = None
            tokens_in = tokens_out = tokens_reasoning = None
            if job is not None and job.result:
                summary = str(job.result.get("summary") or "")
                files_changed = list(job.result.get("files_changed") or [])
                model_used = job.result.get("model_used")
                tokens_in = job.result.get("input_tokens")
                tokens_out = job.result.get("output_tokens")
                tokens_reasoning = job.result.get("reasoning_tokens")
            items.append(
                ReviewItem(
                    task_id=task.task_id,
                    attempt_id=attempt.attempt_id if attempt else None,
                    job_id=attempt.job_id if attempt else None,
                    summary=summary[:600],
                    files_changed=files_changed,
                    error_class=job.error_class if job else None,
                    task_state=task.state.value,
                    model_used=model_used,
                    input_tokens=tokens_in,
                    output_tokens=tokens_out,
                    reasoning_tokens=tokens_reasoning,
                )
            )
        return items

    def _build_escalation_items(self, project_id: str) -> list[EscalationItem]:
        return [
            EscalationItem(
                escalation_id=record.escalation_id,
                task_id=record.task_id,
                severity=record.severity,
                occurrences=record.occurrences,
                detail=record.detail,
            )
            for record in self._manager_store.list_escalations(
                project_id=project_id, status="open"
            )
        ]

    # ---------------------------------------------------------- batch id

    @staticmethod
    def make_batch_id(project_id: str, cursor_start: int, cursor_end: int) -> str:
        """Deterministic batch id: a redelivered batch (same project, same
        event range) reproduces the same id, which is what makes decision
        replay idempotent (§8.4)."""
        raw = f"{project_id}:{cursor_start}:{cursor_end}"
        return f"batch-{hashlib.sha1(raw.encode('utf-8')).hexdigest()[:24]}"

    # ------------------------------------------------------------- polling

    async def poll_once(self, project_id: Optional[str] = None) -> BatchOutcome:
        """Process at most one manager batch. Returns the outcome.

        With ``project_id=None`` the dispatcher selects the hierarchical
        project whose oldest un-acked qualifying event is lowest (deterministic
        under concurrent multi-project load).

        Redelivery stability (§8.4): the batch's identity is derived from the
        *qualifying* event range, and the dispatcher's own ``manager.*`` output
        events are excluded from the batch inputs. A batch redelivered after a
        crash (cursor not yet acked) therefore reproduces the same ``batch_id``
        even though the dispatcher's earlier ``manager.*`` events now sit in the
        log — so its already-persisted decision is reused, never re-applied.
        """
        if project_id is None:
            project_id = self._select_project()
        if project_id is None:
            return BatchOutcome(consumed_without_invocation=True)
        project = self._task_store.get_project(project_id)
        if project is not None and (project.metadata or {}).get("execution_suspended"):
            cursor = self.get_cursor(project_id)
            fetched = self._job_store.list_events(since_cursor=cursor, limit=self._batch_event_limit)
            if fetched:
                self.set_cursor(project_id, fetched[-1].id)
            return BatchOutcome(project_id=project_id, consumed_without_invocation=True, cursor_end=fetched[-1].id if fetched else cursor, event_count=len(fetched))

        cursor = self.get_cursor(project_id)
        fetched = self._job_store.list_events(
            since_cursor=cursor, limit=self._batch_event_limit
        )
        if not fetched:
            return BatchOutcome(project_id=project_id)

        # The dispatcher's own output events are not batch inputs; excluding
        # them keeps the batch identity stable across redeliveries.
        events = [e for e in fetched if e.entity_type != "manager"]
        qualifying = [e for e in events if self._is_qualifying(e, project_id)]
        # Ack target: past everything fetched (including manager.* output and
        # non-qualifying events), so neither is rescanned.
        ack_cursor = fetched[-1].id

        if not qualifying:
            # Consume the events without any inference (cost-first): they were
            # reviewed deterministically and need no decision.
            self.set_cursor(project_id, ack_cursor)
            return BatchOutcome(
                project_id=project_id,
                consumed_without_invocation=True,
                cursor_end=ack_cursor,
                event_count=len(fetched),
                qualifying_count=0,
            )

        if self._debounce_seconds > 0:
            await self._sleep(self._debounce_seconds)
            # Re-read so events that arrived during the quiet window join the
            # same batch (a burst collapses into one invocation).
            fetched = self._job_store.list_events(
                since_cursor=cursor, limit=self._batch_event_limit
            )
            events = [e for e in fetched if e.entity_type != "manager"]
            qualifying = [e for e in events if self._is_qualifying(e, project_id)]
            ack_cursor = fetched[-1].id if fetched else ack_cursor

        # Batch identity = the qualifying event range (stable across redelivery).
        cursor_start = qualifying[0].id
        cursor_end = qualifying[-1].id
        batch_id = self.make_batch_id(project_id, cursor_start, cursor_end)

        # Idempotency: a decision already exists for this batch -> redelivery.
        existing = self._manager_store.get_decision_by_batch(batch_id)
        if existing is not None:
            self._manager_store.mark_batch_acked(batch_id)
            self.set_cursor(project_id, ack_cursor)
            self._metrics.increment("manager.batches_redelivered")
            return BatchOutcome(
                project_id=project_id,
                batch_id=batch_id,
                redelivered=True,
                cursor_start=cursor_start,
                cursor_end=cursor_end,
                event_count=len(fetched),
                qualifying_count=len(qualifying),
            )

        if not self._adapter.is_available():
            # Leave the batch un-acked; it will be redelivered once the manager
            # is reachable (§8.4). Do not consume the cursor.
            return BatchOutcome(
                project_id=project_id,
                batch_id=batch_id,
                cursor_start=cursor_start,
                cursor_end=cursor_end,
                event_count=len(fetched),
                qualifying_count=len(qualifying),
                error="manager adapter unavailable",
            )

        # Record the delivery. Idempotency is enforced by the UNIQUE decision
        # record (below), not by this row: a re-insert after an incomplete
        # prior poll (crash or manager-unavailable) simply proceeds to invoke
        # again under the same deterministic batch_id.
        self._manager_store.insert_batch(
            batch_id=batch_id,
            project_id=project_id,
            cursor_start=cursor_start,
            cursor_end=cursor_end,
        )

        packet = self._build_packet(project_id, events, batch_id)

        try:
            decision = await self._adapter.invoke(packet)
        except Exception as exc:
            logger.exception("manager invocation failed for batch %s", batch_id)
            return BatchOutcome(
                project_id=project_id,
                batch_id=batch_id,
                cursor_start=cursor_start,
                cursor_end=cursor_end,
                event_count=len(fetched),
                qualifying_count=len(qualifying),
                error=f"manager invocation failed: {exc}",
            )

        self._emit(
            "manager.batch_delivered",
            batch_id,
            project_id,
            {
                "cursor_start": cursor_start,
                "cursor_end": cursor_end,
                "event_count": len(fetched),
                "qualifying_count": len(qualifying),
                "review_items": len(packet.review_items),
                "empty": decision.is_empty,
            },
        )
        decision.batch_id = batch_id  # bind to the authoritative id
        applied = self._persist_and_apply(decision, project_id, batch_id)

        # Submit any tasks the decision asked to dispatch (runtime's job).
        if self._submit_task is not None and applied is not None:
            for task_id, worker_id in applied.tasks_to_submit:
                try:
                    await self._submit_task(task_id, worker_id)
                except Exception:
                    logger.exception(
                        "post-decision submit failed for task %s", task_id
                    )

        self._manager_store.mark_batch_acked(batch_id)
        self.set_cursor(project_id, ack_cursor)
        self._metrics.increment("manager.invocations")
        return BatchOutcome(
            invoked=True,
            project_id=project_id,
            batch_id=batch_id,
            decision=decision,
            applied=applied,
            cursor_start=cursor_start,
            cursor_end=cursor_end,
            event_count=len(fetched),
            qualifying_count=len(qualifying),
        )

    def _persist_and_apply(
        self, decision: ManagerDecision, project_id: str, batch_id: str
    ) -> Optional[AppliedDecision]:
        """Persist the decision (idempotently) then apply it. Returns the
        :class:`AppliedDecision`, or None if the decision was already applied
        (a concurrent redelivery won the race)."""
        inserted, decision_id = self._manager_store.insert_decision(
            batch_id=batch_id,
            project_id=project_id,
            decision=decision.model_dump(mode="json"),
            rationale=decision.rationale or None,
        )
        if not inserted:
            # Another delivery already applied this batch; skip re-application.
            self._emit(
                "manager.decision_recorded",
                batch_id,
                project_id,
                {"decision_id": decision_id, "redelivered": True},
            )
            return None
        self._emit(
            "manager.decision_recorded",
            batch_id,
            project_id,
            {
                "decision_id": decision_id,
                "empty": decision.is_empty,
                "task_submissions": len(decision.task_submissions),
                "review_verdicts": len(decision.review_verdicts),
                "integration_directives": len(decision.integration_directives),
                "escalation_requests": len(decision.escalation_requests),
                "principal_questions": len(decision.principal_questions),
            },
        )
        applied = self._applier.apply(decision, project_id)
        return applied

    def _select_project(self) -> Optional[str]:
        """The hierarchical project with the lowest oldest-un-acked qualifying
        event id (deterministic); None when nothing qualifies.

        The scan is filtered by qualifying kinds and by project in SQL so a
        long prefix of non-qualifying (or other-project) events cannot push a
        qualifying event out of the bounded window — otherwise selection would
        return None forever and the cursor would never advance (Phase 4F.3
        Checkpoint F regression)."""
        best: Optional[tuple[int, str]] = None
        for project_id in self.hierarchical_projects():
            cursor = self.get_cursor(project_id)
            events = self._job_store.list_events(
                since_cursor=cursor,
                kinds=list(self._manager_kinds),
                project_id=project_id,
                limit=self._batch_event_limit,
            )
            for event in events:
                if self._is_qualifying(event, project_id):
                    if best is None or event.id < best[0]:
                        best = (event.id, project_id)
                    break
        return best[1] if best is not None else None

    def _emit(
        self, kind: str, batch_id: str, project_id: str, payload: dict[str, Any]
    ) -> None:
        try:
            self._job_store.append_event(
                kind=kind,
                entity_type="manager",
                entity_id=batch_id,
                project_id=project_id,
                payload=payload,
            )
        except Exception:  # pragma: no cover - event emission must not break loop
            logger.exception("failed to emit %s for batch %s", kind, batch_id)

    # ---------------------------------------------------------- daemon loop

    async def run_until_stop(
        self,
        stop: asyncio.Event,
        poll_interval: float = 1.0,
        project_id: Optional[str] = None,
    ) -> None:
        """Poll loop for the daemon: invoke on qualifying events, idle otherwise.

        The loop is deterministic and LLM-free between batches; it only ever
        calls :meth:`poll_once`, which owns the single invocation per batch.
        """
        while not stop.is_set():
            try:
                await self.poll_once(project_id=project_id)
            except Exception:
                logger.exception("manager dispatch loop iteration failed")
            try:
                await asyncio.wait_for(stop.wait(), timeout=poll_interval)
            except asyncio.TimeoutError:
                continue
