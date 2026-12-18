"""Runs inside the fixed systemd root, never in the trusted runtime."""

import base64
import ctypes
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile


OPENCODE = "/opencode"
INFERENCE_SOCKET = "/inference.sock"
WORKER_EXECUTION_SECONDS = 1200
WORKER_CONTEXT_TOKENS = 131072
WORKER_OUTPUT_TOKENS = 32768
MAX_PAYLOAD = 24 * 1024 * 1024
MAX_PACK = 16 * 1024 * 1024
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
ROLES = {"worker", "chief_engineer", "engineering_manager"}


class ModelOutputLimit(ValueError):
    pass


def check_opencode(data, route):
    fields = {"revision", "instruction", "role", "model", "route"}
    worker = data.get("role") == "worker"
    if worker:
        fields.update(("pack", "start_revision"))
    if (set(data) != fields or data["route"] != route or route not in ("a", "b")
            or data["role"] not in ROLES or not MODEL.fullmatch(data["model"])
            or not data["instruction"].strip() or len(data["instruction"].encode()) > 64 * 1024
            or (worker and len(data["pack"]) > 4 * ((MAX_PACK + 2) // 3))):
        raise ValueError("invalid OpenCode request")
    return worker


def final_text(events, max_chars=6000):
    def structured(text):
        try:
            value = json.loads(text)
        except (TypeError, ValueError):
            return False
        return (isinstance(value, dict) and set(value) == {"version", "kind", "payload"}
                and value.get("version") == 1 and isinstance(value.get("kind"), str)
                and isinstance(value.get("payload"), dict))

    parts = {}
    final = None
    last_completed = None
    last_text = None
    event_types = []
    finish_reason = None
    remaining = 8 * 1024 * 1024
    while line := events.readline(min(remaining, 1024 * 1024) + 1):
        remaining -= len(line)
        if remaining < 0 or len(line) > 1024 * 1024 or not line.endswith(b"\n"):
            raise ValueError("OpenCode event limit exceeded")
        # The CLI also writes human-readable permission warnings to stdout.
        if not line.startswith(b"{"):
            continue
        event = json.loads(line)
        kind = event["type"]
        if len(event_types) < 16:
            event_types.append(kind)
        if kind == "error":
            raise ValueError("OpenCode emitted a session error")
        if kind == "step_start":
            parts.clear()
            final = None
        elif kind == "text":
            part = event["part"]
            parts[part["id"]] = part["text"]
            if part["text"].strip() and structured(part["text"].strip()):
                last_text = part["text"].strip()
        elif kind == "step_finish":
            reason = event["part"]["reason"]
            finish_reason = reason
            if reason == "length":
                raise ModelOutputLimit("model output token limit reached")
            if reason == "stop":
                candidate = "\n".join(parts.values()).strip()
                if candidate and structured(candidate):
                    last_completed = candidate
                final = candidate or None
            else:
                final = None
            parts.clear()
    if not final:
        final = last_completed or last_text
    if not final or not structured(final) or parts or len(final) > max_chars or re.search(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", final):
        raise ValueError("no bounded final OpenCode text; events=%s finish_reason=%s parts=%d final_chars=%d" %
                         (','.join(event_types), finish_reason, len(parts), len(final or '')))
    return final.encode("utf-8")


def run_opencode(data, repo, env):
    # Only the runner may write the transport's stdout, not a tool opening its proc fd.
    if ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE
        raise OSError("cannot protect runner pipes")
    worker = repo is not None
    role, model = data["role"], data["model"]
    with tempfile.TemporaryDirectory(prefix="opencode-") as temp, socket.socket(socket.AF_INET) as listener:
        clean = Path(temp)
        work = clean / "work"
        work.mkdir()
        env = {**env, "HOME": temp, **{f"XDG_{part.upper()}_HOME": str(clean / part)
                                      for part in ("config", "data", "state", "cache")}}
        listener.bind(("127.0.0.1", 0))
        listener.listen(4)
        port = listener.getsockname()[1]
        config = {
            "$schema": "https://opencode.ai/config.json", "autoupdate": False, "share": "disabled",
            "snapshot": False, "lsp": False, "formatter": False, "compaction": {"auto": False},
            "enabled_providers": ["dab-local"], "model": f"dab-local/{model}",
            "small_model": f"dab-local/{model}",
            "provider": {"dab-local": {
                "npm": "@ai-sdk/openai-compatible", "name": "S1 local inference",
                "options": {"baseURL": f"http://127.0.0.1:{port}/v1", "apiKey": "local"},
                "models": {model: {"name": model, "limit": {
                                    "context": WORKER_CONTEXT_TOKENS if worker else 32768,
                                    "output": WORKER_OUTPUT_TOKENS if worker else 4096},
                                   "tool_call": worker, "attachment": False}},
            }},
            # OpenCode prepends a step-limit reminder on the last allowed step.
            "agent": {f"dab-{role}": {"mode": "primary", "steps": 24 if worker else 2}},
        }
        if role != "worker":
            # Leave room for the strict action envelope within the existing output budget.
            config["provider"]["dab-local"]["options"]["headers"] = {"X-DAB-Structured-Decision": "1"}
        permissions = {"*": "deny"}
        if worker:
            permissions.update(dict.fromkeys(("read", "glob", "grep", "list", "bash", "edit"), "allow"))
        env.update({
            "SHELL": "/bin/bash", "PWD": str(work), "OPENCODE_CONFIG_CONTENT": json.dumps(config),
            "OPENCODE_PERMISSION": json.dumps(permissions), "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
            "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1", "OPENCODE_DISABLE_EXTERNAL_SKILLS": "1",
            "OPENCODE_DISABLE_CLAUDE_CODE": "1", "OPENCODE_DISABLE_MODELS_FETCH": "1",
            "OPENCODE_DISABLE_LSP_DOWNLOAD": "1", "OPENCODE_DISABLE_AUTOUPDATE": "1",
            "npm_config_offline": "true",
            "GIT_CONFIG_COUNT": "3", "GIT_CONFIG_KEY_0": "core.hooksPath", "GIT_CONFIG_VALUE_0": "/dev/null",
            "GIT_CONFIG_KEY_1": "core.fsmonitor", "GIT_CONFIG_VALUE_1": "false",
            "GIT_CONFIG_KEY_2": "protocol.allow", "GIT_CONFIG_VALUE_2": "never",
        })
        # Hand a single prebound loopback listener to the in-jail byte relay.
        relay = """import os, sys
fd = int(sys.argv[1])
if fd != 3:
    os.dup2(fd, 3)
    os.close(fd)
os.set_inheritable(3, True)
program = '/usr/lib/systemd/systemd-socket-proxyd'
os.execve(program, [program, '--connections-max=4', sys.argv[2]],
          {'LISTEN_PID': str(os.getpid()), 'LISTEN_FDS': '1'})
"""
        with subprocess.Popen([sys.executable, "-I", "-c", relay, str(listener.fileno()), INFERENCE_SOCKET],
                              pass_fds=(listener.fileno(),), stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env) as proxy:
            listener.close()
            try:
                with tempfile.TemporaryFile() as events:
                    subprocess.run(
                        [OPENCODE, "run", "--pure", "--format", "json", "--title", "S1 execution",
                         "--model", f"dab-local/{model}", "--agent", f"dab-{role}", "--dir", str(repo or work)],
                        cwd=work, env=env, input=data["instruction"].encode(), stdout=events,
                         stderr=subprocess.DEVNULL, check=True,
                         timeout=WORKER_EXECUTION_SECONDS if worker else 175,
                    )
                    events.seek(0)
                    return final_text(events, max_chars=24000 if worker else 12000)
            finally:
                if proxy.poll() is None:
                    proxy.kill()


def main():
    verb = sys.argv[1]
    raw = sys.stdin.buffer.read(MAX_PAYLOAD + 1)
    if len(raw) > MAX_PAYLOAD:
        raise ValueError("request exceeds transport limit")
    data = json.loads(raw)
    revision = data["revision"]
    start_revision = data.get("start_revision", revision)
    if not re.fullmatch(r"[a-f0-9]{40}", revision) or not re.fullmatch(r"[a-f0-9]{40}", start_revision):
        raise ValueError("exact SHA-1 revision required")
    state = Path(os.environ["STATE_DIRECTORY"]) if verb != "verify" else Path("/tmp")
    repo = state / "repo"
    if verb == "opencode":
        worker = check_opencode(data, sys.argv[2])
        if not worker and (repo.exists() or repo.is_symlink()):
            raise ValueError("nonworker requires a separate identity without candidate state")
    home = state / "home"
    home.mkdir(exist_ok=True)
    env = {
        "HOME": str(home), "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "TMPDIR": "/tmp",
        "XDG_CONFIG_HOME": str(home / "config"), "XDG_DATA_HOME": str(home / "data"),
        "XDG_CACHE_HOME": str(home / "cache"), "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_TERMINAL_PROMPT": "0",
    }

    def git(*args, **kwargs):
        return subprocess.run(["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "-C", str(repo), *args],
                              env=env, check=True, **kwargs)

    if verb != "export" and (verb != "opencode" or worker) and not repo.exists():
        repo.mkdir()
        try:
            git("init", "--quiet", "--template=", "--object-format=sha1")
            pack = base64.b64decode(data["pack"], validate=True)
            if verb == "opencode" and len(pack) > MAX_PACK:
                raise ValueError("pack exceeds transport limit")
            git("index-pack", "--stdin", "--strict", input=pack, stdout=subprocess.DEVNULL)
            git("checkout", "--quiet", "--detach", start_revision)
            git("config", "user.name", "Isolated Worker")
            git("config", "user.email", "worker@example.invalid")
        except Exception:
            shutil.rmtree(repo)
            raise
    if verb == "export":
        base = data["base"]
        if not re.fullmatch(r"[a-f0-9]{40}", base):
            raise ValueError("exact base required")
        if "checkpoint_files" in data:
            files = data["checkpoint_files"]
            if not isinstance(files, list) or not 1 <= len(files) <= 32 or any(
                    not isinstance(p, str) or any(part in {"", ".", "..", ".git"}
                    for part in p.split("/")) for p in files):
                raise ValueError("invalid checkpoint scope")
            # Start from the assignment base, not the worker-controlled index or HEAD.
            with tempfile.TemporaryDirectory(prefix="checkpoint-") as temp:
                env["GIT_INDEX_FILE"] = str(Path(temp) / "index")
                git("read-tree", base)
                tracked = set(git("ls-files", "-z", stdout=subprocess.PIPE).stdout.split(b"\0"))
                for path in files:
                    candidate = repo / path
                    if candidate.is_dir() and not candidate.is_symlink():
                        raise ValueError("checkpoint path must be a file")
                    if os.path.lexists(candidate) or os.fsencode(path) in tracked:
                        git("--literal-pathspecs", "add", "-A", "--", path)
                tree = git("write-tree", stdout=subprocess.PIPE).stdout.strip().decode("ascii")
                env.update(GIT_AUTHOR_DATE="@1 +0000", GIT_COMMITTER_DATE="@1 +0000")
                revision = git("-c", "commit.gpgSign=false", "-c", "user.name=Worker Checkpoint", "-c",
                               "user.email=checkpoint@example.invalid", "commit-tree", tree, "-p", base,
                               input=b"Unsubmitted worker checkpoint\n", stdout=subprocess.PIPE).stdout.strip().decode("ascii")
            sys.stdout.buffer.write((revision + "\n").encode())
            sys.stdout.buffer.flush()
        git("pack-objects", "--revs", "--stdout", "--threads=1", input=f"{revision}\n^{base}\n".encode())
        return 0
    if verb == "verify":
        os.chdir(repo)
        os.execvpe(data["argv"][0], data["argv"], env)
    if verb == "opencode":
        if worker and git("rev-parse", "--verify", "HEAD", stdout=subprocess.PIPE).stdout.strip() != start_revision.encode():
            raise ValueError("candidate checkout does not match the requested starting revision")
        try:
            sys.stdout.buffer.write(run_opencode(data, repo if worker else None, env))
        except ModelOutputLimit:
            print("DAB_S1_MODEL_OUTPUT_LIMIT", file=sys.stderr)
            return 1
        return 0
    return subprocess.run(data["argv"], cwd=repo, env=env, input=data["instruction"].encode()).returncode


if __name__ == "__main__":
    sys.exit(main())
