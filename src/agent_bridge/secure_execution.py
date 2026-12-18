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
WORKER_BROKER_TIMEOUT_SECONDS = 1310


class IsolatedTurnFailed(RuntimeError):
    """The broker exited without a successful model result."""


class IsolatedTurnCancelled(RuntimeError):
    """The turn was fenced before launch or its broker returned after stop."""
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


def pack(path, revision, base=None, include=()):
    revs = oid(revision) + "\n"
    revs += "".join(f"{oid(item)}\n" for item in include)
    revs += f"^{oid(base)}\n" if base else ""
    return git_bounded(path, "pack-objects", "--revs", "--stdout", "--threads=1", data=revs.encode())


@dataclass(frozen=True)
class OpenCodeRole:
    principal_id: str
    route: str
    model: str
    worker_slot: str | None = None
    inference_host: str | None = None

    def __post_init__(self):
        if (not isinstance(self.principal_id, str) or not self.principal_id
                or self.route not in ('a', 'b') or not isinstance(self.model, str)
                or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}', self.model)
                or self.worker_slot not in (None, 'a', 'b')
                or (self.inference_host is not None and (not isinstance(self.inference_host, str)
                    or not re.fullmatch(r'[A-Za-z0-9.-]{1,128}', self.inference_host)))):
            raise ValueError('invalid confined OpenCode role')

    @property
    def endpoint_key(self):
        return f'systemd-s1-opencode-{self.route}'


@dataclass(frozen=True)
class SecureExecutionConfig:
    quarantine_root: Path
    worker_command: tuple[str, ...]
    worker_principals: tuple[str, ...] = ()
    backend: str = "systemd-s1"
    opencode_roles: tuple[OpenCodeRole, ...] = ()

    def __post_init__(self):
        if (self.backend != "systemd-s1" or not self.quarantine_root.is_absolute()
                or not self.worker_command or not all(isinstance(arg, str) and arg for arg in self.worker_command)
                or not self.worker_command[0].startswith("/usr/bin/")
                or not all(isinstance(principal, str) and principal for principal in self.worker_principals)):
            raise ValueError("invalid S1 secure execution configuration")


