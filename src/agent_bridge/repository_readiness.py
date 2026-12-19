"""Deterministic repository checks, run inside the runtime service."""

import os
from pathlib import Path
import re
import shutil

from .integration import IntegrationPrecheckError
from .secure_execution import git_bounded_result, oid
from .verified_git import VerifiedGit


class RepositoryNotReady(ValueError):
    def __init__(self, repository, branch, prerequisite, reason, recommendation):
        self.result = dict(ready=False, repository=str(repository), delivery_branch=branch,
                           prerequisite=prerequisite, reason=reason, recommendation=recommendation)
        super().__init__(f"{repository}: {reason}. {recommendation}")


def create_managed_repository(name, branch, *, isolated):
    configured = os.environ.get("DAB_MANAGED_REPOSITORY_ROOT")
    if not configured:
        raise ValueError("Runtime managed repository storage is not configured; contact the service administrator")
    root = Path(configured)
    if (not root.is_absolute() or root.resolve() != root or not root.is_dir()
            or root.stat().st_uid != os.geteuid() or root.stat().st_mode & 0o022):
        raise ValueError("Managed repository root must be runtime-owned and not writable by other users")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", name):
        raise ValueError("New project name must be a safe directory name")
    path = root / name
    try:
        path.mkdir(mode=0o750)
    except FileExistsError as exc:
        raise ValueError("Managed repository directory already exists") from exc
    try:
        commands = (
            ("init", "--template=", "--initial-branch=bootstrap"),
            ("-c", "user.name=DistributedAgentBridge", "-c", "user.email=runtime@localhost",
             "commit", "--allow-empty", "-m", "Initialize managed repository"),
            ("branch", branch.removeprefix("refs/heads/"), "HEAD"),
        )
        for args in commands:
            if git_bounded_result(path, *args).returncode:
                raise ValueError("Runtime could not initialize the managed repository and delivery branch")
        _, ready = repository_readiness(path, branch, isolated=isolated)
    except Exception:
        shutil.rmtree(path)
        raise
    return path, root, ready


def repository_readiness(repository, branch, *, isolated):
    path = Path(repository)

    def blocked(prerequisite, reason, recommendation):
        return RepositoryNotReady(path, branch, prerequisite, reason, recommendation)

    if not path.is_absolute() or not path.is_dir() or not os.access(path, os.R_OK | os.X_OK, effective_ids=True):
        raise blocked("repository_access", "runtime cannot read the repository directory",
                      "Check the registered path, parent traversal permissions, and service mounts")
    # Git's first local-config query can mask dubious ownership as 'not a repository'.
    probe = git_bounded_result(path, "rev-parse", "--absolute-git-dir")
    if probe.returncode:
        if b"dubious ownership" in probe.stderr:
            raise blocked("git_ownership", "Git rejects repository ownership under the runtime identity",
                          "Use a runtime-owned managed repository or have the administrator prepare an approved runtime-owned copy")
        raise blocked("git_repository", "runtime cannot open the Git metadata",
                      "Verify that the path is a Git repository and its metadata is readable in the service namespace")
    try:
        git = VerifiedGit(path, hardened=isolated)
        common = Path(git.identity()["git_common_dir"])
    except IntegrationPrecheckError as exc:
        raise blocked("isolated_repository", exc.reason, "Use a standalone repository with supported local Git configuration") from exc
    if (not isinstance(branch, str) or not branch.startswith("refs/heads/")
            or git.run("check-ref-format", branch, allowed=(0, 1)).returncode):
        raise blocked("delivery_branch", "delivery branch must be a named refs/heads branch",
                      "Select a valid local delivery branch")
    revision = git.ref(branch)
    if not revision:
        raise blocked("delivery_revision", "delivery branch does not point to a committed revision",
                      "Create the delivery branch at an approved local commit")
    try:
        if isolated:
            oid(revision)
        git.run("cat-file", "-e", f"{revision}^{{commit}}")
        git.run("cat-file", "-e", f"{revision}^{{tree}}")
    except IntegrationPrecheckError as exc:
        raise blocked("revision_access", "delivery revision or tree is unavailable or unsupported",
                      "Use a complete local repository and a supported commit format") from exc
    try:
        git.require_target(branch, revision)
    except IntegrationPrecheckError as exc:
        raise blocked("delivery_branch", exc.reason, "Keep the delivery branch out of all checked-out worktrees") from exc
    ref_parent = (common / branch).parent
    while not ref_parent.exists() and ref_parent != common:
        ref_parent = ref_parent.parent
    ref_file = common / branch
    for directory in (common, common / "objects", common / "refs", ref_parent):
        if not directory.is_dir() or not os.access(directory, os.R_OK | os.W_OK | os.X_OK, effective_ids=True):
            raise blocked("git_write_access", f"runtime cannot write Git storage at {directory}",
                          "Check repository permissions and whether the service mount is read-only")
    if ref_file.exists() and not os.access(ref_file, os.R_OK | os.W_OK, effective_ids=True):
        raise blocked("git_write_access", f"runtime cannot access delivery ref {ref_file}",
                      "Check delivery ref ownership and write permissions")
    return git, dict(ready=True, repository=str(git.path), delivery_branch=branch, revision=revision)
