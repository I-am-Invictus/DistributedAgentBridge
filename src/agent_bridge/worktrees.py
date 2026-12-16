"""Per-job git worktree isolation for delegated jobs.

Independent of any worker adapter: any backend that needs an isolated
workspace per job can use this manager. Worktrees are created with native
``git worktree`` and tracked in the bridge store so paths and branches can be
inspected and explicitly cleaned up later.

Safety rules enforced here:

* the target repository must be clean before a worktree is created; a dirty
  repository fails with an explanation instead of being touched;
* an existing branch is never overwritten — a job's branch is created once;
* worktrees are never removed implicitly; :meth:`WorktreeManager.remove` is
  explicit and refuses to discard uncommitted changes without ``force``;
* branches are never deleted and never merged by this module;
* the worktree root must live outside the repository it serves.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import subprocess
from typing import Optional

from .models import WorktreeInfo
from .storage import JobStore

logger = logging.getLogger(__name__)

_GIT_TIMEOUT_SECONDS = 60.0
_BRANCH_PREFIX = "agent-bridge"
_SAFE_JOB_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


class WorktreeError(Exception):
    """Raised when a worktree cannot be created or removed safely."""


class WorktreeManager:
    """Creates and removes per-job git worktrees, persisting each mapping."""

    def __init__(
        self,
        *,
        worktree_root: str,
        store: Optional[JobStore] = None,
        base: Optional[str] = None,
    ) -> None:
        if not isinstance(worktree_root, str) or not worktree_root.strip():
            raise ValueError("worktree_root must be a non-empty path")
        self._root = os.path.abspath(os.path.expanduser(worktree_root.strip()))
        self._store = store
        self._base = base.strip() if isinstance(base, str) and base.strip() else None

    # ------------------------------------------------------------------ create

    def create(self, repo_path: str, job_id: str) -> WorktreeInfo:
        """Return the worktree for ``job_id``, creating it if necessary.

        Re-dispatching the same job reuses its own worktree; a recorded
        worktree whose directory has vanished is an error, not something to
        silently recreate.
        """
        toplevel = self._toplevel(repo_path)
        self._validate_job_id(job_id)

        existing = self._store.get_worktree(job_id) if self._store is not None else None
        if existing is not None and existing.removed_at is None:
            if os.path.isdir(existing.path):
                return existing
            raise WorktreeError(
                f"worktree for job {job_id} is recorded at {existing.path} but "
                "the directory is missing; inspect before recreating it"
            )

        self._ensure_clean(toplevel, job_id)

        path = os.path.join(self._repo_dir(toplevel), job_id)
        if os.path.exists(path):
            raise WorktreeError(
                f"worktree path already exists but is not recorded for job "
                f"{job_id}: {path}"
            )

        branch = f"{_BRANCH_PREFIX}/{job_id}"
        if self._branch_exists(toplevel, branch):
            raise WorktreeError(
                f"branch {branch} already exists; refusing to overwrite it"
            )

        base_ref = self._resolve_base(toplevel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self._git(toplevel, "worktree", "add", "-b", branch, path, base_ref)
        logger.info(
            "created worktree for job %s at %s (branch %s, base %s)",
            job_id,
            path,
            branch,
            base_ref,
        )

        info = WorktreeInfo(
            job_id=job_id,
            repo_path=toplevel,
            branch=branch,
            path=path,
            base=base_ref,
        )
        if self._store is not None:
            self._store.insert_worktree(info)
        return info

    def create_for_assignment(self, repo_path: str, assignment_id: str, base: str) -> WorktreeInfo:
        """Create a detached worker worktree at an exact authorized commit.

        Unlike the legacy job helper this deliberately does not inspect or
        alter the project's checkout, so operator-owned dirty changes do not
        prevent isolated worker provisioning.  The caller must validate the
        assignment and file scope before granting the returned path.
        """
        toplevel = self._toplevel(repo_path)
        self._validate_job_id(assignment_id)
        if not isinstance(base, str) or not re.fullmatch(r"[0-9a-f]{40}", base):
            raise WorktreeError("assignment base must be an exact commit")
        existing = self._store.get_worktree(assignment_id) if self._store is not None else None
        if existing is not None and existing.removed_at is None:
            if os.path.isdir(existing.path) and existing.base == base and existing.repo_path == toplevel:
                return existing
            raise WorktreeError("assignment worktree binding conflicts with the recorded worktree")
        path = os.path.join(self._repo_dir(toplevel), assignment_id)
        if os.path.exists(path):
            raise WorktreeError(f"unrecorded assignment worktree path exists: {path}")
        self._git(toplevel, "cat-file", "-e", f"{base}^{{commit}}")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self._git(toplevel, "worktree", "add", "--detach", path, base)
        info = WorktreeInfo(job_id=assignment_id, repo_path=toplevel, branch="(detached)",
                            path=path, base=base)
        if self._store is not None:
            self._store.insert_worktree(info)
        return info

    # ------------------------------------------------------------------ remove

    def remove(self, job_id: str, *, force: bool = False) -> WorktreeInfo:
        """Explicitly remove a job's worktree. Branches are never deleted.

        Raises :class:`WorktreeError` when the worktree has uncommitted
        changes and ``force`` is not set, or when no worktree is recorded.
        """
        info = self._store.get_worktree(job_id) if self._store is not None else None
        if info is None:
            raise WorktreeError(f"no worktree recorded for job {job_id}")
        if info.removed_at is not None:
            raise WorktreeError(f"worktree for job {job_id} was already removed")

        if os.path.isdir(info.path):
            status = self._git(info.path, "status", "--porcelain")
            if status.strip() and not force:
                raise WorktreeError(
                    f"worktree for job {job_id} has uncommitted changes; review "
                    "or commit them, then remove with force=True to discard. "
                    "The branch is preserved either way."
                )
            args = ["worktree", "remove"]
            if force:
                args.append("--force")
            args.append(info.path)
            self._git(info.repo_path, *args)
        else:
            logger.warning(
                "worktree directory for job %s is missing (%s); pruning stale "
                "administrative entry",
                job_id,
                info.path,
            )
            self._git(info.repo_path, "worktree", "prune")

        if self._store is not None:
            self._store.mark_worktree_removed(job_id)
        logger.info("removed worktree for job %s (branch %s preserved)", job_id, info.branch)
        return info

    # ------------------------------------------------------------------- query

    def get(self, job_id: str) -> Optional[WorktreeInfo]:
        return self._store.get_worktree(job_id) if self._store is not None else None

    def list_active(self, include_removed: bool = False) -> list[WorktreeInfo]:
        if self._store is None:
            return []
        return self._store.list_worktrees(include_removed=include_removed)

    # ----------------------------------------------------------------- git ops

    @staticmethod
    def _git(repo: str, *args: str) -> str:
        try:
            result = subprocess.run(
                ["git", "-C", repo, *args],
                capture_output=True,
                text=True,
                timeout=_GIT_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as exc:
            raise WorktreeError(f"git {' '.join(args)} timed out") from exc
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            raise WorktreeError(f"git {' '.join(args)} failed: {detail}")
        return result.stdout

    def _toplevel(self, repo_path: str) -> str:
        if not os.path.isdir(repo_path):
            raise WorktreeError(f"repository path does not exist: {repo_path}")
        out = self._git(repo_path, "rev-parse", "--show-toplevel").strip()
        if not out:
            raise WorktreeError(f"not a git repository: {repo_path}")
        return out

    def _ensure_clean(self, toplevel: str, job_id: str) -> None:
        status = self._git(toplevel, "status", "--porcelain")
        if status.strip():
            lines = status.strip().splitlines()
            preview = "; ".join(lines[:5]) + (" ..." if len(lines) > 5 else "")
            raise WorktreeError(
                f"repository {toplevel} has uncommitted changes; refusing to "
                f"create a worktree for job {job_id} from a dirty base "
                f"({len(lines)} entries: {preview}). Commit, stash, or clean "
                "the changes first — the bridge will not discard them."
            )

    def _repo_dir(self, toplevel: str) -> str:
        if self._root == toplevel or self._root.startswith(toplevel + os.sep):
            raise WorktreeError(
                f"worktree root {self._root} is inside repository {toplevel}; "
                "choose a location outside the repository"
            )
        name = os.path.basename(toplevel) or "repo"
        name = re.sub(r"[^A-Za-z0-9._-]", "_", name)
        digest = hashlib.sha1(toplevel.encode()).hexdigest()[:8]
        return os.path.join(self._root, f"{name}-{digest}")

    def _branch_exists(self, toplevel: str, branch: str) -> bool:
        result = subprocess.run(
            ["git", "-C", toplevel, "rev-parse", "--verify", f"refs/heads/{branch}"],
            capture_output=True,
            text=True,
        )
        return result.returncode == 0

    def _resolve_base(self, toplevel: str) -> str:
        """Resolve the configured base (default: HEAD) to an immutable commit
        SHA.

        Storing a literal ``HEAD`` or a moving ref would make the recorded
        base useless for review: ``git diff <base>..<branch>`` must diff
        against the exact commit the worktree was created from.
        """
        ref = self._base or "HEAD"
        result = subprocess.run(
            ["git", "-C", toplevel, "rev-parse", "--verify", f"{ref}^{{commit}}"],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise WorktreeError(
                f"configured base {self._base!r} does not resolve to a commit "
                f"in {toplevel}"
            )
        return result.stdout.strip()

    @staticmethod
    def _validate_job_id(job_id: str) -> None:
        if not _SAFE_JOB_ID.fullmatch(job_id):
            raise WorktreeError(f"invalid job_id for worktree naming: {job_id!r}")