class SecureExecution:
    def __init__(self, config):
        self.config = config
        self.roles = {role.principal_id: role for role in config.opencode_roles}
        if len(self.roles) != len(config.opencode_roles):
            raise ValueError('duplicate confined OpenCode principal')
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
        if not directory.is_dir() or (directory / "result.json").exists():
            return False
        self._save(directory, "cancelled", b"")
        if not (directory / 'started').exists():
            return True  # _start followed by the marker check cannot launch
        return self._stop_unit(kind, identity)

    def inspect_worker(self, activation_id):
        """Return authoritative bounded evidence for one isolated Worker.

        The broker owns the systemd namespace; this method never infers
        liveness from a missing temporary directory.
        """
        identity = digest(canonical({"activation": activation_id}))[:32]
        directory = self.root / f"worker-{identity}"
        try:
            result = subprocess.run(
                ["/usr/bin/sudo", "-n", BROKER, "inspect-worker", identity],
                check=False, capture_output=True, timeout=5, env=GIT_ENV,
            )
            states = result.stdout.decode("ascii", "replace").splitlines()
            active_state = states[0].strip() if states else "unknown"
            sub_state = states[1].strip() if len(states) > 1 else "unknown"
        except (OSError, subprocess.TimeoutExpired):
            active_state, sub_state = "unknown", "unknown"
        transfer = False
        candidate = False
        for candidate_binding in self.root.glob("transfer-*/binding.json"):
            try:
                binding = json.loads(candidate_binding.read_bytes())
            except (OSError, ValueError):
                continue
            if binding.get("activation") == activation_id:
                transfer = True
                candidate = (candidate_binding.parent / "candidate.pack").is_file()
                break
        return {
            "identity": identity,
            "active": active_state in {"active", "activating", "deactivating"},
            "active_state": active_state,
            "sub_state": sub_state,
            "journal_exists": directory.is_dir(),
            "result_exists": (directory / "result.json").is_file(),
            "action_exists": (directory / "action.json").is_file(),
            "failure_exists": (directory / "failure.json").is_file(),
            "transfer_exists": transfer,
            "candidate_exists": candidate,
        }

    def _invoke(self, verb, identity, payload, limit, *, timeout=None):
        kind = "verify" if verb == "verify" else "worker"
        with tempfile.TemporaryFile() as source:
            source.write(canonical(payload))
            source.seek(0)
            argv = ["/usr/bin/sudo", "-n", BROKER, verb, identity]
            if verb == "opencode":
                argv.append(payload['route'])
            try:
                proc = subprocess.Popen(argv, stdin=source,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=GIT_ENV)
            except OSError:
                return None, b"", b"", "unavailable"
            output = {"stdout": bytearray(), "stderr": bytearray()}
            deadline = time.monotonic() + (timeout if timeout is not None else (190 if verb == "opencode" else 24))
            cancelled = self.root / f'{kind}-{identity}' / 'cancelled'
            failure = "unresolved"
            try:
                with selectors.DefaultSelector() as sel:
                    for stream in output:
                        sel.register(getattr(proc, stream), selectors.EVENT_READ, stream)
                    while sel.get_map():
                        if time.monotonic() >= deadline:
                            failure = "timeout"
                            return None, b"", b"", failure
                        if verb != 'export' and cancelled.exists():
                            # The submitted start may not yet be visible to systemd.
                            # Keep observing until this exact broker process exits.
                            self._stop_unit(kind, identity)
                        for key, _ in sel.select(min(.25, max(0, deadline - time.monotonic()))):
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
        return self.turn(binding, instruction, 'worker', git=git)

    def turn(self, binding, instruction, role, *, git=None):
        if git is not None and binding["repo"] != git.identity():
            raise IntegrationPrecheckError("worker repository identity changed", "artifact")
        identity, directory = self._journal("worker", binding)
        action = directory / "action.json"
        if action.exists():
            return identity, action.read_text()
        base = oid(binding["base"]) if git is not None else '0' * 40
        payload = {"revision": base, "instruction": instruction}
        if git is not None:
            seed = binding.get("start_revision", base)
            payload["start_revision"] = seed
            payload['pack'] = base64.b64encode(pack(git.path, base, include=(seed,) if seed != base else ())).decode()
        configured = self.roles.get(binding['principal'])
        if configured:
            verb = 'opencode'
            payload.update(role=role, model=configured.model, route=configured.route)
        elif git is not None and not self.roles:
            verb = 'worker'
            payload['argv'] = self.config.worker_command
        else:
            raise IntegrationPrecheckError('no confined OpenCode binding', 'infrastructure')
        if not self._start(directory):
            raise IntegrationPrecheckError("worker execution outcome is unresolved", "infrastructure")
        if (directory / 'cancelled').exists():
            raise IsolatedTurnCancelled('isolated execution was fenced before launch')
        code, out, err, failure = self._invoke(
            verb, identity, payload, 24000 if configured else 6000,
            timeout=WORKER_BROKER_TIMEOUT_SECONDS if verb == "opencode" and role == "worker" else None,
        )
        if code != 0 or failure or (directory / "cancelled").exists():
            self._save(directory, "failure.json", canonical({"exit_code": code, "failure": failure,
                   "stderr": err.decode(errors="replace")}))
            message = f'isolated {role} did not finish successfully ({failure or code}); inspect execution {identity}'
            if verb == 'opencode' and code == 1 and failure is None and b'DAB_S1_MODEL_OUTPUT_LIMIT' in err.splitlines():
                message = (f'Model output token limit reached; no final engineering response was accepted. '
                           f'Narrow the request to one decision before retrying. Execution: {identity}.')
            if code is not None:
                if (directory / 'cancelled').exists() and failure is None:
                    raise IsolatedTurnCancelled('isolated broker returned after cancellation')
                if not (directory / 'cancelled').exists():
                    raise IsolatedTurnFailed(message)
            raise IntegrationPrecheckError(message, 'infrastructure')
        text = out.decode("utf-8")
        self._save(directory, action.name, out)
        return identity, text

    def transfer(self, git, identity, binding, revision, current):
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
        self._import_snapshot(git, binding, revision, current, raw, directory,
                              f"refs/agent-bridge/candidates/{transfer}")

    def checkpoint(self, git, activation, expected, current):
        identity, origin, binding = self.assignment(activation.activation_id)
        if identity != activation.session_id or any(binding.get(k) != v for k, v in expected.items()):
            raise IntegrationPrecheckError("checkpoint origin does not match current assignment", "artifact")
        if not ((origin / "failure.json").is_file() or (origin / "action.json").is_file()):
            raise IntegrationPrecheckError("checkpoint requires a recorded terminal runner outcome", "artifact")
        current()
        ref = f"refs/agent-bridge/checkpoints/{identity}"
        record = origin / "checkpoint.json"
        if record.exists():
            revision = oid(json.loads(record.read_bytes())["candidate"])
            if git.ref(ref) != revision:
                raise IntegrationPrecheckError("checkpoint anchor changed", "artifact")
            git.validate_source(revision, binding["base"], binding["base"], binding["files"])
            return revision
        code, out, _, failure = self._invoke("export", identity, {"revision": binding["base"],
            "base": binding["base"], "checkpoint_files": binding["files"]}, MAX_PACK + 41)
        if code != 0 or failure or out[40:45] != b"\nPACK":
            raise IntegrationPrecheckError("confined checkpoint export failed", "artifact")
        revision = oid(out[:40].decode("ascii", errors="replace"))
        self._import_snapshot(git, binding, revision, current, out[41:], origin, ref, record.name)
        return revision

    def _import_snapshot(self, git, binding, revision, current, raw, directory, ref, record="validated.json"):
        from .verified_git import VerifiedGit

        if len(raw) > MAX_PACK or not raw.startswith(b"PACK"):
            raise IntegrationPrecheckError("invalid snapshot pack", "artifact")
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
        existing = git.ref(ref)
        if existing is None:
            git.run("update-ref", "--no-deref", ref, revision, "0" * 40)
        elif existing != revision:
            raise IntegrationPrecheckError("candidate anchor identity changed", "artifact")
        self._save(directory, record, canonical({"transfer_id": ref.rsplit("/", 1)[-1], "pack_sha256": digest(raw),
                   "bytes": len(raw), "candidate": revision, "import_sha256": digest(exact)}))
