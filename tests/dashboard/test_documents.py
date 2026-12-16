import subprocess

import pytest

from agent_bridge_dashboard.documents import read_document


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args]).decode().strip()


def test_document_is_a_regular_blob_at_the_reported_revision(tmp_path):
    git(tmp_path, "init", "-q")
    (tmp_path / "README.md").write_text("# Committed\n")
    (tmp_path / "linked.md").symlink_to("README.md")
    git(tmp_path, "add", ".")
    git(tmp_path, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "docs")
    (tmp_path / "README.md").write_text("# Uncommitted\n")
    assert read_document(tmp_path, "README.md") == {
        "path": "README.md", "revision": git(tmp_path, "rev-parse", "HEAD"),
        "content": "# Committed\n", "directory": str(tmp_path), "format": "markdown",
    }
    for path in ("linked.md", "../README.md", "/README.md", ".git/config", "missing.md"):
        with pytest.raises(ValueError):
            read_document(tmp_path, path)
