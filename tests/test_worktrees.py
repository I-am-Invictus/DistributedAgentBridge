import os
import subprocess

import pytest

from agent_bridge.storage import JobStore
from agent_bridge.worktrees import WorktreeError, WorktreeManager


def run_git(repo, *args):
    result = subprocess.run(
        ["git", "-C", repo, *args], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.fixture()
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    run_git(str(path), "init", "-b", "main")
    run_git(str(path), "config", "user.email", "test@example.com")
    run_git(str(path), "config", "user.name", "Test")
    (path / "README.md").write_text("# repo\n")
    run_git(str(path), "add", ".")
    run_git(str(path), "commit", "-m", "initial")
    return str(path)


@pytest.fixture()
def manager(tmp_path, store):
    return WorktreeManager(worktree_root=str(tmp_path / "worktrees"), store=store)


def test_create_isolated_worktree(repo, manager, store):
    info = manager.create(repo, "job-1")
    assert os.path.isdir(info.path)
    assert info.branch == "agent-bridge/job-1"
    assert info.repo_path == repo
    assert (open(os.path.join(info.path, "README.md")).read()) == "# repo\n"

    # primary working tree is untouched and still clean
    assert run_git(repo, "status", "--porcelain") == ""
    assert run_git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    # the worktree lives outside the repository
    assert not info.path.startswith(repo + os.sep)
    # record persisted against the job
    assert store.get_worktree("job-1").path == info.path


def test_two_jobs_get_distinct_worktrees(repo, manager):
    first = manager.create(repo, "job-1")
    second = manager.create(repo, "job-2")
    assert first.path != second.path
    assert first.branch != second.branch
    assert os.path.isdir(first.path) and os.path.isdir(second.path)


def test_redispatch_reuses_own_worktree(repo, manager, store):
    first = manager.create(repo, "job-1")
    second = manager.create(repo, "job-1")
    assert second.path == first.path
    assert second.branch == first.branch
    assert len(store.list_worktrees()) == 1


def test_dirty_repo_fails_safely(repo, manager, store):
    with open(os.path.join(repo, "README.md"), "a") as fh:
        fh.write("uncommitted change\n")
    with pytest.raises(WorktreeError, match="uncommitted changes"):
        manager.create(repo, "job-1")
    assert store.get_worktree("job-1") is None


def test_untracked_files_fail(repo, manager):
    with open(os.path.join(repo, "scratch.txt"), "w") as fh:
        fh.write("stray\n")
    with pytest.raises(WorktreeError, match="uncommitted changes"):
        manager.create(repo, "job-1")


def test_existing_branch_is_not_overwritten(repo, manager):
    run_git(repo, "branch", "agent-bridge/job-1")
    with pytest.raises(WorktreeError, match="refusing to overwrite"):
        manager.create(repo, "job-1")


def test_missing_base_fails(repo, tmp_path, store):
    mgr = WorktreeManager(worktree_root=str(tmp_path / "wt"), store=store, base="nope")
    with pytest.raises(WorktreeError, match="does not resolve"):
        mgr.create(repo, "job-1")


def test_base_commit_sha_works(repo, manager, tmp_path, store):
    sha = run_git(repo, "rev-parse", "HEAD")
    mgr = WorktreeManager(worktree_root=str(tmp_path / "wt2"), store=store, base=sha)
    info = mgr.create(repo, "job-1")
    assert os.path.isdir(info.path)
    assert info.base == sha


def test_remove_preserves_branch(repo, manager, store):
    info = manager.create(repo, "job-1")
    manager.remove("job-1")
    assert not os.path.exists(info.path)
    # branch survives for review
    assert run_git(repo, "rev-parse", "--verify", f"refs/heads/{info.branch}")
    record = store.get_worktree("job-1")
    assert record.removed_at is not None
    assert store.list_worktrees() == []


def test_remove_dirty_worktree_requires_force(repo, manager):
    info = manager.create(repo, "job-1")
    with open(os.path.join(info.path, "README.md"), "a") as fh:
        fh.write("worker change\n")
    with pytest.raises(WorktreeError, match="uncommitted changes"):
        manager.remove("job-1")
    manager.remove("job-1", force=True)
    assert not os.path.exists(info.path)
    assert run_git(repo, "rev-parse", "--verify", f"refs/heads/{info.branch}")


def test_remove_unknown_job_fails(manager):
    with pytest.raises(WorktreeError, match="no worktree recorded"):
        manager.remove("job-9")


def test_remove_twice_fails(repo, manager):
    manager.create(repo, "job-1")
    manager.remove("job-1")
    with pytest.raises(WorktreeError, match="already removed"):
        manager.remove("job-1")


def test_worktree_root_inside_repo_rejected(repo, tmp_path):
    mgr = WorktreeManager(worktree_root=os.path.join(repo, "wt"))
    with pytest.raises(WorktreeError, match="inside repository"):
        mgr.create(repo, "job-1")


def test_non_repository_path_fails(tmp_path, store):
    mgr = WorktreeManager(worktree_root=str(tmp_path / "wt"), store=store)
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(WorktreeError, match="not a git repository"):
        mgr.create(str(plain), "job-1")
    with pytest.raises(WorktreeError, match="does not exist"):
        mgr.create(str(tmp_path / "missing"), "job-1")


def test_invalid_job_id_rejected(repo, manager):
    with pytest.raises(WorktreeError, match="invalid job_id"):
        manager.create(repo, "../evil")
    with pytest.raises(WorktreeError, match="invalid job_id"):
        manager.create(repo, "job/1")


def test_worktree_manager_without_store(repo, tmp_path):
    mgr = WorktreeManager(worktree_root=str(tmp_path / "wt"))
    info = mgr.create(repo, "job-1")
    assert os.path.isdir(info.path)
    assert mgr.get("job-1") is None
    assert mgr.list_active() == []


def test_worktree_root_must_be_non_empty():
    with pytest.raises(ValueError):
        WorktreeManager(worktree_root="  ")