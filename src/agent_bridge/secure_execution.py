"""S1 runtime side: fixed broker protocol, private journals and Git quarantine."""

import base64
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import shlex
import subprocess
import tempfile
import time

from .integration import IntegrationPrecheckError

MAX_PACK = 16 * 1024 * 1024
MAX_OUTPUT = 64 * 1024
BROKER = "/opt/dab-s1/broker"
GIT_ENV = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_NO_REPLACE_OBJECTS": "1",
           "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"}


def canonical(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def oid(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{40}", value):
        raise IntegrationPrecheckError("secure execution requires exact SHA-1 object IDs", "artifact")
    return value


def git_bounded_result(path, *args, data=None, limit=MAX_PACK, lock_fd=None, env=None):
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            result = subprocess.run(
                ["/usr/bin/prlimit", f"--fsize={MAX_PACK}", "--as=805306368", "--cpu=15", "--",
                 "/usr/bin/git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
                 "-c", "protocol.allow=never", "-C", str(path), *args],
                input=data if data is not None else b"", stdout=out, stderr=err, env=env or GIT_ENV, timeout=20,
                pass_fds=() if lock_fd is None else (lock_fd,),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise IntegrationPrecheckError("bounded Git command unavailable", "infrastructure") from exc
        if out.tell() > limit:
            raise IntegrationPrecheckError(f"bounded Git {args[0]} failed or exceeded limits", "artifact")
        out.seek(0)
        err.seek(0)
        return subprocess.CompletedProcess(result.args, result.returncode, out.read(limit + 1), err.read(MAX_OUTPUT))


def git_bounded(path, *args, data=None):
    result = git_bounded_result(path, *args, data=data)
    if result.returncode:
        raise IntegrationPrecheckError(f"bounded Git {args[0]} failed", "artifact")
    return result.stdout


def pack(path, revision, base=None):
    revs = oid(revision) + "\n" + (f"^{oid(base)}\n" if base else "")
    return git_bounded(path, "pack-objects", "--revs", "--stdout", "--threads=1", data=revs.encode())


@dataclass(frozen=True)
class SecureExecutionConfig:
    quarantine_root: Path
    worker_command: tuple[str, ...]
    worker_principals: tuple[str, ...] = ()
    backend: str = "systemd-s1"

    def __post_init__(self):
        if (self.backend != "systemd-s1" or not self.quarantine_root.is_absolute()
                or not self.worker_command or not all(isinstance(arg, str) and arg for arg in self.worker_command)
                or not self.worker_command[0].startswith("/usr/bin/")
                or not all(isinstance(principal, str) and principal for principal in self.worker_principals)):
            raise ValueError("invalid S1 secure execution configuration")


class SecureExecution:
    def __init__(self, config):
        self.config = config
        self.root = config.quarantine_root
        self.root.mkdir(mode=0o700, exist_ok=True)
        st = self.root.stat()
        if self.root.resolve() != self.root or st.st_uid != os.geteuid() or st.st_mode & 0o077:
            raise ValueError("secure quarantine must be runtime-owned, private and canonical")

    @staticmethod
    def bind_store(store, secure):
        with store.lock, store.connection:
            store.connection.execute("BEGIN IMMEDIATE")
            old = store.connection.execute("SELECT backend, quarantine_root FROM v2_secure_execution_policy").fetchone()
            policy = (secure.config.backend, str(secure.root)) if secure else None
            if old is not None and tuple(old) != policy:
                raise ValueError("secure execution policy is missing or would retarget this database")
            if old is None and policy is not None:
                store.connection.execute("INSERT INTO v2_secure_execution_policy VALUES (1, ?, ?)", policy)

    @staticmethod
    def _save(directory, name, data):
        fd, path = tempfile.mkstemp(dir=directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(path, directory / name)
            fd = os.open(directory, os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            Path(path).unlink(missing_ok=True)

    def _journal(self, kind, binding):
        key = {"activation": binding["activation"]} if kind == "worker" else binding
        identity = digest(canonical(key))[:32]
        directory = self.root / f"{kind}-{identity}"
        directory.mkdir(mode=0o700, exist_ok=True)
        manifest = directory / "binding.json"
        raw = canonical(binding)
        if manifest.exists() and manifest.read_bytes() != raw:
            raise IntegrationPrecheckError("secure journal binding differs", "artifact")
        if not manifest.exists():
            self._save(directory, manifest.name, raw)
        return identity, directory

    def assignment(self, activation_id):
        identity = digest(canonical({"activation": activation_id}))[:32]
        directory = self.root / f"worker-{identity}"
        if not (directory / "binding.json").is_file():
            raise IntegrationPrecheckError("secure assignment is missing", "artifact")
        return identity, directory, json.loads((directory / "binding.json").read_bytes())

    @staticmethod
    def _stop_unit(kind, identity):
        try:
            result = subprocess.run(["/usr/bin/sudo", "-n", BROKER, f"stop-{kind}", identity],
                                    timeout=5, env=GIT_ENV, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return result.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def cancel(self, kind, identity):
        if kind not in {"worker", "verify"} or not re.fullmatch(r"[a-f0-9]{32}", identity):
            return False
        directory = self.root / f"{kind}-{identity}"
        if not (directory / "started").is_file() or (directory / "result.json").exists():
            return False
        self._save(directory, "cancelled", b"")
        return self._stop_unit(kind, identity)

    def _invoke(self, verb, identity, payload, limit):
        kind = "verify" if verb == "verify" else "worker"
        with tempfile.TemporaryFile() as source:
            source.write(canonical(payload))
            source.seek(0)
            try:
                proc = subprocess.Popen(["/usr/bin/sudo", "-n", BROKER, verb, identity], stdin=source,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=GIT_ENV)
            except OSError:
                return None, b"", b"", "unavailable"
            output = {"stdout": bytearray(), "stderr": bytearray()}
            deadline = time.monotonic() + 24
            failure = "unresolved"
            try:
                with selectors.DefaultSelector() as sel:
                    for stream in output:
                        sel.register(getattr(proc, stream), selectors.EVENT_READ, stream)
                    while sel.get_map():
                        if time.monotonic() >= deadline:
                            failure = "timeout"
                            return None, b"", b"", failure
                        for key, _ in sel.select(max(0, deadline - time.monotonic())):
                            chunk = os.read(key.fd, 65536)
                            if not chunk:
                                sel.unregister(key.fd)
                                continue
                            buf = output[key.data]
                            if len(buf) + len(chunk) > (limit if key.data == "stdout" else MAX_OUTPUT):
                                failure = "output_limit"
                                return None, b"", b"", failure
                            buf.extend(chunk)
                code = proc.wait(timeout=max(0.1, deadline - time.monotonic()))
                return code, bytes(output["stdout"]), bytes(output["stderr"]), None
            except subprocess.TimeoutExpired:
                return None, b"", b"", "timeout"
            finally:
                if proc.poll() is None:
                    self._stop_unit(kind, identity)
                    proc.kill()
                    proc.wait()
                proc.stdout.close()
                proc.stderr.close()

    @staticmethod
    def _start(directory):
        try:
            fd = os.open(directory / "started", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return False
        os.fsync(fd)
        os.close(fd)
        fd = os.open(directory, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        return True

    def verify(self, git, command, revision, binding):
        identity, directory = self._journal("verify", {**binding, "revision": oid(revision),
            "repo": git.identity(), "command": command, "backend": self.config.backend})
        evidence = {"executor": self.config.backend, "execution_id": identity, "merge_commit": revision,
                    "command_sha256": digest(command.encode())}
        result = directory / "result.json"
        if result.exists():
            return json.loads(result.read_bytes())
        payload = {"argv": shlex.split(command), "revision": revision,
                   "pack": base64.b64encode(pack(git.path, revision)).decode()}
        if not self._start(directory):
            return {**evidence, "status": "failed", "failure": "unresolved", "exit_code": None}
        code, out, err, failure = self._invoke("verify", identity, payload, MAX_OUTPUT)
        if (directory / "cancelled").exists():
            failure = "cancelled"
        evidence.update(status="passed" if code == 0 and failure is None else "failed", exit_code=code, failure=failure,
                        stdout=out.decode(errors="replace"), stderr=err.decode(errors="replace"))
        self._save(directory, result.name, canonical(evidence))
        return evidence

    def worker(self, git, binding, instruction):
        if binding["repo"] != git.identity():
            raise IntegrationPrecheckError("worker repository identity changed", "artifact")
        identity, directory = self._journal("worker", binding)
        action = directory / "action.json"
        if action.exists():
            return identity, action.read_text()
        base = oid(binding["base"])
        payload = {"argv": self.config.worker_command, "revision": base, "instruction": instruction,
                   "pack": base64.b64encode(pack(git.path, base)).decode()}
        if not self._start(directory):
            raise IntegrationPrecheckError("worker execution outcome is unresolved", "infrastructure")
        code, out, err, failure = self._invoke("worker", identity, payload, 6000)
        if code != 0 or (directory / "cancelled").exists():
            self._save(directory, "failure.json", canonical({"exit_code": code, "failure": failure,
                   "stderr": err.decode(errors="replace")}))
            raise IntegrationPrecheckError("isolated worker did not finish successfully", "infrastructure")
        text = out.decode("utf-8")
        self._save(directory, action.name, out)
        return identity, text

    def transfer(self, git, identity, binding, revision, current):
        from .verified_git import VerifiedGit

        transfer, directory = self._journal("transfer", {**binding, "candidate": oid(revision), "worker": identity})
        candidate = directory / "candidate.pack"
        if candidate.exists():
            with candidate.open("rb") as stream:
                raw = stream.read(MAX_PACK + 1)
        else:
            code, raw, _, _ = self._invoke("export", identity, {"revision": revision, "base": binding["base"]}, MAX_PACK)
            if code != 0 or not raw.startswith(b"PACK"):
                raise IntegrationPrecheckError("candidate transfer rejected or unavailable", "artifact")
            self._save(directory, candidate.name, raw)
        if len(raw) > MAX_PACK:
            raise IntegrationPrecheckError("candidate transfer exceeds pack limit", "artifact")
        base = binding["base"]
        with tempfile.TemporaryDirectory(dir=self.root, prefix="index-") as temp:
            git_bounded(temp, "init", "--bare", "--template=", "--object-format=sha1")
            git_bounded(temp, "index-pack", "--stdin", "--strict", data=pack(git.path, base))
            git_bounded(temp, "index-pack", "--stdin", "--strict", data=raw)
            git_bounded(temp, "fsck", "--strict", "--no-reflogs", revision)
            VerifiedGit(temp, hardened=True).validate_source(revision, base, base, binding["files"])
            exact = pack(temp, revision, base)
        current()
        git_bounded(git.path, "index-pack", "--stdin", "--strict", data=exact)
        git.validate_source(revision, base, base, binding["files"])
        current()
        ref = f"refs/agent-bridge/candidates/{transfer}"
        existing = git.ref(ref)
        if existing is None:
            git.run("update-ref", "--no-deref", ref, revision, "0" * 40)
        elif existing != revision:
            raise IntegrationPrecheckError("candidate anchor identity changed", "artifact")
        self._save(directory, "validated.json", canonical({"transfer_id": transfer, "pack_sha256": digest(raw),
                   "bytes": len(raw), "candidate": revision, "import_sha256": digest(exact)}))
