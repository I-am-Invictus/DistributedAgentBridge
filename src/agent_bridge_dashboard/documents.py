"""Read bounded, committed document blobs without following worktree symlinks."""

import subprocess
from pathlib import Path


def git(directory: Path, *args: str) -> bytes:
    try:
        return subprocess.check_output(["git", "-C", str(directory), *args], stderr=subprocess.DEVNULL, timeout=3)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("Git source is unavailable") from exc


def git_common_dir(directory: Path) -> Path:
    return Path(git(directory, "rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip()).resolve()


def read_document(directory: Path, path: str, ref: str = "HEAD") -> dict[str, str]:
    suffix = Path(path).suffix.lower()
    if (not path or len(path) > 512 or suffix not in {".md", ".markdown", ".txt", ".rst"}
            or any(part in {"", ".", "..", ".git"} for part in path.split("/"))
            or any(ord(char) < 32 or char == "\\" for char in path)):
        raise ValueError("Select a repository-relative text or Markdown document")
    revision = git(directory, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()
    entry = git(directory, "ls-tree", "-z", revision, "--", ":(literal)" + path)
    metadata, _, name = entry.partition(b"\t")
    if name != path.encode() + b"\x00" or not metadata.startswith((b"100644 blob ", b"100755 blob ")):
        raise ValueError("Document is not a committed regular file at this source revision")
    blob = metadata.split()[-1].decode("ascii")
    if int(git(directory, "cat-file", "-s", blob)) > 256_000:
        raise ValueError("Document exceeds the 256 KB viewing limit")
    content = git(directory, "cat-file", "blob", blob).decode("utf-8", errors="strict")
    if "\x00" in content:
        raise ValueError("Document is not plain text")
    return {"path": path, "revision": revision, "content": content, "directory": str(directory),
            "format": "markdown" if suffix in {".md", ".markdown"} else "text"}
