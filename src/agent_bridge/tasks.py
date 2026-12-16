"""Durable engineering task management (Phase 4B).

:class:`TaskManager` is the only component that changes task state — the
task-layer mirror of :class:`~agent_bridge.jobs.JobManager`'s discipline. It
owns decomposition bookkeeping (projects, milestones, tasks, dependencies),
attempt accounting, review/integration records, and dependency resolution.

Key invariants (Phase 4A §5, Phase 4B brief §4):

- a failed worker job never destroys its task: the *attempt* fails, the task
  returns to a retryable state (or exhausts its budget explicitly);
- task COMPLETED requires an explicit review approval **and** a recorded
  integration decision — a successful job only reaches AWAITING_REVIEW;
- claiming a task for execution is atomic (optimistic-concurrency guard),
  so concurrent consumers cannot schedule duplicate attempts;
- dependency cycles are rejected at insertion;
- task history survives retries: every attempt is a persisted row.
"""

from __future__ import annotations

import uuid
from typing import Any, Optional

from .jobs import JobManager
from .models import (
    ERROR_CLASS_INFRASTRUCTURE,
    Job,
    JobState,
    Task,
    TaskAttempt,
    TaskState,
    Integration,
    Milestone,
    Project,
    Review,
    utc_now,
)
from .taskstore import (
    InvalidTaskTransitionError,
    TaskConflictError,
    TaskNotFoundError,
    TaskStore,
)


class DependencyCycleError(Exception):
    """Raised when adding a dependency would create a cycle."""


#: Orchestration modes a project may declare (Phase 4A §13.3). Stored in
#: ``projects.metadata.orchestration_mode``; only ``hierarchical`` engages the
#: engineering manager (Phase 4D).
ORCHESTRATION_MODES: tuple[str, ...] = (
    "direct",
    "hierarchical",
    "graph-autonomous",
)


