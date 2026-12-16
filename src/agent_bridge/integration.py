"""Safe Git integration executor (Phase 4F.2).

Phase 4D/4E separated integration *approval* from integration *execution*:
the runtime records decisions and never merges. This module closes that gap
with the smallest reliable executor: an explicitly authorized, evidence-bound
merge of one reviewed worker result into the repository's target branch,
performed entirely in a detached staging worktree and landed without ever
pushing to a remote.

Deterministic guarantees:

- **Evidence-bound**: the merged commit is the exact worker commit of the
  latest attempt, bound to an approving review recorded for that attempt
  (stale approvals — reviews from older attempts — are rejected); the base
  must be an ancestor of the worker commit; the repository identity must
  match the task, job, and worktree records.
- **Non-destructive**: the worker's worktree and branch are never touched;
  the operator's checked-out worktree must be clean and is only ever
  fast-forwarded; merges happen in a disposable detached staging worktree;
  the pre-merge target tip is recorded as a rollback reference.
- **Verified**: when the project configures ``verification_command`` it is
  run in the staging worktree before landing; a failing or timed-out
  verification preserves the staging evidence and escalates instead of
  landing.
- **Fail-closed verification for autonomous integration** (Phase 4F.4,
  DD-2): for projects with ``autonomous_integration`` enabled, the target
  branch never advances unless verification actually ran and passed against
  the exact staged merge result. A missing or invalid ``verification_command``
  refuses the integration *before* staging; failed, timed-out, unrunnable,
  or unbound verification evidence refuses it before landing. A manager's
  textual assertion is never verification evidence. Manual integrations on
  non-autonomous projects keep the Phase 4F.2 policy (verification optional;
  the operator owns the risk).
- **Idempotent**: requests are durable rows; re-execution after a restart
  detects an already-contained worker commit and finalizes instead of
  re-merging; a task can carry at most one open request.
- **Serialized**: one executor instance runs one integration at a time
  (the daemon is additionally the single lease owner of the store).
- **Never pushes**: no code path in this module invokes ``git push`` or
  modifies any remote.

Every failure finalizes the request with a classification
(``conflict``, ``verification``, ``precheck``, ``authorization``,
``landing``, ``infrastructure``) and escalates the task for engineering
judgment; nothing is silently resolved.
"""

from __future__ import annotations

import logging
import os
import shlex
import subprocess
import tempfile
import threading
from typing import Any, Optional

from .manager.integration_auth import IntegrationAuthError, IntegrationAuthPolicy
from .models import Integration, JobState, TaskState
from .taskstore import InvalidTaskTransitionError, TaskStore

logger = logging.getLogger(__name__)

#: Timeout for ordinary git operations (mirrors worktrees.py).
_GIT_TIMEOUT_SECONDS = 60.0

#: Timeout for a project verification command (bounded; verification runs
#: in the staging worktree and may execute the project's own test suite).
DEFAULT_VERIFICATION_TIMEOUT_SECONDS = 600.0

#: Cap on retained verification output (tail) stored with the record.
_VERIFICATION_OUTPUT_LIMIT = 4000

#: Executor terminal failure classes.
FAILURE_PRECHECK = "precheck"
FAILURE_AUTHORIZATION = "authorization"
FAILURE_CONFLICT = "conflict"
FAILURE_VERIFICATION = "verification"
FAILURE_LANDING = "landing"
FAILURE_INFRASTRUCTURE = "infrastructure"


class IntegrationPrecheckError(ValueError):
    """A deterministic precheck refused the integration.

    Subclasses :class:`ValueError` so MCP tool handlers and clients that
    catch ``ValueError`` translate it into a clean error. The request is
    finalized as ``failed`` with ``failure_class`` set to ``reason``'s
    class; the task escalates for judgment.
    """

    def __init__(self, reason: str, failure_class: str = FAILURE_PRECHECK) -> None:
        super().__init__(reason)
        self.reason = reason
        self.failure_class = failure_class


