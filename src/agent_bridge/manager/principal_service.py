"""The principal-engineer workflow (Phase 4E; Phase 4A §10).

:class:`PrincipalWorkflow` is the runtime's half of the manual principal
loop. It is fully deterministic and LLM-free: it renders bounded packets,
validates submitted responses at the boundary, applies decisions through the
*same* validated task-layer operations as manager decisions, and persists
everything durably. The only "intelligence" in the loop is the principal
model the operator chose — the runtime never invokes it (Phase 4E brief §4).

The manual workflow (Phase 4E brief §4):

1. :meth:`export_packet` renders a compact packet (persisted, fingerprinted,
   optionally written to a file for manual delivery).
2. The operator presents it to a selected principal engineer model.
3. The operator submits the structured reply via :meth:`submit_response`.
4. The workflow validates (unknown packet, duplicate, stale fingerprint,
   unauthorized action, contradiction), persists the response and its
   validation result, applies the decisions, and records the outcome.
5. Local engineering resumes; pending decisions survive restarts because
   every step is a durable SQLite row.

Decisions are applied through :class:`~agent_bridge.manager.decisions.
DecisionApplier` (task submissions, review verdicts, integration directives
with the Phase 4E authorization boundary) and
:class:`~agent_bridge.manager.escalation.EscalationTracker` (resolution), so
the principal's plan materializes through the identical, validated lifecycle
operations a manager decision uses.

One response per packet: a submitted response — accepted or rejected —
occupies the packet's unique response slot, so a duplicate submission can
never repeat (or re-attempt) applied actions. A rejected response means the
operator re-exports a fresh packet for the corrected decision.
"""

from __future__ import annotations

import logging
import os
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional, Union

from ..models import TaskState, utc_now
from ..taskstore import TaskStore
from ..tasks import TaskManager
from .decisions import DecisionApplier
from .escalation import EscalationTracker
from .metrics import MetricsStore
from .models import ManagerDecision, ReviewItem, TaskSubmission
from .principal_models import (
    KIND_DEFAULT_ACTIONS,
    PrincipalPacket,
    PrincipalPacketRecord,
    PrincipalResponse,
)
from .principal_packet import (
    DEFAULT_PRINCIPAL_PACKET_BUDGET_BYTES,
    compute_packet_fingerprint,
    parse_principal_response,
    render_principal_packet,
)
from .principal_store import PrincipalStore
from .store import ManagerStore

logger = logging.getLogger(__name__)

#: Cap on rendered attempt/job summaries inside packets (compact context;
#: raw logs and transcripts never enter a packet — Phase 4A §10.2).
_PACKET_SUMMARY_LIMIT = 600

#: Cap on tasks listed in a milestone/plan context block.
_PACKET_TASK_LIST_LIMIT = 25

#: The full action vocabulary (union of every kind's default actions).
_ALL_ACTIONS = frozenset(sum(KIND_DEFAULT_ACTIONS.values(), ()))


@dataclass
class PrincipalExportResult:
    """Outcome of one :meth:`PrincipalWorkflow.export_packet` call."""

    packet: PrincipalPacket
    markdown: str
    omitted: bool
    path: Optional[str] = None


@dataclass
class PrincipalSubmissionResult:
    """Outcome of one :meth:`PrincipalWorkflow.submit_response` call."""

    packet_id: str
    response_id: str = ""
    accepted: bool = False
    reason: str = ""
    applied: dict[str, Any] = field(default_factory=dict)
    failures: list[dict[str, str]] = field(default_factory=list)


