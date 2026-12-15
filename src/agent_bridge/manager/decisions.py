"""Deterministic application of manager decisions (Phase 4D; Phase 4A §9.3).

The applier is the *only* path from a :class:`ManagerDecision` to task-layer
state. It maps each structured element onto an existing, validated operation:

- ``task_submissions``      -> :meth:`TaskManager.create_task` (plan
  decomposition; intra-batch dependencies resolved by ``key`` in dependency
  order, so a plan DAG is materialized in one batch);
- ``review_verdicts``       -> :meth:`TaskManager.record_review`;
- ``integration_directives``-> :meth:`TaskManager.record_integration`;
- ``escalation_requests``   -> :class:`EscalationTracker` (prepare-only, §10.4);
- ``principal_questions``   -> surfaced for Phase 4E (recorded, not acted on).

Every element is applied defensively: a stale or invalid reference (a task that
has already moved past the state the decision assumes) is recorded in
``skipped`` with a reason, never raised — one bad element must not abort the
rest of an otherwise-valid decision. Tasks the decision asks to ``submit`` are
*collected* (``tasks_to_submit``); dispatch is the runtime's job, so the
applier stays free of scheduler/ownership concerns.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from ..models import TaskState
from ..taskstore import TaskStore
from ..tasks import TaskManager
from .escalation import EscalationTracker
from .models import ManagerDecision

#: Stable reviewer identity recorded for manager verdicts (reviews table
#: convention: manager | principal | operator).
MANAGER_REVIEWER = "manager"


@dataclass
class AppliedDecision:
    """Outcome of applying one decision (for events, tests, and the caller)."""

    created_tasks: list[str] = field(default_factory=list)
    #: ``(task_id, worker_id)`` pairs the decision asked to dispatch; the
    #: runtime submits these after the decision is persisted.
    tasks_to_submit: list[tuple[str, Optional[str]]] = field(default_factory=list)
    reviews_recorded: list[str] = field(default_factory=list)
    integrations_recorded: list[str] = field(default_factory=list)
    #: Task ids whose ``merged`` directive opened a durable integration
    #: *request* (Phase 4F.2 autonomous projects): the runtime's integration
    #: loop executes the safe git merge; the decision only authorized it.
    integrations_requested: list[str] = field(default_factory=list)
    escalations_prepared: list[str] = field(default_factory=list)
    principal_questions: list[str] = field(default_factory=list)
    #: ``{"element": ..., "reason": ...}`` for every stale/invalid reference.
    skipped: list[dict[str, str]] = field(default_factory=list)

    @property
    def applied_anything(self) -> bool:
        return bool(
            self.created_tasks
            or self.tasks_to_submit
            or self.reviews_recorded
            or self.integrations_recorded
            or self.integrations_requested
            or self.escalations_prepared
        )


class DecisionApplier:
    """Applies a validated :class:`ManagerDecision` to the task layer.

    Phase 4E addition: when ``job_store`` and ``integration_auth`` are
    supplied (the service wiring always does), integration directives pass
    the :class:`~agent_bridge.manager.integration_auth.IntegrationAuthPolicy`
    boundary before being recorded: a worker can never approve its own
    implementation, high-risk tasks require operator/principal review, and a
    ``merged`` decision requires an approving review (verification
    evidence). Violations are recorded in ``skipped``, never raised.
    """

    def __init__(
        self,
        tasks: TaskManager,
        task_store: TaskStore,
        escalation_tracker: EscalationTracker,
        job_store=None,
        integration_auth=None,
    ) -> None:
        self._tasks = tasks
        self._task_store = task_store
        self._escalation = escalation_tracker
        self._job_store = job_store
        self._integration_auth = integration_auth

    def apply(self, decision: ManagerDecision, project_id: str) -> AppliedDecision:
        result = AppliedDecision()
        self._apply_task_submissions(decision, project_id, result)
        self._apply_task_dispatches(decision, project_id, result)
        self._apply_review_verdicts(decision, result)
        self._apply_integration_directives(decision, result)
        self._apply_escalation_requests(decision, project_id, result)
        result.principal_questions = list(decision.principal_questions)
        return result

    def _apply_task_dispatches(
        self, decision: ManagerDecision, project_id: str, result: AppliedDecision
    ) -> None:
        for dispatch in decision.task_dispatches:
            task = self._task_store.get_task(dispatch.task_id)
            if task is None or task.project_id != project_id:
                result.skipped.append(
                    {"element": f"dispatch:{dispatch.task_id}", "reason": "unknown task or project"}
                )
                continue
            if task.state is not TaskState.READY:
                result.skipped.append(
                    {
                        "element": f"dispatch:{dispatch.task_id}",
                        "reason": f"task is {task.state.value}, not READY",
                    }
                )
                continue
            result.tasks_to_submit.append((dispatch.task_id, dispatch.worker_id))

    # ------------------------------------------------------ task submissions

    def _apply_task_submissions(
        self, decision: ManagerDecision, project_id: str, result: AppliedDecision
    ) -> None:
        submissions = decision.task_submissions
        if not submissions:
            return
        project = self._task_store.get_project(project_id)
        default_repo = project.repo_path if project is not None else None
        key_to_task_id: dict[str, str] = {}
        done = [False] * len(submissions)

        # Iterative topological materialization: a submission becomes
        # creatable once every dependency is either an existing task id or the
        # key of an already-created submission. This honors the task state
        # machine (a task with unsatisfied deps must start PENDING_DEPS, which
        # can only be set at creation time).
        while not all(done):
            progress = False
            for i, sub in enumerate(submissions):
                if done[i]:
                    continue
                resolved, resolvable = self._resolve_dependencies(
                    sub.depends_on, key_to_task_id
                )
                if not resolvable:
                    continue
                done[i] = True
                progress = True
                task = self._create_one(
                    sub, resolved, default_repo, project_id, result
                )
                if task is not None and sub.key:
                    key_to_task_id[sub.key] = task.task_id
            if not progress:
                break

        for i, sub in enumerate(submissions):
            if not done[i]:
                result.skipped.append(
                    {
                        "element": f"task:{sub.title}",
                        "reason": "unresolvable dependencies (cycle or unknown key)",
                    }
                )

    def _resolve_dependencies(
        self,
        depends_on: list[str],
        key_to_task_id: dict[str, str],
    ) -> tuple[list[str], bool]:
        """Map ``depends_on`` entries to real task ids.

        Returns ``(resolved_ids, resolvable)``. An entry resolves if it is an
        existing task id, or the key of a submission already created in this
        batch. Anything else makes the submission not-yet-creatable.
        """
        resolved: list[str] = []
        for dep in depends_on:
            if self._task_store.get_task(dep) is not None:
                resolved.append(dep)
            elif dep in key_to_task_id:
                resolved.append(key_to_task_id[dep])
            else:
                return resolved, False
        return resolved, True

    def _create_one(
        self,
        sub,
        resolved_deps: list[str],
        default_repo: Optional[str],
        project_id: str,
        result: AppliedDecision,
    ):
        """Create one task; returns the :class:`Task` or None if skipped."""
        repo_path = sub.repo_path or default_repo
        if not repo_path:
            result.skipped.append(
                {
                    "element": f"task:{sub.title}",
                    "reason": "no repo_path (project has none and submission omitted it)",
                }
            )
            return None
        try:
            task = self._tasks.create_task(
                title=sub.title,
                spec=sub.spec,
                repo_path=repo_path,
                project_id=project_id,
                milestone_id=sub.milestone_id,
                depends_on=resolved_deps or None,
                acceptance_criteria=sub.acceptance_criteria,
                max_attempts=sub.max_attempts,
                authorized_files=sub.authorized_files,
                metadata={"created_by": "engineering_manager"},
            )
        except Exception as exc:  # invalid budget, unknown project, cycle, ...
            result.skipped.append({"element": f"task:{sub.title}", "reason": str(exc)})
            return None
        result.created_tasks.append(task.task_id)
        if sub.submit:
            if task.state is TaskState.READY:
                result.tasks_to_submit.append((task.task_id, sub.worker_id))
            else:
                result.skipped.append(
                    {
                        "element": f"submit:{task.task_id}",
                        "reason": (
                            f"task is {task.state.value}, not READY; "
                            "left for a later batch"
                        ),
                    }
                )
        return task

    # -------------------------------------------------------- review / integration

    def _apply_review_verdicts(
        self, decision: ManagerDecision, result: AppliedDecision
    ) -> None:
        for verdict in decision.review_verdicts:
            try:
                # Bind the verdict to the exact attempt under review (Phase
                # 4F.2): the integration executor rejects stale approvals —
                # a review that does not name the current attempt.
                attempt = self._task_store.latest_attempt(verdict.task_id)
                self._tasks.record_review(
                    verdict.task_id,
                    reviewer=MANAGER_REVIEWER,
                    verdict=verdict.verdict,
                    findings=verdict.findings,
                    attempt_id=attempt.attempt_id if attempt else None,
                )
                result.reviews_recorded.append(verdict.task_id)
            except Exception as exc:
                result.skipped.append(
                    {
                        "element": f"review:{verdict.task_id}",
                        "reason": str(exc),
                    }
                )

    def _apply_integration_directives(
        self, decision: ManagerDecision, result: AppliedDecision
    ) -> None:
        for directive in decision.integration_directives:
            try:
                self._check_integration_authorization(directive)
                if (
                    directive.status == "merged"
                    and self._project_is_autonomous(directive.task_id)
                ):
                    # Phase 4F.2: projects with explicit operator opt-in
                    # integrate autonomously — the directive opens a durable
                    # request that the runtime's integration executor carries
                    # out (staging merge, verification, landing). The task
                    # stays AWAITING_INTEGRATION until the executor finalizes.
                    integration = self._tasks.request_integration(
                        directive.task_id,
                        decided_by=directive.decided_by,
                        branch=directive.branch,
                        base=directive.base,
                    )
                    result.integrations_requested.append(integration.task_id)
                else:
                    self._tasks.record_integration(
                        directive.task_id,
                        status=directive.status,
                        decided_by=directive.decided_by,
                        branch=directive.branch,
                        base=directive.base,
                        merged_commit=directive.merged_commit,
                        conflict_notes=directive.conflict_notes,
                        rejection_reason=directive.rejection_reason,
                    )
                    result.integrations_recorded.append(directive.task_id)
            except Exception as exc:
                result.skipped.append(
                    {
                        "element": f"integration:{directive.task_id}",
                        "reason": str(exc),
                    }
                )

    def _project_is_autonomous(self, task_id: str) -> bool:
        """True when the task's project opted into autonomous integration.

        Opt-in is a property of the project row
        (``metadata.autonomous_integration == True``); without it every
        ``merged`` directive keeps the record-only behavior (the reviewer
        executes the git merge by hand).
        """
        task = self._task_store.get_task(task_id)
        if task is None or not task.project_id:
            return False
        project = self._task_store.get_project(task.project_id)
        if project is None:
            return False
        return bool(project.metadata.get("autonomous_integration"))

    def _check_integration_authorization(self, directive) -> None:
        """Enforce the Phase 4E integration authorization boundary when the
        policy and job store are wired (the service always wires them).

        Raises :class:`~agent_bridge.manager.integration_auth.
        IntegrationAuthError` (caught by the caller into ``skipped``) on:
        worker self-approval, high-risk tasks approved by a non-privileged
        reviewer, or a ``merged`` decision without an approving review.
        """
        if self._integration_auth is None:
            return
        task = self._task_store.get_task(directive.task_id)
        if task is None:
            return  # record_integration will raise the unknown-task error
        attempt_worker_ids: set[str] = set()
        if self._job_store is not None:
            attempt = self._task_store.latest_attempt(directive.task_id)
            if attempt is not None and attempt.job_id:
                try:
                    job = self._job_store.get_job(attempt.job_id)
                except Exception:
                    job = None
                if job is not None and job.worker_id:
                    attempt_worker_ids.add(job.worker_id)
        open_critical = 0
        if hasattr(self._escalation, "count_open_critical"):
            open_critical = self._escalation.count_open_critical(directive.task_id)
        has_approving_review = any(
            review.verdict == "approve"
            for review in self._task_store.list_reviews(directive.task_id)
        )
        self._integration_auth.check(
            decided_by=directive.decided_by,
            task_metadata=task.metadata,
            attempt_worker_ids=attempt_worker_ids,
            open_critical_escalations=open_critical,
            has_approving_review=has_approving_review,
            directive_status=directive.status,
        )

    # ------------------------------------------------------------- escalation

    def _apply_escalation_requests(
        self, decision: ManagerDecision, project_id: str, result: AppliedDecision
    ) -> None:
        for request in decision.escalation_requests:
            try:
                record, _created = self._escalation.prepare_from_request(
                    project_id, request
                )
                result.escalations_prepared.append(record.escalation_id)
            except Exception as exc:
                result.skipped.append(
                    {
                        "element": "escalation",
                        "reason": str(exc),
                    }
                )
