"""Git-side operations for an explicitly authorized V2 integration intent."""

from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import tempfile

from .integration import IntegrationExecutor, IntegrationPrecheckError, _GIT_TIMEOUT_SECONDS


class VerifiedGit:
    def __init__(self, repo_path, *, hardened=False, executor=None):
        self.path = Path(repo_path).resolve()
        self.executor = executor
        self.hardened = hardened or executor is not None
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        self.env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1")
        if self.hardened:
            from .secure_execution import GIT_ENV
            self.env = GIT_ENV.copy()
            keys = self.run("config", "--local", "--no-includes", "--name-only", "--list").stdout.splitlines()
            allowed = {b"core.repositoryformatversion", b"core.filemode", b"core.bare", b"core.logallrefupdates",
                       b"user.name", b"user.email"}
            if any(key.lower() not in allowed for key in keys):
                raise IntegrationPrecheckError("unsupported repository configuration for secure execution", "git")

    def run(self, *args, cwd=None, allowed=(0,), data=None, lock_fd=None, env_overrides=None):
        try:
            env = self.env | (env_overrides or {})
            if self.hardened:
                from .secure_execution import git_bounded_result
                result = git_bounded_result(cwd or self.path, *args, data=data, lock_fd=lock_fd, env=env)
            else:
                result = subprocess.run(
                    ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
                     "-c", "protocol.allow=never", "-C", str(cwd or self.path), *args],
                    input=data, capture_output=True, timeout=_GIT_TIMEOUT_SECONDS, env=env,
                    pass_fds=() if lock_fd is None else (lock_fd,),
                )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise IntegrationPrecheckError(f"git {args[0]} could not finish", "infrastructure") from exc
        if result.returncode not in allowed:
            detail = result.stderr.decode(errors="replace").strip()[-1000:]
            raise IntegrationPrecheckError(f"git {args[0]} failed: {detail}", "git")
        return result

    def identity(self):
        git_dir = Path(os.fsdecode(self.run("rev-parse", "--path-format=absolute", "--git-common-dir").stdout.rstrip(b"\n")))
        bare = self.run("rev-parse", "--is-bare-repository").stdout.strip() == b"true"
        root = git_dir if bare else Path(os.fsdecode(self.run("rev-parse", "--show-toplevel").stdout.rstrip(b"\n")))
        if root.resolve() != self.path:
            raise IntegrationPrecheckError("project path must be the exact Git repository root")
        if (any((git_dir / name).exists() for name in ("objects/info/alternates", "info/grafts"))
                or self.run("rev-parse", "--is-shallow-repository").stdout.strip() != b"false"):
            raise IntegrationPrecheckError("alternate object stores, grafts and shallow repositories are unsupported")
        try:
            root_stat, git_stat = self.path.stat(), git_dir.stat()
        except OSError as exc:
            raise IntegrationPrecheckError("repository identity changed") from exc
        return {"path": str(self.path), "git_common_dir": str(git_dir.resolve()),
                "root_device": root_stat.st_dev, "root_inode": root_stat.st_ino,
                "git_device": git_stat.st_dev, "git_inode": git_stat.st_ino}

    def ref(self, name):
        result = self.run("for-each-ref", "--format=%(refname)%00%(objectname)%00%(symref)", name)
        for line in result.stdout.split(b"\n"):
            fields = line.split(b"\0")
            if fields[0] == name.encode():
                _, oid, symbolic = fields
                if symbolic:
                    raise IntegrationPrecheckError(f"symbolic ref is not supported: {name}")
                return oid.decode("ascii")
        return None

    def ancestor(self, base, tip):
        return self.run("merge-base", "--is-ancestor", base, tip, allowed=(0, 1)).returncode == 0

    def require_target(self, ref, tip):
        self.run("check-ref-format", ref)
        if self.ref(ref) != tip:
            raise IntegrationPrecheckError("authorized target tip changed or does not exist", "target_changed")
        entries = self.run("worktree", "list", "--porcelain", "-z").stdout.split(b"\0")
        if b"branch " + ref.encode() in entries:
            raise IntegrationPrecheckError("target branch must not be checked out", "target_checked_out")

    def _check_paths(self, base, tip, files):
        raw = self.run("diff", "--no-ext-diff", "--no-renames", "--ignore-submodules=none",
                       "--name-only", "-z", base, tip, "--").stdout
        changed = set(raw.split(b"\0")[:-1])
        if not changed:
            raise IntegrationPrecheckError("integration has no actual file changes", "empty_diff")
        if changed - {path.encode() for path in files}:
            raise IntegrationPrecheckError("Git changes exceed authorized files", "file_scope")
        return sorted(path.decode("utf-8") for path in changed)

    def validate_source(self, source, base, target_tip, files):
        for oid in (source, base, target_tip):
            self._require_commit(oid)
        lineage = self.run("rev-list", "--parents", "-n1", source).stdout.decode().split()
        if lineage != [source, base] or not self.ancestor(base, target_tip):
            raise IntegrationPrecheckError("source must have exactly the submitted base as parent, on target history", "artifact")
        if self.ancestor(source, target_tip):
            raise IntegrationPrecheckError("source already on target without this integration's evidence", "artifact")
        return self.check_candidate_paths(base, source, files)

    def check_candidate_paths(self, base, candidate, files):
        """Validate raw output modes without interpreting a changed path as a pathspec."""
        changed = self._check_paths(base, candidate, files)
        raw = self.run("diff", "--raw", "--no-ext-diff", "--no-renames", "--ignore-submodules=none",
                       "-z", base, candidate, "--").stdout.split(b"\0")[:-1]
        if any(meta.split()[1] not in {b"000000", b"100644", b"100755"} for meta in raw[::2]):
            raise IntegrationPrecheckError("candidate changes introduce unsupported Git entry modes", "artifact")
        return changed

    def _require_commit(self, oid):
        out = self.run("cat-file", "-t", oid, allowed=(0, 128))
        if out.returncode or out.stdout.strip() != b"commit":
            raise IntegrationPrecheckError("exact commit object not found in project repository", "artifact")

    @contextmanager
    def staged(self, source, target_tip, files, message):
        root = tempfile.mkdtemp(prefix="agent-bridge-v2-", dir=tempfile.gettempdir())
        staging = os.path.join(root, "staging")
        try:
            self.run("-c", "core.sparseCheckout=false", "worktree", "add", "--detach", staging, target_tip)
            env = None
            if self.executor is not None:
                timestamp = self.run("show", "-s", "--format=%ct", target_tip).stdout.strip().decode("ascii")
                env = {"GIT_AUTHOR_DATE": f"@{timestamp} +0000", "GIT_COMMITTER_DATE": f"@{timestamp} +0000",
                       "GIT_AUTHOR_NAME": "Agent Bridge", "GIT_AUTHOR_EMAIL": "bridge@example.invalid",
                       "GIT_COMMITTER_NAME": "Agent Bridge", "GIT_COMMITTER_EMAIL": "bridge@example.invalid"}
            result = self.run("-c", "commit.gpgSign=false", "merge", "--no-ff", "--no-edit",
                              "-m", message, source, cwd=staging, allowed=(0, 1), env_overrides=env)
            if result.returncode:
                conflicts = self.run("diff", "--name-only", "--diff-filter=U", cwd=staging).stdout
                raise IntegrationPrecheckError("staging merge did not succeed", "conflict" if conflicts else "git")
            candidate = self.run("rev-parse", "HEAD", cwd=staging).stdout.decode().strip()
            parents = self.run("rev-list", "--parents", "-n1", candidate).stdout.decode().split()
            if parents != [candidate, target_tip, source]:
                raise IntegrationPrecheckError("staged commit has unexpected parents")
            yield staging, candidate, self._check_paths(target_tip, candidate, files)
        finally:
            try:
                self.run("worktree", "remove", "--force", staging)
            except IntegrationPrecheckError:
                pass
            try:
                os.rmdir(root)
            except OSError:
                pass

    @contextmanager
    def staged_package(self, sources, target_tip, files, message):
        """Stage a set of approved sources as one delivery candidate.

        Each source is still validated by the caller against its immutable
        submission base.  The package is merged into one detached checkout so
        verification observes the application that will actually be landed.
        """
        root = tempfile.mkdtemp(prefix="agent-bridge-v2-package-", dir=tempfile.gettempdir())
        staging = os.path.join(root, "staging")
        try:
            self.run("-c", "core.sparseCheckout=false", "worktree", "add", "--detach", staging, target_tip)
            env = None
            if self.executor is not None:
                timestamp = self.run("show", "-s", "--format=%ct", target_tip).stdout.strip().decode("ascii")
                env = {"GIT_AUTHOR_DATE": f"@{timestamp} +0000", "GIT_COMMITTER_DATE": f"@{timestamp} +0000",
                       "GIT_AUTHOR_NAME": "Agent Bridge", "GIT_AUTHOR_EMAIL": "bridge@example.invalid",
                       "GIT_COMMITTER_NAME": "Agent Bridge", "GIT_COMMITTER_EMAIL": "bridge@example.invalid"}
            for source in sources:
                result = self.run("-c", "commit.gpgSign=false", "merge", "--no-ff", "--no-edit",
                                  "-m", message, source, cwd=staging, allowed=(0, 1), env_overrides=env)
                if result.returncode:
                    conflicts = self.run("diff", "--name-only", "--diff-filter=U", cwd=staging).stdout
                    raise IntegrationPrecheckError("staging package merge did not succeed",
                                                   "conflict" if conflicts else "git")
            candidate = self.run("rev-parse", "HEAD", cwd=staging).stdout.decode().strip()
            yield staging, candidate, self._check_paths(target_tip, candidate, files)
        finally:
            try:
                self.run("worktree", "remove", "--force", staging)
            except IntegrationPrecheckError:
                pass
            try:
                os.rmdir(root)
            except OSError:
                pass

    def verify(self, command, staging, candidate, *, binding=None):
        if self.executor is not None:
            return self.executor.verify(self, command, candidate, binding)
        def clean():
            return (self.run("rev-parse", "HEAD", cwd=staging).stdout.strip() == candidate.encode()
                    and all(entry.startswith(b"H ") for entry in
                            self.run("ls-files", "-v", "-z", cwd=staging).stdout.split(b"\0")[:-1])
                    and not self.run("status", "--porcelain", "--untracked-files=no",
                                     "--ignore-submodules=none", cwd=staging).stdout)

        if not clean():
            return {"status": "failed", "failure": "staged checkout differs from candidate", "merge_commit": candidate}
        result = IntegrationExecutor._run_verification({"verification_command": command}, staging, candidate, env=self.env)
        if result["status"] == "passed" and not clean():
            result.update(status="failed", failure="verification modified staged HEAD or tracked files")
        return result

    def verify_revision(self, command, revision, *, binding=None):
        """Run one milestone check against an immutable detached revision."""
        if self.executor is not None:
            return self.executor.verify(self, command, revision, binding)
        root = tempfile.mkdtemp(prefix="agent-bridge-v2-check-", dir=tempfile.gettempdir())
        checkout = os.path.join(root, "checkout")
        try:
            self._require_commit(revision)
            self.run("worktree", "add", "--detach", checkout, revision)
            result = IntegrationExecutor._run_verification(
                {"verification_command": command}, checkout, revision, env=self.env
            )
            if (self.run("rev-parse", "HEAD", cwd=checkout).stdout.strip() != revision.encode()
                    or self.run("status", "--porcelain", "--untracked-files=no",
                                "--ignore-submodules=none", cwd=checkout).stdout):
                result.update(status="failed", failure="verification modified the detached checkout")
            return result
        finally:
            try:
                self.run("worktree", "remove", "--force", checkout)
            except IntegrationPrecheckError:
                pass
            try:
                os.rmdir(root)
            except OSError:
                pass

    def land(self, ref, target_tip, candidate, marker, lock_fd):
        # One transaction, with no symbolic dereference and an exact old OID.
        data = (f"start\noption no-deref\nupdate {ref} {candidate} {target_tip}\n"
                f"option no-deref\ncreate {marker} {candidate}\nprepare\ncommit\n").encode()
        return self.run("update-ref", "--stdin", "-m", "agent-bridge V2 verified integration",
                        data=data, allowed=(0, 1, 128), lock_fd=lock_fd)

    def land_package(self, ref, target_tip, candidate, markers, lock_fd):
        """CAS-land one package and publish evidence markers for its intents."""
        lines = ["start", "option no-deref", f"update {ref} {candidate} {target_tip}"]
        for marker in markers:
            # ``update`` is intentionally used for both new and recovered
            # package members: recovery may replace a marker from an earlier
            # independently verified attempt without a second delivery ref.
            lines.extend(["option no-deref", f"update {marker} {candidate}"])
        lines.extend(["prepare", "commit", ""])
        return self.run("update-ref", "--stdin", "-m", "agent-bridge V2 verified package integration",
                        data="\n".join(lines).encode(), allowed=(0, 1, 128), lock_fd=lock_fd)