class PrincipalWorkflow:
    """Renders, validates, applies, and persists principal decisions."""

    def __init__(
        self,
        *,
        job_store,
        task_store: TaskStore,
        task_manager: TaskManager,
        manager_store: ManagerStore,
        principal_store: PrincipalStore,
        metrics: MetricsStore,
        applier: DecisionApplier,
        escalation_tracker: EscalationTracker,
        packet_budget_bytes: int = DEFAULT_PRINCIPAL_PACKET_BUDGET_BYTES,
        packets_dir: Optional[str] = None,
    ) -> None:
        self._job_store = job_store
        self._task_store = task_store
        self._task_manager = task_manager
        self._manager_store = manager_store
        self._principal_store = principal_store
        self._metrics = metrics
        self._applier = applier
        self._escalation = escalation_tracker
        self._packet_budget = int(packet_budget_bytes)
        self._packets_dir = packets_dir

    # ------------------------------------------------------------- exporting

    def export_packet(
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
    ) -> PrincipalExportResult:
        """Render, fingerprint, persist, and (optionally) write out one
        principal packet. Raises :class:`ValueError` for an unknown kind or
        unknown permitted action and :class:`KeyError` for an unknown
        project/escalation/milestone."""
        if kind not in KIND_DEFAULT_ACTIONS:
            raise ValueError(
                f"unknown principal packet kind {kind!r}; expected one of "
                + ", ".join(sorted(KIND_DEFAULT_ACTIONS))
            )
        project = self._task_store.get_project(project_id)
        if project is None:
            raise KeyError(f"unknown project: {project_id}")

        allowed = tuple(permitted) if permitted else KIND_DEFAULT_ACTIONS[kind]
        unknown = [a for a in allowed if a not in _ALL_ACTIONS]
        if unknown:
            raise ValueError(f"unknown permitted actions: {unknown}")

        context = self._build_context(
            kind,
            project_id,
            milestone_id=milestone_id,
            escalation_id=escalation_id,
            objective=objective,
            decision_requested=decision_requested,
        )

        packet_id = f"pkt-{uuid.uuid4().hex[:12]}"
        packet = PrincipalPacket(
            packet_id=packet_id,
            project_id=project_id,
            kind=kind,
            milestone_id=context.get("milestone_id"),
            escalation_id=context.get("escalation_id"),
            objective=context.get("objective", ""),
            requirements=list(requirements or context.get("requirements", [])),
            acceptance_criteria=list(context.get("acceptance_criteria", [])),
            implementation_state=context.get("implementation_state", ""),
            relevant_decisions=list(context.get("relevant_decisions", [])),
            worker_results=list(context.get("worker_results", [])),
            verification_evidence=list(context.get("verification_evidence", [])),
            unresolved_issues=list(context.get("unresolved_issues", [])),
            previous_attempts=list(context.get("previous_attempts", [])),
            alternatives=list(alternatives or context.get("alternatives", [])),
            decision_requested=context.get("decision_requested", ""),
            permitted_actions=list(allowed),
            created_at=utc_now(),
        )
        packet.fingerprint = compute_packet_fingerprint(packet)

        markdown, omitted = render_principal_packet(packet, self._packet_budget)

        path = self._write_packet_file(packet, markdown)
        record = PrincipalPacketRecord(
            packet_id=packet_id,
            project_id=project_id,
            kind=kind,
            status="rendered",
            fingerprint=packet.fingerprint,
            path=path,
            request=packet,
            created_at=packet.created_at,
        )
        self._principal_store.insert_packet(record)

        if kind == "escalation_resolution" and packet.escalation_id:
            self._principal_store.mark_escalation_packet(
                packet.escalation_id, path
            )

        self._emit(
            "principal.packet_rendered",
            packet_id,
            project_id,
            {
                "kind": kind,
                "fingerprint": packet.fingerprint,
                "budget_bytes": self._packet_budget,
                "omitted": omitted,
                "path": path,
            },
        )
        self._metrics.increment("principal.packets_generated")
        self._metrics.increment("principal.packets_exported")
        return PrincipalExportResult(
            packet=packet, markdown=markdown, omitted=omitted, path=path
        )

    # ------------------------------------------------------- context building

    def _build_context(
        self,
        kind: str,
        project_id: str,
        *,
        milestone_id: Optional[str],
        escalation_id: Optional[str],
        objective: str,
        decision_requested: str,
    ) -> dict[str, Any]:
        context: dict[str, Any] = {"objective": objective}
        if kind == "project_init":
            context["decision_requested"] = decision_requested or (
                "Define the initial milestone plan and architectural "
                "direction for this project."
            )
            context["implementation_state"] = self._project_state_summary(project_id)
        elif kind == "milestone_plan":
            context["decision_requested"] = decision_requested or (
                "Approve, revise, or decompose the milestone plan for the "
                "stated objective."
            )
            context["implementation_state"] = self._project_state_summary(project_id)
            if milestone_id:
                context["milestone_id"] = milestone_id
        elif kind == "architecture_decision":
            context["decision_requested"] = decision_requested or objective or (
                "Choose among the stated alternatives; record the decision "
                "and any constraints it imposes."
            )
            context["implementation_state"] = self._project_state_summary(project_id)
        elif kind == "escalation_resolution":
            context.update(self._escalation_context(project_id, escalation_id))
            context["decision_requested"] = decision_requested or (
                f"Resolve escalation {escalation_id or '?'}: proceed, "
                "redirect with directives, or cancel."
            )
        elif kind == "critical_review":
            context["decision_requested"] = decision_requested or (
                "Review the worker results below; approve, request changes, "
                "or reject, and record any integration direction."
            )
            context["worker_results"] = self._review_items(project_id)
            context["implementation_state"] = self._project_state_summary(project_id)
        elif kind == "milestone_acceptance":
            context.update(self._milestone_context(project_id, milestone_id))
            context["decision_requested"] = decision_requested or (
                "Accept or reject the milestone based on the verification "
                "evidence below."
            )
        return context

    def _project_state_summary(self, project_id: str) -> str:
        tasks = self._task_store.list_tasks(project_id=project_id)
        by_state: dict[str, int] = {}
        for task in tasks:
            by_state[task.state.value] = by_state.get(task.state.value, 0) + 1
        parts = [f"{state}={count}" for state, count in sorted(by_state.items())]
        milestones = self._task_store.list_milestones(project_id)
        if milestones:
            parts.append(
                "milestones: "
                + ", ".join(f"{m.milestone_id}({m.status})" for m in milestones[:10])
            )
        open_escalations = self._manager_store.list_escalations(
            project_id=project_id, status="open"
        )
        if open_escalations:
            parts.append(f"open_escalations={len(open_escalations)}")
        return "; ".join(parts) if parts else "no tasks recorded yet"

    def _escalation_context(
        self, project_id: str, escalation_id: Optional[str]
    ) -> dict[str, Any]:
        if not escalation_id:
            raise ValueError(
                "escalation_resolution packets require an escalation_id"
            )
        record = self._manager_store.get_escalation(escalation_id)
        if record is None:
            raise KeyError(f"unknown escalation: {escalation_id}")
        if record.project_id != project_id:
            raise ValueError(
                f"escalation {escalation_id} belongs to project "
                f"{record.project_id}, not {project_id}"
            )
        context: dict[str, Any] = {
            "escalation_id": escalation_id,
            "objective": str(record.detail.get("reason", ""))[:400],
            "unresolved_issues": [
                f"fingerprint={record.fingerprint[:12]} severity={record.severity} "
                f"occurrences={record.occurrences} "
                f"reason_class={record.detail.get('reason_class', '-')}"
            ],
        }
        if record.task_id:
            task = self._task_store.get_task(record.task_id)
            if task is not None:
                context["implementation_state"] = (
                    f"task {task.task_id} [{task.state.value}] {task.title}"
                )
                context["previous_attempts"] = self._attempt_summaries(
                    record.task_id
                )
                context["worker_results"] = self._review_items_for_task(
                    record.task_id
                )
                context["verification_evidence"] = [
                    f"attempts_used={task.attempts_used}/{task.max_attempts}"
                ]
        return context

    def _attempt_summaries(self, task_id: str) -> list[str]:
        summaries: list[str] = []
        for attempt in self._task_store.list_attempts(task_id):
            line = f"attempt {attempt.attempt_no}: {attempt.state}"
            if attempt.error_class:
                line += f" error_class={attempt.error_class}"
            if attempt.notes:
                line += f" — {attempt.notes[:200]}"
            summaries.append(line)
        return summaries[:10]

    def _review_items_for_task(self, task_id: str) -> list[ReviewItem]:
        task = self._task_store.get_task(task_id)
        if task is None:
            return []
        attempt = self._task_store.latest_attempt(task_id)
        job = None
        if attempt is not None and attempt.job_id:
            try:
                job = self._job_store.get_job(attempt.job_id)
            except Exception:
                job = None
        summary = ""
        files_changed: list[str] = []
        if job is not None and job.result:
            summary = str(job.result.get("summary") or "")[:_PACKET_SUMMARY_LIMIT]
            files_changed = list(job.result.get("files_changed") or [])
        return [
            ReviewItem(
                task_id=task_id,
                attempt_id=attempt.attempt_id if attempt else None,
                job_id=attempt.job_id if attempt else None,
                summary=summary,
                files_changed=files_changed,
                error_class=job.error_class if job else None,
                task_state=task.state.value,
            )
        ]

    def _review_items(self, project_id: str) -> list[ReviewItem]:
        items: list[ReviewItem] = []
        for task in self._task_store.list_tasks(
            project_id=project_id, state=TaskState.AWAITING_REVIEW
        )[:_PACKET_TASK_LIST_LIMIT]:
            items.extend(self._review_items_for_task(task.task_id))
        return items

    def _milestone_context(
        self, project_id: str, milestone_id: Optional[str]
    ) -> dict[str, Any]:
        if not milestone_id:
            raise ValueError("milestone_acceptance packets require a milestone_id")
        milestone = self._task_store.get_milestone(milestone_id)
        if milestone is None:
            raise KeyError(f"unknown milestone: {milestone_id}")
        if milestone.project_id != project_id:
            raise ValueError(
                f"milestone {milestone_id} belongs to project "
                f"{milestone.project_id}, not {project_id}"
            )
        tasks = [
            t
            for t in self._task_store.list_tasks(project_id=project_id)
            if t.milestone_id == milestone_id
        ]
        states = ", ".join(
            f"{t.task_id}({t.state.value})" for t in tasks[:_PACKET_TASK_LIST_LIMIT]
        )
        completed = sum(1 for t in tasks if t.state is TaskState.COMPLETED)
        return {
            "milestone_id": milestone_id,
            "objective": f"milestone {milestone_id}: {milestone.title} [{milestone.status}]",
            "implementation_state": (
                f"{completed}/{len(tasks)} tasks COMPLETED"
                + (f"; {states}" if states else "")
            ),
            "verification_evidence": [
                f"milestone status: {milestone.status}",
                f"tasks completed: {completed}/{len(tasks)}",
            ],
        }

    # -------------------------------------------------------------- submitting

    def submit_response(
        self, packet_id: str, response: Union[PrincipalResponse, str, dict[str, Any]]
    ) -> PrincipalSubmissionResult:
        """Validate and apply one submitted principal response.

        Rejections (returned as ``accepted=False`` with a reason, never
        raised): unknown packet, duplicate submission, stale fingerprint,
        unauthorized action, contradictory decisions. Element-level failures
        (an unknown task reference, an already-resolved escalation) are
        recorded in ``failures`` without aborting the rest of the response.
        """
        if isinstance(response, str):
            response = parse_principal_response(response)
        elif isinstance(response, dict):
            response = PrincipalResponse.model_validate(response)

        result = PrincipalSubmissionResult(packet_id=packet_id)
        self._metrics.increment("principal.responses_submitted")

        record = self._principal_store.get_packet(packet_id)
        if record is None:
            # Unknown packet: reject without persisting a response row —
            # there is no packet to own it.
            return self._reject(result, None, "unknown packet",
                               f"no principal packet with id {packet_id}")
        existing = self._principal_store.get_response_by_packet(packet_id)
        if existing is not None or record.status == "answered":
            result.response_id = (
                existing["response_id"] if existing is not None else ""
            )
            return self._reject(
                result,
                None,
                "duplicate response",
                f"a response for packet {packet_id} was already submitted; "
                "duplicate submission cannot repeat applied actions",
            )
        if response.fingerprint != record.fingerprint:
            return self._reject(
                result,
                response,
                "stale response",
                "response fingerprint does not match the packet fingerprint; "
                "the response was produced against different packet content",
            )

        unauthorized = sorted(
            response.actions_used() - set(record.request.permitted_actions)
        )
        if unauthorized:
            return self._reject(
                result,
                response,
                "unauthorized action",
                f"actions {unauthorized} are not permitted for packet "
                f"{packet_id} (kind {record.kind})",
            )

        contradiction = self._find_contradiction(response)
        if contradiction:
            return self._reject(
                result, response, "contradictory decisions", contradiction
            )

        inserted, response_id = self._principal_store.insert_response(
            packet_id=packet_id,
            response=response,
            validation="accepted",
        )
        if not inserted:
            return self._reject(
                result,
                response,
                "duplicate response",
                f"a response for packet {packet_id} was already submitted "
                "(concurrent submission won)",
            )
        result.response_id = response_id

        applied, failures = self._apply(response, record, project_id=record.project_id)
        result.applied = applied
        result.failures = failures
        result.accepted = True
        self._principal_store.update_response_applied(response_id, applied)
        self._principal_store.mark_packet_answered(packet_id)
        self._emit(
            "principal.decision_recorded",
            packet_id,
            record.project_id,
            {
                "response_id": response_id,
                "applied": applied,
                "failures": len(failures),
            },
        )
        self._metrics.increment("principal.responses_accepted")
        return result

    def _reject(
        self,
        result: PrincipalSubmissionResult,
        response: Optional[PrincipalResponse],
        kind: str,
        reason: str,
    ) -> PrincipalSubmissionResult:
        """Record a rejection. When the originating response is known it is
        persisted with ``validation='rejected'`` (the validation result is
        durable, and the packet's response slot is consumed); an unknown
        packet has no slot to consume."""
        result.accepted = False
        result.reason = f"{kind}: {reason}"
        if response is not None:
            inserted, response_id = self._principal_store.insert_response(
                packet_id=result.packet_id,
                response=response,
                validation="rejected",
                validation_reason=reason,
            )
            if inserted:
                result.response_id = response_id
        self._emit(
            "principal.response_rejected",
            result.packet_id,
            None,
            {"kind": kind, "reason": reason},
        )
        self._metrics.increment("principal.responses_rejected")
        return result

    # ----------------------------------------------------- contradiction checks

    @staticmethod
    def _find_contradiction(response: PrincipalResponse) -> Optional[str]:
        seen_verdicts: dict[str, str] = {}
        for verdict in response.review_verdicts:
            if verdict.task_id in seen_verdicts:
                return (
                    f"task {verdict.task_id} appears twice in review_verdicts "
                    "(duplicate/contradictory verdicts)"
                )
            seen_verdicts[verdict.task_id] = verdict.verdict
        seen_directives: set[str] = set()
        for directive in response.integration_directives:
            if directive.task_id in seen_directives:
                return (
                    f"task {directive.task_id} appears twice in "
                    "integration_directives"
                )
            seen_directives.add(directive.task_id)
        seen_acceptances: set[str] = set()
        for acceptance in response.milestone_acceptances:
            if acceptance.milestone_id in seen_acceptances:
                return (
                    f"milestone {acceptance.milestone_id} appears twice in "
                    "milestone_acceptances"
                )
            seen_acceptances.add(acceptance.milestone_id)
        seen_resolutions: set[str] = set()
        for resolution in response.escalation_resolutions:
            if resolution.escalation_id in seen_resolutions:
                return (
                    f"escalation {resolution.escalation_id} appears twice in "
                    "escalation_resolutions"
                )
            seen_resolutions.add(resolution.escalation_id)
        # A task both rejected and directed to merge is contradictory.
        rejected = {
            v.task_id for v in response.review_verdicts if v.verdict == "reject"
        }
        for directive in response.integration_directives:
            if directive.task_id in rejected and directive.status == "merged":
                return (
                    f"task {directive.task_id} is both rejected and directed "
                    "to merge in the same response"
                )
        return None

    # -------------------------------------------------------------- applying

    def _apply(
        self,
        response: PrincipalResponse,
        record: PrincipalPacketRecord,
        *,
        project_id: str,
    ) -> tuple[dict[str, Any], list[dict[str, str]]]:
        """Apply an accepted response; returns ``(applied, failures)``."""
        applied: dict[str, Any] = {}
        failures: list[dict[str, str]] = []
        batch_id = f"principal-{record.packet_id}"

        # 1. Milestone plans: create the milestone(s), then materialize any
        #    principal-supplied tasks through the manager applier.
        created_milestones: list[str] = []
        created_tasks: list[str] = []
        for plan in response.milestone_plans:
            milestone = self._task_manager.create_milestone(
                project_id, plan.milestone_title, plan_ref=record.packet_id
            )
            self._task_manager.set_milestone_status(
                milestone.milestone_id, "approved"
            )
            created_milestones.append(milestone.milestone_id)
            if plan.tasks:
                submissions: list[TaskSubmission] = []
                for sub in plan.tasks:
                    if sub.milestone_id is None:
                        sub.milestone_id = milestone.milestone_id
                    else:
                        owner = self._task_store.get_milestone(sub.milestone_id)
                        if owner is None or owner.project_id != project_id:
                            failures.append(
                                {
                                    "element": f"task:{sub.title}",
                                    "reason": "milestone_id does not belong to this project",
                                }
                            )
                            continue
                    submissions.append(sub)
                if submissions:
                    decision = ManagerDecision(
                        batch_id=batch_id, task_submissions=submissions
                    )
                    outcome = self._applier.apply(decision, project_id)
                    created_tasks.extend(outcome.created_tasks)
                    for skip in outcome.skipped:
                        failures.append(
                            {"element": skip["element"], "reason": skip["reason"]}
                        )
        if created_milestones:
            applied["milestones_created"] = created_milestones
        if created_tasks:
            applied["tasks_created"] = created_tasks

        # 2. Review verdicts + integration directives through the applier
        #    (which enforces the Phase 4E integration authorization policy).
        if response.review_verdicts or response.integration_directives:
            decision = ManagerDecision(
                batch_id=batch_id,
                review_verdicts=list(response.review_verdicts),
                integration_directives=list(response.integration_directives),
            )
            outcome = self._applier.apply(decision, project_id)
            applied["reviews_recorded"] = outcome.reviews_recorded
            applied["integrations_recorded"] = outcome.integrations_recorded
            for skip in outcome.skipped:
                failures.append({"element": skip["element"], "reason": skip["reason"]})

        # 3. Escalation resolutions.
        resolved_escalations: list[str] = []
        for resolution in response.escalation_resolutions:
            escalation = self._manager_store.get_escalation(
                resolution.escalation_id
            )
            if escalation is None:
                failures.append(
                    {
                        "element": f"escalation:{resolution.escalation_id}",
                        "reason": "unknown escalation",
                    }
                )
                continue
            if escalation.status == "resolved":
                failures.append(
                    {
                        "element": f"escalation:{resolution.escalation_id}",
                        "reason": "escalation already resolved",
                    }
                )
                continue
            record_resolved = self._escalation.resolve(
                resolution.escalation_id,
                resolution_ref=f"principal:{record.packet_id}",
                resolution=resolution.resolution,
                task_id=resolution.task_id,
            )
            if record_resolved is not None:
                resolved_escalations.append(resolution.escalation_id)
        if resolved_escalations:
            applied["escalations_resolved"] = resolved_escalations

        # 4. Milestone acceptance gate.
        accepted_milestones: list[str] = []
        rejected_milestones: list[str] = []
        for acceptance in response.milestone_acceptances:
            milestone = self._task_store.get_milestone(acceptance.milestone_id)
            if milestone is None:
                failures.append(
                    {
                        "element": f"milestone:{acceptance.milestone_id}",
                        "reason": "unknown milestone",
                    }
                )
                continue
            if milestone.project_id != project_id:
                failures.append(
                    {
                        "element": f"milestone:{acceptance.milestone_id}",
                        "reason": "milestone does not belong to this project",
                    }
                )
                continue
            if acceptance.verdict == "accept":
                if (milestone.required_deliverables or milestone.verification_requirements
                        or milestone.acceptance_policy != "manual"):
                    failures.append({
                        "element": f"milestone:{acceptance.milestone_id}",
                        "reason": "milestone evidence gates are not yet implemented",
                    })
                    continue
                self._task_manager.set_milestone_status(
                    acceptance.milestone_id, "done"
                )
                accepted_milestones.append(acceptance.milestone_id)
            else:
                # Rejected acceptance: the milestone returns to active for
                # rework; findings ride in the durable response record.
                self._task_manager.set_milestone_status(
                    acceptance.milestone_id, "active"
                )
                rejected_milestones.append(acceptance.milestone_id)
        if accepted_milestones:
            applied["milestones_accepted"] = accepted_milestones
        if rejected_milestones:
            applied["milestones_rejected"] = rejected_milestones

        # 5. Directional records (no task-layer operation; persisted in the
        #    response record and emitted with the decision event).
        if response.architecture_decisions:
            applied["architecture_decisions"] = [
                d.model_dump(mode="json") for d in response.architecture_decisions
            ]
        if response.corrective_actions:
            applied["corrective_actions"] = list(response.corrective_actions)
        if response.verification_requirements:
            applied["verification_requirements"] = list(
                response.verification_requirements
            )
        if response.rationale:
            applied["rationale"] = response.rationale
        return applied, failures

    # --------------------------------------------------------------- plumbing

    def _write_packet_file(
        self, packet: PrincipalPacket, markdown: str
    ) -> Optional[str]:
        if not self._packets_dir:
            return None
        try:
            os.makedirs(self._packets_dir, exist_ok=True)
            path = os.path.join(self._packets_dir, f"{packet.packet_id}.md")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(markdown)
            return path
        except OSError:
            logger.exception(
                "could not write principal packet file %s", packet.packet_id
            )
            return None

    def _emit(
        self,
        kind: str,
        packet_id: str,
        project_id: Optional[str],
        payload: dict[str, Any],
    ) -> None:
        try:
            self._job_store.append_event(
                kind=kind,
                entity_type="principal",
                entity_id=packet_id,
                project_id=project_id,
                payload=payload,
            )
        except Exception:  # pragma: no cover - event emission must not break flow
            logger.exception("failed to emit %s for packet %s", kind, packet_id)