class IntegrationExecutor:
    """Executes authorized worker-result integrations into a local repo."""

    def __init__(
        self,
        *,
        task_store: TaskStore,
        job_store: Any,
        auth_policy: IntegrationAuthPolicy,
        task_manager: Any = None,
        escalation_tracker: Any = None,
        verification_timeout: float = DEFAULT_VERIFICATION_TIMEOUT_SECONDS,
    ) -> None:
        self._store = task_store
        self._jobs = job_store
        self._auth = auth_policy
        # ``task_manager`` owns finalize/resolve-ready semantics; when absent
        # the executor falls back to store-level finalization through the
        # task manager wired by the service (which always provides one).
        self._tasks = task_manager
        self._escalation = escalation_tracker
        self._verification_timeout = verification_timeout
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ API

    def integrate(self, task_id: str, *, decided_by: str) -> Integration:
        """Prepare (if needed) and execute the integration for a task.

        Returns the finalized integration record. Raises only for Phase-A
        problems (unknown task, task not awaiting integration, request
        creation refused); every execution failure is recorded on the row.
        """
        with self._lock:
            row = self._prepare(task_id, decided_by=decided_by)
            return self._execute(row.integration_id)

    def process_pending(self, limit: int = 10) -> list[Integration]:
        """Execute every open (``requested``) integration, oldest first.

        Used by the runtime's integration loop after a restart and for
        manager-requested autonomous integrations. Failures are recorded on
        their rows; this method never raises for per-row problems.
        """
        rows = self._store.list_integrations(status="requested", limit=limit)
        rows.sort(key=lambda r: r.created_at)
        results: list[Integration] = []
        with self._lock:
            for row in rows:
                try:
                    results.append(self._execute(row.integration_id))
                except Exception:  # pragma: no cover - defensive
                    logger.exception(
                        "integration execution crashed for %s", row.integration_id
                    )
        return results

    # ------------------------------------------------------- Phase A: prep

    def _prepare(self, task_id: str, *, decided_by: str) -> Integration:
        """Validate the gate and ensure a durable request row exists."""
        self._store.require_legacy_task(task_id)
        task = self._store.get_task_or_raise(task_id)
        if task.state is not TaskState.AWAITING_INTEGRATION:
            raise InvalidTaskTransitionError(
                task_id, task.state, TaskState.AWAITING_INTEGRATION
            )
        attempt = self._store.latest_attempt(task_id)
        if attempt is None or not attempt.job_id:
            raise IntegrationPrecheckError(
                f"task {task_id} has no submitted attempt to integrate",
                FAILURE_PRECHECK,
            )
        job = self._jobs.get_job(attempt.job_id)
        if job is None:
            raise IntegrationPrecheckError(
                f"attempt {attempt.attempt_id} references unknown job "
                f"{attempt.job_id}",
                FAILURE_PRECHECK,
            )
        if job.state is not JobState.COMPLETED:
            raise IntegrationPrecheckError(
                f"job {job.job_id} is {job.state.value}, not COMPLETED; a "
                "failed or running result must not be integrated",
                FAILURE_PRECHECK,
            )
        worktree = self._jobs.get_worktree(job.job_id)
        if worktree is None:
            raise IntegrationPrecheckError(
                f"job {job.job_id} has no worktree record; the worker result "
                "cannot be bound to an exact branch",
                FAILURE_PRECHECK,
            )
        if not self._same_repo(worktree.repo_path, task.repo_path):
            raise IntegrationPrecheckError(
                f"worktree repo {worktree.repo_path!r} does not match task "
                f"repo {task.repo_path!r}; refusing to integrate across "
                "repositories",
                FAILURE_PRECHECK,
            )
        if not self._same_repo(job.repo_path, task.repo_path):
            raise IntegrationPrecheckError(
                f"job repo {job.repo_path!r} does not match task repo "
                f"{task.repo_path!r}",
                FAILURE_PRECHECK,
            )
        if not decided_by or not decided_by.strip():
            raise IntegrationPrecheckError(
                "integration requires a decided_by identity", FAILURE_AUTHORIZATION
            )
        return self._tasks.request_integration(
            task_id,
            decided_by=decided_by.strip(),
            branch=worktree.branch,
            base=worktree.base,
        )

    # ---------------------------------------------------- Phase B: execute

    def _execute(self, integration_id: str) -> Integration:
        row = self._store.get_integration_by_id(integration_id)
        if row is None:
            raise IntegrationPrecheckError(
                f"unknown integration {integration_id}", FAILURE_PRECHECK
            )
        if row.status != "requested":
            return row
        self._store.require_legacy_task(row.task_id)
        task = self._store.get_task_or_raise(row.task_id)
        if task.state is not TaskState.AWAITING_INTEGRATION:
            # The task left the gate while the request was open; leave the
            # request open for investigation rather than forcing a
            # transition the state machine forbids.
            logger.warning(
                "integration %s open but task %s is %s; leaving request open",
                integration_id, task.task_id, task.state.value,
            )
            return row
        try:
            return self._run(row, task)
        except IntegrationPrecheckError as exc:
            return self._finalize(
                integration_id,
                status="failed",
                failure_class=exc.failure_class,
                conflict_notes=exc.reason,
            )
        except IntegrationAuthError as exc:
            return self._finalize(
                integration_id,
                status="failed",
                failure_class=FAILURE_AUTHORIZATION,
                conflict_notes=str(exc),
            )
        except Exception as exc:  # unexpected: record, never lose evidence
            logger.exception("integration %s failed unexpectedly", integration_id)
            return self._finalize(
                integration_id,
                status="failed",
                failure_class=FAILURE_INFRASTRUCTURE,
                conflict_notes=f"unexpected executor failure: {exc}",
            )

    def _run(self, row: Integration, task: Any) -> Integration:
        integration_id = row.integration_id
        attempt = self._store.latest_attempt(row.task_id)
        if attempt is None or not attempt.job_id:
            raise IntegrationPrecheckError(
                f"task {row.task_id} lost its attempt binding", FAILURE_PRECHECK
            )
        job = self._jobs.get_job(attempt.job_id)
        worktree = self._jobs.get_worktree(attempt.job_id)
        if job is None or worktree is None:
            raise IntegrationPrecheckError(
                f"attempt {attempt.attempt_id} lost its job/worktree binding",
                FAILURE_PRECHECK,
            )
        project = (
            self._store.get_project(task.project_id)
            if task.project_id
            else None
        )
        project_metadata = dict(project.metadata) if project is not None else {}

        repo = task.repo_path
        if not os.path.isdir(repo):
            raise IntegrationPrecheckError(
                f"repository path does not exist: {repo}", FAILURE_PRECHECK
            )
        toplevel = self._git(repo, "rev-parse", "--show-toplevel").strip()
        if not toplevel:
            raise IntegrationPrecheckError(
                f"not a git repository: {repo}", FAILURE_PRECHECK
            )

        # --- worker result identity -------------------------------------
        branch = worktree.branch
        worker_commit = self._resolve(
            toplevel, f"refs/heads/{branch}", what=f"worker branch {branch!r}"
        )
        if row.worker_commit and row.worker_commit != worker_commit:
            raise IntegrationPrecheckError(
                f"worker branch {branch!r} tip {worker_commit} does not match "
                f"the requested commit {row.worker_commit}; the result moved "
                "after approval",
                FAILURE_PRECHECK,
            )
        if row.base:
            base = self._resolve(
                toplevel, row.base, what=f"recorded base {row.base!r}"
            )
            if not self._is_ancestor(toplevel, base, worker_commit):
                raise IntegrationPrecheckError(
                    f"base {base} is not an ancestor of worker commit "
                    f"{worker_commit}; the result was not created from the "
                    "recorded base",
                    FAILURE_PRECHECK,
                )
        if worktree.path and os.path.isdir(worktree.path):
            dirty = self._git(worktree.path, "status", "--porcelain").strip()
            if dirty:
                raise IntegrationPrecheckError(
                    "the worker worktree has uncommitted changes; the "
                    "reviewed result must be fully committed on the worker "
                    "branch before integration",
                    FAILURE_PRECHECK,
                )

        # --- review evidence bound to the exact attempt ------------------
        reviews = self._store.list_reviews(row.task_id)
        approving = [
            r for r in reviews
            if r.verdict == "approve" and r.attempt_id == attempt.attempt_id
        ]
        if not approving:
            stale = [r for r in reviews if r.verdict == "approve"]
            if stale:
                raise IntegrationPrecheckError(
                    f"approving review(s) {sorted(r.review_id for r in stale)} "
                    f"do not bind to the current attempt "
                    f"{attempt.attempt_id}; the approval is stale",
                    FAILURE_PRECHECK,
                )
            raise IntegrationPrecheckError(
                "no approving review bound to the current attempt; an "
                "integrating merge requires verification evidence",
                FAILURE_PRECHECK,
            )
        review_ref = approving[-1].review_id

        # --- dependency order --------------------------------------------
        for dep_id in self._store.list_dependencies(row.task_id):
            dep = self._store.get_task(dep_id)
            if dep is None or dep.state is not TaskState.COMPLETED:
                state = dep.state.value if dep is not None else "unknown"
                raise IntegrationPrecheckError(
                    f"dependency {dep_id} is {state}, not COMPLETED; "
                    "integrating out of dependency order would land a "
                    "result without its integrated baseline",
                    FAILURE_PRECHECK,
                )

        # --- target branch and operator worktree -------------------------
        symref = subprocess.run(
            ["git", "-C", toplevel, "symbolic-ref", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
        if symref.returncode != 0 or not symref.stdout.strip():
            raise IntegrationPrecheckError(
                f"{toplevel} is in detached HEAD; integrate from a checked-out "
                "target branch",
                FAILURE_PRECHECK,
            )
        target_branch = symref.stdout.strip()
        if target_branch == branch:
            raise IntegrationPrecheckError(
                f"target branch {target_branch!r} is the worker branch; the "
                "worker branch must never be the integration target",
                FAILURE_PRECHECK,
            )
        target_tip = self._resolve(toplevel, "HEAD", what="target branch HEAD")
        dirty = self._git(toplevel, "status", "--porcelain").strip()
        if dirty:
            lines = dirty.splitlines()
            preview = "; ".join(lines[:5]) + (" ..." if len(lines) > 5 else "")
            raise IntegrationPrecheckError(
                f"repository {toplevel} has uncommitted changes "
                f"({len(lines)} entries: {preview}); the bridge will not "
                "merge into or discard the operator's working tree",
                FAILURE_PRECHECK,
            )

        # --- authorization re-check at execution time --------------------
        open_critical = 0
        if self._escalation is not None and hasattr(
            self._escalation, "count_open_critical"
        ):
            open_critical = self._escalation.count_open_critical(row.task_id)
        risk = self._auth.classify_risk(task.metadata, open_critical)
        worker_ids = {job.worker_id} if job.worker_id else set()
        self._auth.check(
            decided_by=row.decided_by,
            task_metadata=task.metadata,
            attempt_worker_ids=worker_ids,
            open_critical_escalations=open_critical,
            has_approving_review=True,
            directive_status="merged",
        )
        authorization = {
            "mode": self._auth.mode,
            "decided_by": row.decided_by,
            "risk": risk,
            "review_ref": review_ref,
        }

        # --- already integrated? (restart / redelivery recovery) ---------
        if self._is_ancestor(toplevel, worker_commit, target_tip):
            return self._finalize(
                integration_id,
                status="merged",
                merged_commit=target_tip,
                rollback_ref=target_tip,
                verification={
                    "status": "recovered",
                    "note": (
                        "worker commit already contained in target branch; "
                        "finalized without re-merging"
                    ),
                },
                extra_updates={
                    "worker_commit": worker_commit,
                    "target_branch": target_branch,
                    "review_ref": review_ref,
                    "authorization": authorization,
                },
            )

        # --- fail-closed verification policy (Phase 4F.4, DD-2) ------------
        # Autonomous integration may only land a merge that real verification
        # evidence covers. Without a usable ``verification_command`` the
        # integration is refused *before* staging, so the target branch can
        # never advance for an unverified autonomous project. (The recovery
        # path above does not advance the branch — the worker commit is
        # already contained — so it stays available regardless.) Manual
        # integrations on non-autonomous projects keep the Phase 4F.2 policy:
        # verification is optional and the operator owns the risk.
        autonomous = bool(project_metadata.get("autonomous_integration"))
        if autonomous and not self._verification_configured(project_metadata):
            return self._finalize(
                integration_id,
                status="verification_failed",
                failure_class=FAILURE_VERIFICATION,
                conflict_notes=(
                    "autonomous integration requires a project "
                    "verification_command; none is configured (or it does "
                    "not parse as a command). The target branch was not "
                    "advanced; configure verification and retry."
                ),
                verification={"status": "not_configured", "autonomous": True},
                extra_updates={
                    "worker_commit": worker_commit,
                    "target_branch": target_branch,
                    "review_ref": review_ref,
                    "authorization": authorization,
                    "rollback_ref": target_tip,
                },
            )

        # --- staging merge -------------------------------------------------
        staging_root = tempfile.mkdtemp(prefix="agent-bridge-int-")
        staging = os.path.join(staging_root, "staging")
        try:
            self._git(
                toplevel, "worktree", "add", "--detach", staging, target_tip
            )
            merge = subprocess.run(
                ["git", "-C", staging, "merge", "--no-ff", "--no-edit",
                 worker_commit],
                capture_output=True,
                text=True,
                timeout=_GIT_TIMEOUT_SECONDS,
            )
            if merge.returncode != 0:
                conflicts = (
                    self._git(staging, "diff", "--name-only", "--diff-filter=U")
                    .strip()
                )
                self._git(staging, "merge", "--abort")
                self._remove_staging(toplevel, staging_root)
                return self._finalize(
                    integration_id,
                    status="conflict",
                    failure_class=FAILURE_CONFLICT,
                    conflict_notes=(
                        "merge conflict integrating "
                        f"{worker_commit[:12]} into {target_branch}: "
                        f"{conflicts or 'unresolved merge state'}"
                    ),
                    extra_updates={
                        "worker_commit": worker_commit,
                        "target_branch": target_branch,
                        "review_ref": review_ref,
                        "authorization": authorization,
                        "rollback_ref": target_tip,
                    },
                )
            merge_commit = self._git(staging, "rev-parse", "HEAD").strip()

            # --- verification (fail-closed for autonomous; DD-2) -----------
            verification = self._run_verification(
                project_metadata, staging, merge_commit, timeout=self._verification_timeout
            )
            blocked = self._verification_gate(
                verification, autonomous=autonomous, merge_commit=merge_commit
            )
            if blocked is not None:
                # Preserve the staging worktree: it is the failure evidence.
                return self._finalize(
                    integration_id,
                    status="verification_failed",
                    failure_class=FAILURE_VERIFICATION,
                    conflict_notes=(
                        f"{blocked} (integration {integration_id}); staging "
                        f"evidence preserved at {staging}"
                    ),
                    verification=verification,
                    extra_updates={
                        "worker_commit": worker_commit,
                        "target_branch": target_branch,
                        "review_ref": review_ref,
                        "authorization": authorization,
                        "rollback_ref": target_tip,
                    },
                )

            # --- land -------------------------------------------------------
            landed = self._land(
                toplevel, target_branch, target_tip, merge_commit, row.task_id
            )
            if not landed:
                return self._finalize(
                    integration_id,
                    status="failed",
                    failure_class=FAILURE_LANDING,
                    conflict_notes=(
                        f"could not fast-forward {target_branch} to the merged "
                        f"result {merge_commit[:12]}; the target branch moved "
                        "or its worktree became dirty; staging evidence "
                        f"preserved at {staging}"
                    ),
                    verification=verification,
                    extra_updates={
                        "worker_commit": worker_commit,
                        "target_branch": target_branch,
                        "review_ref": review_ref,
                        "authorization": authorization,
                        "rollback_ref": target_tip,
                    },
                )
            self._remove_staging(toplevel, staging_root)
            return self._finalize(
                integration_id,
                status="merged",
                merged_commit=merge_commit,
                rollback_ref=target_tip,
                verification=verification,
                extra_updates={
                    "worker_commit": worker_commit,
                    "target_branch": target_branch,
                    "review_ref": review_ref,
                    "authorization": authorization,
                },
            )
        finally:
            # Registered worktrees are either explicitly removed (success /
            # conflict) or deliberately preserved as evidence (verification
            # / landing failure). Only an empty leftover directory — from a
            # failed ``worktree add`` — is cleaned here.
            if os.path.isdir(staging) and not os.listdir(staging):
                try:
                    os.rmdir(staging)
                except OSError:
                    pass

    # ------------------------------------------------------------- helpers

    @staticmethod
    def _verification_configured(project_metadata: dict[str, Any]) -> bool:
        """True when the project metadata carries a usable verification
        command: present, non-blank, and parseable as at least one argument.

        Used by the fail-closed autonomous precheck (Phase 4F.4, DD-2). An
        unparseable command (e.g. unbalanced quotes) counts as *not*
        configured here; the execution path still surfaces it as an
        infrastructure failure for manual integrations, exactly as before.
        """
        command = project_metadata.get("verification_command")
        if not command or not str(command).strip():
            return False
        try:
            return bool(shlex.split(str(command)))
        except ValueError:
            return False

    @staticmethod
    def _verification_gate(
        verification: dict[str, Any],
        *,
        autonomous: bool,
        merge_commit: str,
    ) -> Optional[str]:
        """Return the reason landing must be refused, or ``None`` when the
        verification evidence allows it to proceed.

        Manual integrations (``autonomous=False``) on non-autonomous projects
        keep the Phase 4F.2 behavior: only an executed, failed verification
        refuses landing; an unconfigured command remains the operator's
        responsibility.

        Autonomous integrations (``autonomous=True``) are fail closed: only
        passing evidence that corresponds to the exact staged merge result
        allows landing. Missing, invalid, failed, timed-out, unrunnable, or
        unbound evidence all refuse — a manager's textual assertion is never
        verification evidence; the command must actually have run against
        this staging result.
        """
        status = verification.get("status")
        if status == "failed":
            detail = verification.get("failure") or "non-zero exit"
            return f"verification failed ({detail})"
        if not autonomous:
            return None
        if status != "passed":
            return (
                "autonomous integration requires passing verification "
                f"evidence; got status {status!r}"
            )
        if verification.get("merge_commit") != merge_commit:
            return (
                "verification evidence does not correspond to the staged "
                "merge result being landed"
            )
        return None

    @staticmethod
    def _run_verification(
        project_metadata: dict[str, Any],
        staging: str,
        merge_commit: str,
        *,
        timeout: float = DEFAULT_VERIFICATION_TIMEOUT_SECONDS,
        env: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Run the project verification command in the staging worktree.

        Every executed outcome records the ``merge_commit`` the evidence
        corresponds to, so the landing gate can refuse evidence that does not
        bind to the exact staged integration result (Phase 4F.4, DD-2).
        """
        command = project_metadata.get("verification_command")
        if not command or not str(command).strip():
            return {"status": "not_configured"}
        argv = shlex.split(str(command))
        if not argv:
            return {"status": "not_configured"}
        try:
            result = subprocess.run(
                argv,
                cwd=staging,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
                errors="replace",
            )
        except subprocess.TimeoutExpired:
            return {
                "status": "failed",
                "command": str(command),
                "exit_code": None,
                "failure": "timeout",
                "output_tail": "",
                "merge_commit": merge_commit,
            }
        except OSError as exc:
            return {
                "status": "failed",
                "command": str(command),
                "exit_code": None,
                "failure": f"could not run: {exc}",
                "output_tail": "",
                "merge_commit": merge_commit,
            }
        output = (result.stdout or "") + (result.stderr or "")
        tail = output[-_VERIFICATION_OUTPUT_LIMIT:]
        if result.returncode != 0:
            return {
                "status": "failed",
                "command": str(command),
                "exit_code": result.returncode,
                "output_tail": tail,
                "merge_commit": merge_commit,
            }
        return {
            "status": "passed",
            "command": str(command),
            "exit_code": 0,
            "output_tail": tail,
            "merge_commit": merge_commit,
        }

    def _land(
        self,
        toplevel: str,
        target_branch: str,
        target_tip: str,
        merge_commit: str,
        task_id: str,
    ) -> bool:
        """Fast-forward the target branch to the merged result.

        Returns True when landed. Never force-ups: if the branch's worktree
        moved or became dirty, the landing fails and the evidence is
        preserved by the caller.
        """
        worktree_path = self._find_worktree_for_branch(toplevel, target_branch)
        if worktree_path is not None:
            dirty = self._git(worktree_path, "status", "--porcelain").strip()
            if dirty:
                return False
            result = subprocess.run(
                ["git", "-C", worktree_path, "merge", "--ff-only", merge_commit],
                capture_output=True,
                text=True,
                timeout=_GIT_TIMEOUT_SECONDS,
            )
            return result.returncode == 0
        # Branch not checked out anywhere: update the ref with a
        # compare-and-swap on the recorded tip.
        result = subprocess.run(
            [
                "git", "-C", toplevel, "update-ref",
                "-m", f"agent-bridge integration {task_id}",
                f"refs/heads/{target_branch}", merge_commit, target_tip,
            ],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
        return result.returncode == 0

    @staticmethod
    def _find_worktree_for_branch(toplevel: str, branch: str) -> Optional[str]:
        out = subprocess.run(
            ["git", "-C", toplevel, "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
        if out.returncode != 0:
            return None
        current: Optional[str] = None
        for line in out.stdout.splitlines():
            if line.startswith("worktree "):
                current = line[len("worktree "):]
            elif line == f"branch refs/heads/{branch}" and current:
                return current
        return None

    def _finalize(
        self,
        integration_id: str,
        *,
        status: str,
        failure_class: Optional[str] = None,
        conflict_notes: Optional[str] = None,
        merged_commit: Optional[str] = None,
        rollback_ref: Optional[str] = None,
        verification: Optional[dict[str, Any]] = None,
        extra_updates: Optional[dict[str, Any]] = None,
    ) -> Integration:
        if extra_updates:
            self._store.update_integration_row(integration_id, extra_updates)
        return self._tasks.finalize_integration(
            integration_id,
            status=status,
            merged_commit=merged_commit,
            conflict_notes=conflict_notes,
            verification=verification,
            failure_class=failure_class,
            rollback_ref=rollback_ref,
        )

    @staticmethod
    def _git(cwd: str, *args: str) -> str:
        try:
            result = subprocess.run(
                ["git", "-C", cwd, *args],
                capture_output=True,
                text=True,
                timeout=_GIT_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as exc:
            raise IntegrationPrecheckError(
                f"git {' '.join(args)} timed out", FAILURE_INFRASTRUCTURE
            ) from exc
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            raise IntegrationPrecheckError(
                f"git {' '.join(args)} failed: {detail}", FAILURE_INFRASTRUCTURE
            )
        return result.stdout

    @staticmethod
    def _resolve(cwd: str, ref: str, *, what: str) -> str:
        result = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--verify", f"{ref}^{{commit}}"],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
        if result.returncode != 0 or not result.stdout.strip():
            raise IntegrationPrecheckError(
                f"{what} does not resolve to a commit", FAILURE_PRECHECK
            )
        return result.stdout.strip()

    @staticmethod
    def _is_ancestor(cwd: str, ancestor: str, descendant: str) -> bool:
        result = subprocess.run(
            ["git", "-C", cwd, "merge-base", "--is-ancestor", ancestor, descendant],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
        return result.returncode == 0

    @staticmethod
    def _same_repo(left: str, right: str) -> bool:
        try:
            return os.path.realpath(left) == os.path.realpath(right)
        except OSError:
            return False

    @staticmethod
    def _remove_staging(toplevel: str, staging_root: str) -> None:
        staging = os.path.join(staging_root, "staging")
        try:
            subprocess.run(
                ["git", "-C", toplevel, "worktree", "remove", staging],
                capture_output=True,
                text=True,
                timeout=_GIT_TIMEOUT_SECONDS,
            )
        except Exception:
            pass
        try:
            os.rmdir(staging)
        except OSError:
            pass
        try:
            os.rmdir(staging_root)
        except OSError:
            pass
