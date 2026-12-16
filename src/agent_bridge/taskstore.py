"""SQLite persistence for the durable engineering task layer (Phase 4B).

Cooperates with :class:`~agent_bridge.storage.JobStore` on its *same*
connection and lock so task-state changes and their event-log rows commit
atomically (Phase 4A §8.2): a transition can never succeed without its event,
and a rolled-back transition can never leave an event behind.

Only :class:`~agent_bridge.tasks.TaskManager` drives transitions through
here; this module owns SQL, transition validation, and event emission.
"""

from __future__ import annotations

import json
import threading
import uuid
from typing import Any, Optional

from .models import (
    Integration,
    Milestone,
    Project,
    Review,
    Task,
    TaskAttempt,
    TaskState,
    is_valid_task_transition,
    utc_now,
)


class TaskNotFoundError(KeyError):
    """Raised when a task id does not exist."""

    def __init__(self, task_id: str) -> None:
        self.task_id = task_id
        super().__init__(f"unknown task: {task_id}")


class InvalidTaskTransitionError(Exception):
    """Raised when a task transition is not allowed."""

    def __init__(self, task_id: str, current: TaskState, target: TaskState) -> None:
        self.task_id = task_id
        self.current = current
        self.target = target
        super().__init__(
            f"invalid task transition for {task_id}: "
            f"{current.value} -> {target.value}"
        )


class TaskConflictError(Exception):
    """Raised when a task is not in the state the caller expected.

    The optimistic-concurrency guard: two consumers racing to claim the same
    task find exactly one winner (Phase 4B brief §8).
    """

    def __init__(self, task_id: str, actual: TaskState, expected: TaskState) -> None:
        self.task_id = task_id
        self.actual = actual
        self.expected = expected
        super().__init__(
            f"task {task_id} is in state {actual.value}; expected {expected.value}"
        )


#: Task target state -> event kind (Phase 4A §8.2 taxonomy plus the
#: ``task.created``/``task.running`` additions required to cover creation
#: and execution-start, documented as a 4B deviation).
TASK_EVENT_KINDS: dict[TaskState, str] = {
    TaskState.READY: "task.ready",
    TaskState.QUEUED: "task.queued",
    TaskState.RUNNING: "task.running",
    TaskState.AWAITING_REVIEW: "task.review_requested",
    TaskState.CHANGES_REQUESTED: "task.changes_requested",
    TaskState.AWAITING_INTEGRATION: "task.integration_pending",
    TaskState.COMPLETED: "task.completed",
    TaskState.FAILED_ATTEMPTS: "task.failed_attempts",
    TaskState.BLOCKED: "task.blocked",
    TaskState.ESCALATED: "task.escalated",
    TaskState.CANCELLED: "task.cancelled",
}