class TaskManager:
    """Drives the durable task lifecycle over :class:`TaskStore`."""

    def __init__(self, store: TaskStore, job_manager: JobManager) -> None:
        self._store = store
        self._jobs = job_manager

    @property
    def store(self) -> TaskStore:
        return self._store

    # ------------------------------------------------------------- creation

    def create_project(
        self,
        name: str,
        repo_path: str,
        project_id: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> Project:
        project = Project(
            project_id=project_id or f"proj-{uuid.uuid4().hex[:12]}",
            name=name,
            repo_path=repo_path,
            metadata=dict(metadata or {}),
        )
        self._store.insert_project(project)
        return project

    def create_milestone(
        self,
        project_id: str,
        title: str,
        milestone_id: Optional[str] = None,
        plan_ref: Optional[str] = None,
        *,
        objective: Optional[str] = None,
        scope: Optional[list[str]] = None,
        exclusions: Optional[list[str]] = None,
        owner: Optional[str] = None,
        acceptance_policy: Optional[str] = None,
        priority: Optional[int] = None,
        required_deliverables: Optional[list[str]] = None,
        verification_requirements: Optional[list[str]] = None,
    ) -> Milestone:
        """Create a milestone (Phase A domain extension is additive).

        The new keyword parameters are optional; omitted values receive the
        safe legacy defaults (``objective=None``, empty lists,
        ``owner=None``, ``acceptance_policy="manual"``, ``priority=None``),
        so existing callers and records are unaffected. List fields are
        coerced defensively (``None`` -> ``[]``) before persistence.
        """
        if self._store.get_project(project_id) is None:
            raise KeyError(f"unknown project: {project_id}")
        if acceptance_policy not in (None, "manual"):
            raise ValueError("only manual milestone acceptance is currently supported")
        milestone = Milestone(
            milestone_id=milestone_id or f"ms-{uuid.uuid4().hex[:12]}",
            project_id=project_id,
            title=title,
            plan_ref=plan_ref,
            objective=objective,
            scope=scope if scope is not None else [],
            exclusions=exclusions if exclusions is not None else [],
            owner=owner,
            acceptance_policy=acceptance_policy or "manual",
            priority=priority,
            required_deliverables=required_deliverables if required_deliverables is not None else [],
            verification_requirements=verification_requirements if verification_requirements is not None else [],
        )
        self._store.insert_milestone(milestone)
        return milestone

    def set_project_mode(self, project_id: str, mode: str) -> Project:
        """Set a project's orchestration mode (Phase 4A §13.3).

        The mode is a property of the project row (``metadata.
        orchestration_mode``), not of the process: direct, hierarchical, and
        graph-autonomous coexist in one runtime. Only ``hierarchical`` projects
        engage the engineering manager.
        """
        if mode not in ORCHESTRATION_MODES:
            raise ValueError(
                f"unknown orchestration mode {mode!r}; "
                f"expected one of {', '.join(ORCHESTRATION_MODES)}"
            )
        project = self._store.update_project_metadata(
            project_id, {"orchestration_mode": mode}
        )
        if project is None:
            raise KeyError(f"unknown project: {project_id}")
        return project

    #: Milestone lifecycle states (Phase 4A §12.1; Phase 4E acceptance gate).
    MILESTONE_STATUSES: tuple[str, ...] = ("draft", "approved", "active", "done")

    def set_milestone_status(self, milestone_id: str, status: str) -> Milestone:
        """Set a milestone's lifecycle status (Phase 4E).

        ``draft -> approved`` (principal-approved plan), ``approved/active ->
        done`` (acceptance review passed), ``done/active -> active`` (rework
        after a rejected acceptance). Vocabulary is closed; unknown statuses
        raise :class:`ValueError`.
        """
        if status not in self.MILESTONE_STATUSES:
            raise ValueError(
                f"unknown milestone status {status!r}; "
                f"expected one of {', '.join(self.MILESTONE_STATUSES)}"
            )
        milestone = self._store.get_milestone(milestone_id)
        if milestone is None:
            raise KeyError(f"unknown milestone: {milestone_id}")
        if status == "done" and (
            milestone.required_deliverables or milestone.verification_requirements
            or milestone.acceptance_policy != "manual"
        ):
            raise ValueError("milestone evidence gates are not yet implemented")
        return self._store.update_milestone_status(milestone_id, status)

    def escalate_task(self, task_id: str, reason: str) -> Task:
        """Move a task to ESCALATED pending a principal-engineer decision
        (Phase 4E §7). Only the escalated task is affected: unrelated
        engineering continues while the escalation awaits resolution."""
        task = self._store.get_task_or_raise(task_id)
        return self._store.set_task_state(
            task_id,
            TaskState.ESCALATED,
            expected_state=task.state,
            event_payload={"reason": reason},
            severity="warning",
        )

    def resume_task(self, task_id: str) -> Task:
        """Resume an ESCALATED task back to READY (principal resolution
        ``proceed``/``redirect``; Phase 4E §7)."""
        task = self._store.get_task_or_raise(task_id)
        return self._store.set_task_state(
            task_id, TaskState.READY, expected_state=TaskState.ESCALATED
        )

    def create_task(
        self,
        title: str,
        spec: str,
        repo_path: str,
        project_id: Optional[str] = None,
        milestone_id: Optional[str] = None,
        depends_on: Optional[list[str]] = None,
        acceptance_criteria: Optional[list[str]] = None,
        max_attempts: int = 3,
        authorized_files: Optional[list[str]] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> Task:
        """Create a task. With dependencies it starts PENDING_DEPS; without,
        it is immediately READY (dependency resolution is explicit)."""
        if project_id is not None and self._store.get_project(project_id) is None:
            raise KeyError(f"unknown project: {project_id}")
        if milestone_id is not None:
            milestone = self._store.get_milestone(milestone_id)
            if milestone is None:
                raise KeyError(f"unknown milestone: {milestone_id}")
            if project_id != milestone.project_id:
                raise ValueError("milestone must belong to the task project")
        for dep in depends_on or []:
            if self._store.get_task(dep) is None:
                raise KeyError(f"unknown dependency task: {dep}")
        if max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")

        task = Task(
            task_id=f"task-{uuid.uuid4().hex[:12]}",
            project_id=project_id,
            milestone_id=milestone_id,
            title=title,
            spec=spec,
            repo_path=repo_path,
            acceptance_criteria=list(acceptance_criteria or []),
            state=TaskState.PENDING_DEPS,
            max_attempts=max_attempts,
            authorized_files=list(authorized_files or []),
            metadata=dict(metadata or {}),
        )
        self._store.insert_task(task, depends_on=depends_on)
        if not depends_on:
            task = self._store.set_task_state(
                task.task_id, TaskState.READY, expected_state=TaskState.PENDING_DEPS
            )
        return task

    # --------------------------------------------------------- dependencies

    def add_dependency(self, task_id: str, depends_on: str) -> None:
        """Add a dependency edge, rejecting cycles."""
        if self._store.get_task(task_id) is None:
            raise TaskNotFoundError(task_id)
        if self._store.get_task(depends_on) is None:
            raise KeyError(f"unknown dependency task: {depends_on}")
        if task_id == depends_on:
            raise DependencyCycleError(f"task {task_id} cannot depend on itself")
        # A cycle exists iff `task_id` is reachable from `depends_on` through
        # existing dependency edges (edges point task -> its dependencies).
        edges = self._store.all_dependencies()
        adjacency: dict[str, list[str]] = {}
        for src, dst in edges:
            adjacency.setdefault(src, []).append(dst)
        stack = [depends_on]
        seen: set[str] = set()
        while stack:
            node = stack.pop()
            if node == task_id:
                raise DependencyCycleError(
                    f"adding {task_id} -> {depends_on} would create a cycle"
                )
            if node in seen:
                continue
            seen.add(node)
            stack.extend(adjacency.get(node, []))
        self._store.add_dependency(task_id, depends_on)
        self.resolve_ready()

    def resolve_ready(self) -> list[Task]:
        """Move every PENDING_DEPS task whose dependencies are all COMPLETED
        to READY. Returns the tasks transitioned."""
        transitioned: list[Task] = []
        for task in self._store.list_tasks(state=TaskState.PENDING_DEPS):
            deps = self._store.list_dependencies(task.task_id)
            if not deps:
                transitioned.append(
                    self._store.set_task_state(
                        task.task_id, TaskState.READY,
                        expected_state=TaskState.PENDING_DEPS,
                    )
                )
                continue
            satisfied = True
            for dep in deps:
                dep_task = self._store.get_task(dep)
                if dep_task is None or dep_task.state is not TaskState.COMPLETED:
                    satisfied = False
                    break
            if satisfied:
                transitioned.append(
                    self._store.set_task_state(
                        task.task_id, TaskState.READY,
                        expected_state=TaskState.PENDING_DEPS,
                    )
                )
        return transitioned

    # -------------------------------------------------------------- attempts

    def submit_attempt(
        self,
        task_id: str,
        worker_id: Optional[str] = None,
        notes: Optional[str] = None,
    ) -> tuple[Task, TaskAttempt, Job]:
        """Claim a READY task and create its execution job.

        The claim (READY -> QUEUED, guarded by ``expected_state``) and the
        attempt row commit atomically, so two concurrent submitters produce
        exactly one attempt. The job is linked to the task; dispatching it
        is the caller's (service) responsibility.
        """
        task = self._store.get_task_or_raise(task_id)
        claimed = self._store.set_task_state(
            task_id, TaskState.QUEUED, expected_state=TaskState.READY
        )
        attempt_no = len(self._store.list_attempts(task_id)) + 1
        attempt = TaskAttempt(
            attempt_id=f"att-{uuid.uuid4().hex[:12]}",
            task_id=task_id,
            attempt_no=attempt_no,
            state="submitted",
            notes=notes,
        )
        try:
            self._store.insert_attempt(attempt)
        except Exception:
            # Roll the claim back so the task is not stranded QUEUED.
            self._store.set_task_state(
                task_id, TaskState.READY, expected_state=TaskState.QUEUED
            )
            raise
        try:
            job = self._jobs.create_job(
                task=task.spec,
                repo_path=task.repo_path,
                worker_id=worker_id,
                metadata={"task_id": task_id, "attempt_id": attempt.attempt_id},
            )
        except Exception:
            self._store.finish_attempt(
                attempt.attempt_id, "failed",
                error_class="unknown", notes="job creation failed",
            )
            self._store.set_task_state(
                task_id, TaskState.READY, expected_state=TaskState.QUEUED
            )
            raise
        self._jobs.store.set_task_id(job.job_id, task_id)
        self._store.attach_job(attempt.attempt_id, job.job_id)
        # Re-read so callers see the job with its task_id link populated.
        return claimed, attempt, self._jobs.get_job(job.job_id)

    def release_claim(self, task_id: str, attempt_id: str, reason: str) -> None:
        """Release a claimed task whose attempt never executed (crash
        reconciliation or dispatch-setup failure)."""
        self._store.finish_attempt(
            attempt_id, "interrupted", notes=reason
        )
        self._store.set_task_state(
            task_id, TaskState.READY, expected_state=TaskState.QUEUED
        )

    def on_job_finished(self, job_id: str) -> Optional[Task]:
        """Apply a job's terminal outcome to its task. Idempotent: a task
        already past the relevant state is left untouched.

        Mapping (Phase 4A §5.2/§11.4):

        - job COMPLETED -> task AWAITING_REVIEW (never COMPLETED: a finished
          job only makes implementation available for review).
        - job FAILED, ``infrastructure`` -> task READY, attempt budget NOT
          consumed (the outcome is unknown; re-running is not a new attempt).
        - job FAILED, other classes -> attempt budget consumed; READY while
          budget remains, else FAILED_ATTEMPTS.
        - job CANCELLED -> task CANCELLED (no silent resubmission).
        """
        job = self._jobs.get_job(job_id)
        task_id = job.task_id
        if not task_id:
            return None
        task = self._store.get_task(task_id)
        if task is None or task.state in _TASK_DONE_STATES:
            return None
        attempt = self._store.latest_attempt(task_id)

        if job.state is JobState.COMPLETED:
            if attempt is not None and attempt.state == "submitted":
                self._store.finish_attempt(attempt.attempt_id, "succeeded")
            if task.state is TaskState.QUEUED:
                task = self._store.set_task_state(
                    task_id, TaskState.RUNNING, expected_state=TaskState.QUEUED
                )
            if task.state is TaskState.RUNNING:
                return self._store.set_task_state(
                    task_id, TaskState.AWAITING_REVIEW,
                    expected_state=TaskState.RUNNING,
                    event_payload={"job_id": job_id},
                )
            return task

        if job.state is JobState.CANCELLED:
            if attempt is not None and attempt.state == "submitted":
                self._store.finish_attempt(
                    attempt.attempt_id, "interrupted", notes="job cancelled"
                )
            if task.state in (TaskState.QUEUED, TaskState.RUNNING):
                return self._store.set_task_state(
                    task_id, TaskState.CANCELLED,
                    event_payload={"job_id": job_id, "reason": "job cancelled"},
                )
            return task

        if job.state is JobState.FAILED:
            error_class = job.error_class or "unknown"
            if attempt is not None and attempt.state == "submitted":
                self._store.finish_attempt(
                    attempt.attempt_id, "failed",
                    error_class=error_class, notes=(job.error or "")[:200],
                )
            if error_class == ERROR_CLASS_INFRASTRUCTURE:
                # Infrastructure interruption: retry without consuming budget.
                target_state = TaskState.READY
                delta = 0
            else:
                remaining = task.max_attempts - (task.attempts_used + 1)
                target_state = (
                    TaskState.FAILED_ATTEMPTS if remaining <= 0 else TaskState.READY
                )
                delta = 1
            if task.state in (TaskState.QUEUED, TaskState.RUNNING):
                return self._store.set_task_state(
                    task_id, target_state,
                    expected_state=task.state,
                    attempts_used_delta=delta,
                    event_payload={"job_id": job_id, "error_class": error_class},
                    severity="warning" if target_state is TaskState.FAILED_ATTEMPTS else "info",
                )
            return task

        return task

    # ------------------------------------------- review / integration gate

    def record_review(
        self,
        task_id: str,
        reviewer: str,
        verdict: str,
        findings: Optional[str] = None,
        attempt_id: Optional[str] = None,
    ) -> Review:
        """Record a review verdict and apply its task transition.

        ``approve`` -> AWAITING_INTEGRATION, ``changes`` -> CHANGES_REQUESTED,
        ``reject`` -> CANCELLED. No verdict reaches COMPLETED: integration is
        a separate, explicit decision (Phase 4B brief §4/§9).
        """
        if verdict not in ("approve", "changes", "reject"):
            raise ValueError(f"unknown review verdict: {verdict!r}")
        task = self._store.get_task_or_raise(task_id)
        if task.state is not TaskState.AWAITING_REVIEW:
            raise InvalidTaskTransitionError(
                task_id, task.state, TaskState.AWAITING_REVIEW
            )
        review = Review(
            review_id=f"rev-{uuid.uuid4().hex[:12]}",
            task_id=task_id,
            attempt_id=attempt_id,
            reviewer=reviewer,
            verdict=verdict,
            findings=findings,
        )
        self._store.insert_review(review)
        target = {
            "approve": TaskState.AWAITING_INTEGRATION,
            "changes": TaskState.CHANGES_REQUESTED,
            "reject": TaskState.CANCELLED,
        }[verdict]
        self._store.set_task_state(
            task_id, target,
            expected_state=TaskState.AWAITING_REVIEW,
            event_payload={"review_id": review.review_id, "verdict": verdict},
        )
        if verdict == "changes":
            # Changes-requested flows straight back into the ready pool so a
            # corrected re-delegation can claim it immediately.
            self._store.set_task_state(
                task_id, TaskState.READY,
                expected_state=TaskState.CHANGES_REQUESTED,
                event_payload={"via": "changes_requested"},
            )
        return review

    def record_integration(
        self,
        task_id: str,
        status: str,
        decided_by: str,
        branch: Optional[str] = None,
        base: Optional[str] = None,
        merged_commit: Optional[str] = None,
        conflict_notes: Optional[str] = None,
        rejection_reason: Optional[str] = None,
    ) -> Integration:
        """Record the explicit integration decision and apply its transition.

        ``merged`` -> COMPLETED (the only path to task completion),
        ``conflict`` -> ESCALATED, ``rejected``/``skipped`` -> CANCELLED.
        The runtime records decisions; it never executes git merges itself
        (Phase 4A §14).

        Record-only vs. landed (Phase 4F.4, DD-2): rows created here carry
        ``merged_commit=None`` — the decision is recorded, but no Git
        integration was executed by the runtime (in manual integration mode
        the reviewer merges by hand, outside the system). Executor-finalized
        rows (``finalize_integration``) carry ``merged_commit`` landing
        evidence plus verification. A record-only ``merged`` row is therefore
        never evidence that code was landed: it is excluded from the
        ``tasks.integrated`` metric and must not be reported as a landed
        integration. The task reaching COMPLETED here marks the *decision
        boundary*, not a Git landing.
        """
        if status not in ("merged", "conflict", "rejected", "skipped"):
            raise ValueError(f"unknown integration status: {status!r}")
        task = self._store.get_task_or_raise(task_id)
        if task.state is not TaskState.AWAITING_INTEGRATION:
            raise InvalidTaskTransitionError(
                task_id, task.state, TaskState.AWAITING_INTEGRATION
            )
        integration = Integration(
            integration_id=f"int-{uuid.uuid4().hex[:12]}",
            task_id=task_id,
            status=status,
            branch=branch,
            base=base,
            merged_commit=merged_commit,
            conflict_notes=conflict_notes,
            rejection_reason=rejection_reason,
            decided_by=decided_by,
        )
        self._store.insert_integration(integration)
        target = {
            "merged": TaskState.COMPLETED,
            "conflict": TaskState.ESCALATED,
            "rejected": TaskState.CANCELLED,
            "skipped": TaskState.CANCELLED,
        }[status]
        self._store.set_task_state(
            task_id, target,
            expected_state=TaskState.AWAITING_INTEGRATION,
            event_payload={
                "integration_id": integration.integration_id,
                "status": status,
            },
            severity="warning" if status == "conflict" else "info",
        )
        if status in ("merged", "skipped"):
            # Completing a task unblocks its dependents.
            self.resolve_ready()
        return integration

    # ------------------------------------------------- integration requests
    # Phase 4F.2: the safe Git integration executor separates the *request*
    # (a durable, idempotent row) from its *execution* (staging merge,
    # verification, landing). ``record_integration`` above remains the
    # record-only path for decisions the operator executes by hand; these
    # methods back the executor's request lifecycle.

    def request_integration(
        self,
        task_id: str,
        *,
        decided_by: str,
        branch: Optional[str] = None,
        base: Optional[str] = None,
        target_branch: Optional[str] = None,
        worker_commit: Optional[str] = None,
        review_ref: Optional[str] = None,
        authorization: Optional[dict[str, Any]] = None,
    ) -> Integration:
        """Create (or return the existing) open integration request.

        Idempotent per task: a task already carrying a ``requested`` row
        returns that row instead of a duplicate, so event redelivery or a
        retried decision can never queue the same integration twice. The
        task must be AWAITING_INTEGRATION; the request does not change task
        state — only execution finalizes it.
        """
        existing = self._store.find_pending_integration(task_id)
        if existing is not None:
            return existing
        task = self._store.get_task_or_raise(task_id)
        if task.state is not TaskState.AWAITING_INTEGRATION:
            raise InvalidTaskTransitionError(
                task_id, task.state, TaskState.AWAITING_INTEGRATION
            )
        integration = Integration(
            integration_id=f"int-{uuid.uuid4().hex[:12]}",
            task_id=task_id,
            status="requested",
            branch=branch,
            base=base,
            decided_by=decided_by,
            target_branch=target_branch,
            worker_commit=worker_commit,
            review_ref=review_ref,
            authorization=dict(authorization) if authorization else None,
        )
        self._store.insert_integration(integration)
        return integration

    def finalize_integration(
        self,
        integration_id: str,
        *,
        status: str,
        merged_commit: Optional[str] = None,
        conflict_notes: Optional[str] = None,
        rejection_reason: Optional[str] = None,
        verification: Optional[dict[str, Any]] = None,
        failure_class: Optional[str] = None,
        rollback_ref: Optional[str] = None,
    ) -> Integration:
        """Apply the executor's terminal outcome to a ``requested`` row.

        Terminal statuses: ``merged`` -> COMPLETED, and every failure
        (``conflict``, ``verification_failed``, ``failed``) -> ESCALATED.
        The executor never cancels a task and never silently resolves a
        failure: each one asks for engineering judgment. Finalizing a row
        that is already terminal is a no-op returning the stored record
        (duplicate-prevention after redelivery or restart).
        """
        if status not in ("merged", "conflict", "verification_failed", "failed"):
            raise ValueError(f"unknown integration outcome: {status!r}")
        integration = self._store.get_integration_by_id(integration_id)
        if integration is None:
            raise TaskNotFoundError(integration_id)
        if integration.status != "requested":
            return integration
        task = self._store.get_task_or_raise(integration.task_id)
        if task.state is not TaskState.AWAITING_INTEGRATION:
            # The task left the integration gate (e.g. cancelled by an
            # operator) while the request was open: refuse to finalize
            # rather than force a transition the state machine forbids.
            raise InvalidTaskTransitionError(
                integration.task_id, task.state, TaskState.AWAITING_INTEGRATION
            )
        updates: dict[str, Any] = {"status": status}
        if merged_commit is not None:
            updates["merged_commit"] = merged_commit
        if conflict_notes is not None:
            updates["conflict_notes"] = conflict_notes
        if rejection_reason is not None:
            updates["rejection_reason"] = rejection_reason
        if verification is not None:
            updates["verification"] = verification
        if failure_class is not None:
            updates["failure_class"] = failure_class
        if rollback_ref is not None:
            updates["rollback_ref"] = rollback_ref
        self._store.update_integration_row(integration_id, updates)
        target = TaskState.COMPLETED if status == "merged" else TaskState.ESCALATED
        self._store.set_task_state(
            integration.task_id, target,
            expected_state=TaskState.AWAITING_INTEGRATION,
            event_payload={
                "integration_id": integration_id,
                "status": status,
                "failure_class": failure_class,
            },
            severity="info" if status == "merged" else "warning",
        )
        if status == "merged":
            # Completing a task unblocks its dependents; their next worktree
            # is created from the updated target branch, so dependents
            # receive the integrated baseline.
            self.resolve_ready()
        return self._store.get_integration_by_id(integration_id) or integration

    # ------------------------------------------------------------ blocking

    def block_task(self, task_id: str, reason: str) -> Task:
        task = self._store.get_task_or_raise(task_id)
        return self._store.set_task_state(
            task_id, TaskState.BLOCKED,
            expected_state=task.state,
            event_payload={"reason": reason},
        )

    def unblock_task(self, task_id: str) -> Task:
        return self._store.set_task_state(
            task_id, TaskState.READY, expected_state=TaskState.BLOCKED
        )

    def cancel_task(self, task_id: str, reason: str = "cancelled") -> Task:
        task = self._store.get_task_or_raise(task_id)
        if task.state in _TASK_DONE_STATES:
            return task
        return self._store.set_task_state(
            task_id, TaskState.CANCELLED,
            expected_state=task.state,
            event_payload={"reason": reason},
        )

    # ----------------------------------------------------------- crash repair

    def reconcile_tasks(self) -> dict[str, int]:
        """Repair task-layer inconsistencies left by a crash (Phase 4B §4).

        - QUEUED tasks whose latest attempt has no job (claim committed, job
          creation never happened): release the claim back to READY.
        - QUEUED tasks whose attempt's job reached a terminal state without
          the task transitioning (crash between job completion and the
          task hook): re-apply :meth:`on_job_finished`.

        Returns counts keyed by outcome. Called at service startup after
        job recovery.
        """
        counts = {"released": 0, "replayed": 0}
        for task in self._store.list_tasks(state=TaskState.QUEUED):
            attempt = self._store.latest_attempt(task.task_id)
            if attempt is None or attempt.job_id is None:
                if attempt is not None:
                    self.release_claim(
                        task.task_id, attempt.attempt_id,
                        "crash reconciliation: attempt never received a job",
                    )
                else:
                    self._store.set_task_state(
                        task.task_id, TaskState.READY,
                        expected_state=TaskState.QUEUED,
                    )
                counts["released"] += 1
                continue
            job = self._jobs.store.get_job(attempt.job_id)
            if job is not None and job.state in _JOB_DONE_STATES:
                self.on_job_finished(job.job_id)
                counts["replayed"] += 1
        return counts

    # -------------------------------------------------------------- queries

    def get_task(self, task_id: str) -> Optional[Task]:
        return self._store.get_task(task_id)

    def list_tasks(
        self,
        project_id: Optional[str] = None,
        state: Optional[TaskState] = None,
    ) -> list[Task]:
        return self._store.list_tasks(project_id=project_id, state=state)


#: Task states where no further job-outcome mapping applies.
_TASK_DONE_STATES = frozenset(
    {TaskState.COMPLETED, TaskState.CANCELLED}
)

#: Job states that are terminal for crash-reconciliation replay.
_JOB_DONE_STATES = frozenset(
    {JobState.COMPLETED, JobState.FAILED, JobState.CANCELLED}
)