class TaskStore:
    """Persistence for projects, milestones, tasks, deps, attempts, reviews,
    and integrations. Shares the JobStore connection/lock."""

    def __init__(self, store) -> None:  # JobStore — imported lazily by type
        self._store = store

    # ------------------------------------------------------------ internals

    @property
    def _conn(self):
        return self._store.connection

    @property
    def _lock(self) -> threading.RLock:
        return self._store.lock

    # ------------------------------------------------------------- projects

    def insert_project(self, project: Project) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO projects (
                    project_id, name, repo_path, metadata, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    project.project_id,
                    project.name,
                    project.repo_path,
                    json.dumps(project.metadata),
                    project.created_at,
                ),
            )
            self._conn.commit()

    def get_project(self, project_id: str) -> Optional[Project]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM projects WHERE project_id = ?", (project_id,)
            ).fetchone()
        return self._row_to_project(row) if row is not None else None

    def list_projects(self) -> list[Project]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM projects ORDER BY created_at DESC"
            ).fetchall()
        return [self._row_to_project(row) for row in rows]

    def update_project_metadata(
        self, project_id: str, updates: dict[str, Any]
    ) -> Optional[Project]:
        """Merge ``updates`` into a project's metadata JSON. Returns the
        updated project, or None if the project does not exist (Phase 4D:
        orchestration mode lives in ``metadata.orchestration_mode``)."""
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            if self._conn.execute(
                "SELECT 1 FROM milestones WHERE project_id = ? AND lifecycle = 'v2' LIMIT 1", (project_id,),
            ).fetchone():
                raise PermissionError("project settings for V2 require the authenticated workflow")
            row = self._conn.execute(
                "SELECT * FROM projects WHERE project_id = ?", (project_id,)
            ).fetchone()
            if row is None:
                return None
            metadata = json.loads(row["metadata"] or "{}")
            if "execution_revision" in metadata and any(key.startswith("execution_") for key in updates):
                raise PermissionError("project execution requires the authenticated workflow")
            metadata.update(updates)
            self._conn.execute(
                "UPDATE projects SET metadata = ? WHERE project_id = ?",
                (json.dumps(metadata), project_id),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM projects WHERE project_id = ?", (project_id,)
            ).fetchone()
        return self._row_to_project(row)

    # ----------------------------------------------------------- milestones

    def insert_milestone(self, milestone: Milestone) -> None:
        raise PermissionError("new milestones require the authenticated V2 workflow")

    def get_milestone(self, milestone_id: str) -> Optional[Milestone]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM milestones WHERE milestone_id = ?", (milestone_id,)
            ).fetchone()
        return self._row_to_milestone(row) if row is not None else None

    def list_milestones(self, project_id: Optional[str] = None) -> list[Milestone]:
        """Milestones for a project (or all projects), oldest first."""
        query = "SELECT * FROM milestones"
        params: list[Any] = []
        if project_id is not None:
            query += " WHERE project_id = ?"
            params.append(project_id)
        query += " ORDER BY created_at ASC"
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [self._row_to_milestone(row) for row in rows]

    def update_milestone_status(self, milestone_id: str, status: str) -> Milestone:
        """Set a milestone's lifecycle status (Phase 4E acceptance gate).
        Raises :class:`KeyError` for an unknown milestone."""
        if status not in {"draft", "approved", "active", "done"}:
            raise ValueError("invalid legacy milestone status")
        with self._lock, self._conn:
            cur = self._conn.execute(
                """UPDATE milestones SET status = ? WHERE milestone_id = ? AND lifecycle = 'legacy'
                   AND (? != 'done' OR (
                       (required_deliverables IS NULL OR required_deliverables = '[]')
                       AND (verification_requirements IS NULL OR verification_requirements = '[]')
                       AND (acceptance_policy IS NULL OR acceptance_policy = 'manual')
                   ))""",
                (status, milestone_id, status),
            )
            if cur.rowcount == 0:
                existing = self._conn.execute(
                    "SELECT lifecycle FROM milestones WHERE milestone_id = ?", (milestone_id,)
                ).fetchone()
                if existing is None:
                    raise KeyError(f"unknown milestone: {milestone_id}")
                if existing["lifecycle"] != "legacy":
                    raise PermissionError("V2 milestone requires the authenticated workflow")
                raise ValueError("milestone evidence gates are not yet implemented")
            row = self._conn.execute(
                "SELECT * FROM milestones WHERE milestone_id = ?",
                (milestone_id,),
            ).fetchone()
        return self._row_to_milestone(row)

    # ----------------------------------------------------------------- tasks

    def is_v2_task(self, task_id: str) -> bool:
        with self._lock:
            return self._conn.execute(
                "SELECT 1 FROM tasks t JOIN milestones m ON t.milestone_id = m.milestone_id "
                "WHERE t.task_id = ? AND m.lifecycle = 'v2'", (task_id,),
            ).fetchone() is not None

    def require_legacy_task(self, *task_ids: str) -> None:
        if any(self.is_v2_task(task_id) for task_id in task_ids):
            raise PermissionError("V2 task requires the authenticated workflow")

    def insert_task(self, task: Task, depends_on: Optional[list[str]] = None) -> None:
        """Insert a task row plus its dependency edges (one transaction)."""
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            if task.milestone_id is not None or self._conn.execute(
                "SELECT 1 FROM milestones WHERE project_id = ? AND lifecycle = 'v2' LIMIT 1",
                (task.project_id,),
            ).fetchone():
                raise PermissionError("new milestone work requires the authenticated V2 workflow")
            self.require_legacy_task(*(depends_on or []))
            self._conn.execute(
                """
                INSERT INTO tasks (
                    task_id, project_id, milestone_id, title, spec, repo_path,
                    acceptance_criteria, state, max_attempts, attempts_used,
                    authorized_files, metadata, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task.task_id,
                    task.project_id,
                    task.milestone_id,
                    task.title,
                    task.spec,
                    task.repo_path,
                    json.dumps(task.acceptance_criteria),
                    task.state.value,
                    task.max_attempts,
                    task.attempts_used,
                    json.dumps(task.authorized_files) if task.authorized_files else None,
                    json.dumps(task.metadata),
                    task.created_at,
                    task.updated_at,
                ),
            )
            for dep in depends_on or []:
                self._conn.execute(
                    """
                    INSERT INTO task_deps (task_id, depends_on, on_event)
                    VALUES (?, ?, 'completed')
                    """,
                    (task.task_id, dep),
                )
            self._store._insert_event(
                kind="task.created",
                entity_type="task",
                entity_id=task.task_id,
                payload={
                    "title": task.title,
                    "state": task.state.value,
                    "depends_on": list(depends_on or []),
                },
                project_id=task.project_id,
            )

    def get_task(self, task_id: str) -> Optional[Task]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
        return self._row_to_task(row) if row is not None else None

    def get_task_or_raise(self, task_id: str) -> Task:
        task = self.get_task(task_id)
        if task is None:
            raise TaskNotFoundError(task_id)
        return task

    def list_tasks(
        self,
        project_id: Optional[str] = None,
        state: Optional[TaskState] = None,
    ) -> list[Task]:
        query = "SELECT * FROM tasks"
        clauses: list[str] = []
        params: list[Any] = []
        if project_id is not None:
            clauses.append("project_id = ?")
            params.append(project_id)
        if state is not None:
            clauses.append("state = ?")
            params.append(state.value)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY created_at DESC"
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [self._row_to_task(row) for row in rows]

    def set_task_state(
        self,
        task_id: str,
        target: TaskState,
        *,
        expected_state: Optional[TaskState] = None,
        attempts_used_delta: int = 0,
        event_payload: Optional[dict[str, Any]] = None,
        severity: str = "info",
    ) -> Task:
        """Atomically transition a task, emitting its event in the same
        transaction.

        ``expected_state`` is the optimistic-concurrency guard: when given and
        the task is not actually in that state, a :class:`TaskConflictError`
        is raised and nothing is written. Only the TaskManager should call
        this; transitions are validated against
        :data:`~agent_bridge.models.ALLOWED_TASK_TRANSITIONS`.
        """
        with self._lock:
            self.require_legacy_task(task_id)
            row = self._conn.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            if row is None:
                raise TaskNotFoundError(task_id)
            current = TaskState(row["state"])
            if expected_state is not None and current is not expected_state:
                raise TaskConflictError(task_id, current, expected_state)
            if not is_valid_task_transition(current, target):
                raise InvalidTaskTransitionError(task_id, current, target)
            self._conn.execute(
                """
                UPDATE tasks
                SET state = ?, attempts_used = attempts_used + ?, updated_at = ?
                WHERE task_id = ?
                """,
                (target.value, attempts_used_delta, utc_now(), task_id),
            )
            self._store._insert_event(
                kind=TASK_EVENT_KINDS[target],
                entity_type="task",
                entity_id=task_id,
                payload={
                    "from": current.value,
                    "to": target.value,
                    **(event_payload or {}),
                },
                project_id=row["project_id"],
                severity=severity,
            )
            self._conn.commit()
            updated = self._conn.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            return self._row_to_task(updated)  # type: ignore[arg-type]

    # ---------------------------------------------------------- dependencies

    def add_dependency(self, task_id: str, depends_on: str) -> None:
        with self._lock:
            self.require_legacy_task(task_id, depends_on)
            self._conn.execute(
                """
                INSERT INTO task_deps (task_id, depends_on, on_event)
                VALUES (?, ?, 'completed')
                """,
                (task_id, depends_on),
            )
            self._conn.commit()

    def list_dependencies(self, task_id: str) -> list[str]:
        """Ids of tasks ``task_id`` depends on."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT depends_on FROM task_deps WHERE task_id = ?", (task_id,)
            ).fetchall()
        return [row[0] for row in rows]

    def list_dependents(self, task_id: str) -> list[str]:
        """Ids of tasks that depend on ``task_id``."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT task_id FROM task_deps WHERE depends_on = ?", (task_id,)
            ).fetchall()
        return [row[0] for row in rows]

    def all_dependencies(self) -> list[tuple[str, str]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT task_id, depends_on FROM task_deps"
            ).fetchall()
        return [(row[0], row[1]) for row in rows]

    # -------------------------------------------------------------- attempts

    def insert_attempt(self, attempt: TaskAttempt) -> None:
        with self._lock:
            self.require_legacy_task(attempt.task_id)
            self._conn.execute(
                """
                INSERT INTO task_attempts (
                    attempt_id, task_id, attempt_no, job_id, state,
                    error_class, notes, created_at, ended_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    attempt.attempt_id,
                    attempt.task_id,
                    attempt.attempt_no,
                    attempt.job_id,
                    attempt.state,
                    attempt.error_class,
                    attempt.notes,
                    attempt.created_at,
                    attempt.ended_at,
                ),
            )
            self._conn.commit()

    def get_attempt(self, attempt_id: str) -> Optional[TaskAttempt]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM task_attempts WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
        return self._row_to_attempt(row) if row is not None else None

    def list_attempts(self, task_id: str) -> list[TaskAttempt]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM task_attempts WHERE task_id = ? ORDER BY attempt_no ASC",
                (task_id,),
            ).fetchall()
        return [self._row_to_attempt(row) for row in rows]

    def latest_attempt(self, task_id: str) -> Optional[TaskAttempt]:
        attempts = self.list_attempts(task_id)
        return attempts[-1] if attempts else None

    def attach_job(self, attempt_id: str, job_id: str) -> None:
        with self._lock:
            attempt = self.get_attempt(attempt_id)
            if attempt is not None:
                self.require_legacy_task(attempt.task_id)
            cur = self._conn.execute(
                "UPDATE task_attempts SET job_id = ? WHERE attempt_id = ?",
                (job_id, attempt_id),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                raise KeyError(f"unknown attempt: {attempt_id}")

    def finish_attempt(
        self,
        attempt_id: str,
        state: str,
        *,
        error_class: Optional[str] = None,
        notes: Optional[str] = None,
    ) -> None:
        with self._lock:
            attempt = self.get_attempt(attempt_id)
            if attempt is not None:
                self.require_legacy_task(attempt.task_id)
            cur = self._conn.execute(
                """
                UPDATE task_attempts
                SET state = ?, error_class = ?, notes = ?, ended_at = ?
                WHERE attempt_id = ?
                """,
                (state, error_class, notes, utc_now(), attempt_id),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                raise KeyError(f"unknown attempt: {attempt_id}")

    # --------------------------------------------------------------- reviews

    def insert_review(self, review: Review) -> None:
        with self._lock:
            self.require_legacy_task(review.task_id)
            self._conn.execute(
                """
                INSERT INTO reviews (
                    review_id, task_id, attempt_id, reviewer, verdict,
                    findings, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    review.review_id,
                    review.task_id,
                    review.attempt_id,
                    review.reviewer,
                    review.verdict,
                    review.findings,
                    review.created_at,
                ),
            )
            self._conn.commit()

    def list_reviews(self, task_id: str) -> list[Review]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM reviews WHERE task_id = ? ORDER BY created_at ASC",
                (task_id,),
            ).fetchall()
        return [
            Review(
                review_id=row["review_id"],
                task_id=row["task_id"],
                attempt_id=row["attempt_id"],
                reviewer=row["reviewer"],
                verdict=row["verdict"],
                findings=row["findings"],
                created_at=row["created_at"],
            )
            for row in rows
        ]

    # --------------------------------------------------------- integrations

    def insert_integration(self, integration: Integration) -> None:
        with self._lock:
            self.require_legacy_task(integration.task_id)
            self._conn.execute(
                """
                INSERT INTO integrations (
                    integration_id, task_id, status, branch, base,
                    merged_commit, conflict_notes, rejection_reason,
                    decided_by, created_at,
                    worker_commit, target_branch, review_ref,
                    authorization, verification, failure_class, rollback_ref
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    integration.integration_id,
                    integration.task_id,
                    integration.status,
                    integration.branch,
                    integration.base,
                    integration.merged_commit,
                    integration.conflict_notes,
                    integration.rejection_reason,
                    integration.decided_by,
                    integration.created_at,
                    integration.worker_commit,
                    integration.target_branch,
                    integration.review_ref,
                    json.dumps(integration.authorization)
                    if integration.authorization is not None
                    else None,
                    json.dumps(integration.verification)
                    if integration.verification is not None
                    else None,
                    integration.failure_class,
                    integration.rollback_ref,
                ),
            )
            self._conn.commit()

    def get_integration(self, task_id: str) -> Optional[Integration]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM integrations WHERE task_id = ? "
                "ORDER BY created_at DESC LIMIT 1",
                (task_id,),
            ).fetchone()
        return self._row_to_integration(row) if row is not None else None

    def get_integration_by_id(self, integration_id: str) -> Optional[Integration]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM integrations WHERE integration_id = ?",
                (integration_id,),
            ).fetchone()
        return self._row_to_integration(row) if row is not None else None

    def find_pending_integration(self, task_id: str) -> Optional[Integration]:
        """The open (``requested``) integration request for a task, if any."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM integrations WHERE task_id = ? "
                "AND status = 'requested' ORDER BY created_at DESC LIMIT 1",
                (task_id,),
            ).fetchone()
        return self._row_to_integration(row) if row is not None else None

    def list_integrations(
        self,
        status: Optional[str] = None,
        task_id: Optional[str] = None,
        project_id: Optional[str] = None,
        limit: int = 100,
    ) -> list[Integration]:
        """Integration records, newest first, with optional filters.

        ``project_id`` filters via the task's project (JOIN); it is the
        operator-visibility path for integration status.
        """
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("i.status = ?")
            params.append(status)
        if task_id is not None:
            clauses.append("i.task_id = ?")
            params.append(task_id)
        if project_id is not None:
            clauses.append("t.project_id = ?")
            params.append(project_id)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                "SELECT i.* FROM integrations i "
                "JOIN tasks t ON t.task_id = i.task_id"
                f"{where} ORDER BY i.created_at DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
        return [self._row_to_integration(row) for row in rows]

    def update_integration_row(
        self, integration_id: str, updates: dict[str, Any]
    ) -> None:
        """In-place update of integration columns (executor finalize path).

        Only known columns may be updated; ``status`` transitions are the
        caller's responsibility (TaskManager.finalize_integration guards
        them against the task state machine).
        """
        allowed = {
            "status",
            "branch",
            "base",
            "merged_commit",
            "conflict_notes",
            "rejection_reason",
            "worker_commit",
            "target_branch",
            "review_ref",
            "authorization",
            "verification",
            "failure_class",
            "rollback_ref",
        }
        unknown = set(updates) - allowed
        if unknown:
            raise ValueError(
                f"cannot update integration columns: {sorted(unknown)}"
            )
        if not updates:
            return
        assignments = ", ".join(f"{col} = ?" for col in updates)
        values = [
            json.dumps(value) if isinstance(value, (dict, list)) else value
            for value in updates.values()
        ]
        with self._lock:
            integration = self.get_integration_by_id(integration_id)
            if integration is not None:
                self.require_legacy_task(integration.task_id)
            self._conn.execute(
                f"UPDATE integrations SET {assignments} WHERE integration_id = ?",
                (*values, integration_id),
            )
            self._conn.commit()

    # -------------------------------------------------------------- rows->models

    @staticmethod
    def _row_to_project(row) -> Project:
        return Project(
            project_id=row["project_id"],
            name=row["name"],
            repo_path=row["repo_path"],
            metadata=json.loads(row["metadata"] or "{}"),
            created_at=row["created_at"],
        )

    @staticmethod
    def _row_to_milestone(row) -> Milestone:
        """Build a :class:`Milestone` from a ``milestones`` row.

        Phase A additive columns are nullable; pre-migration rows carry NULL
        and read the safe legacy defaults (``objective=None``, empty lists,
        ``owner=None``, ``acceptance_policy="manual"``, ``priority=None``).
        The migration guarantees the columns exist, so they are read directly
        (matching :meth:`_row_to_task`).
        """
        return Milestone(
            milestone_id=row["milestone_id"],
            project_id=row["project_id"],
            title=row["title"],
            plan_ref=row["plan_ref"],
            status=row["status"],
            lifecycle=row["lifecycle"],
            revision=row["revision"],
            updated_at=row["updated_at"],
            objective=row["objective"],
            scope=json.loads(row["scope"]) if row["scope"] else [],
            exclusions=json.loads(row["exclusions"]) if row["exclusions"] else [],
            owner=row["owner"],
            acceptance_policy=row["acceptance_policy"] or "manual",
            priority=row["priority"],
            required_deliverables=json.loads(row["required_deliverables"])
            if row["required_deliverables"]
            else [],
            verification_requirements=json.loads(row["verification_requirements"])
            if row["verification_requirements"]
            else [],
            created_at=row["created_at"],
        )

    @staticmethod
    def _row_to_task(row) -> Task:
        return Task(
            task_id=row["task_id"],
            project_id=row["project_id"],
            milestone_id=row["milestone_id"],
            title=row["title"],
            spec=row["spec"],
            repo_path=row["repo_path"],
            acceptance_criteria=json.loads(row["acceptance_criteria"] or "[]"),
            state=TaskState(row["state"]),
            max_attempts=row["max_attempts"],
            attempts_used=row["attempts_used"],
            authorized_files=json.loads(row["authorized_files"])
            if row["authorized_files"]
            else [],
            metadata=json.loads(row["metadata"] or "{}"),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _row_to_attempt(row) -> TaskAttempt:
        return TaskAttempt(
            attempt_id=row["attempt_id"],
            task_id=row["task_id"],
            attempt_no=row["attempt_no"],
            job_id=row["job_id"],
            state=row["state"],
            error_class=row["error_class"],
            notes=row["notes"],
            created_at=row["created_at"],
            ended_at=row["ended_at"],
        )

    @staticmethod
    def _row_to_integration(row) -> Integration:
        keys = row.keys()

        def _json_col(name: str) -> Optional[Any]:
            if name not in keys or row[name] is None:
                return None
            try:
                return json.loads(row[name])
            except (TypeError, ValueError):
                return None

        return Integration(
            integration_id=row["integration_id"],
            task_id=row["task_id"],
            status=row["status"],
            branch=row["branch"],
            base=row["base"],
            merged_commit=row["merged_commit"],
            conflict_notes=row["conflict_notes"],
            rejection_reason=row["rejection_reason"],
            decided_by=row["decided_by"],
            created_at=row["created_at"],
            worker_commit=row["worker_commit"] if "worker_commit" in keys else None,
            target_branch=row["target_branch"] if "target_branch" in keys else None,
            review_ref=row["review_ref"] if "review_ref" in keys else None,
            authorization=_json_col("authorization"),
            verification=_json_col("verification"),
            failure_class=row["failure_class"] if "failure_class" in keys else None,
            rollback_ref=row["rollback_ref"] if "rollback_ref" in keys else None,
        )
