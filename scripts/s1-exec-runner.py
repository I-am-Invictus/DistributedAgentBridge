"""Runs inside the fixed systemd root, never in the trusted runtime."""

import base64
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys


def main():
    verb = sys.argv[1]
    data = json.loads(sys.stdin.buffer.read(24 * 1024 * 1024 + 1))
    revision = data["revision"]
    if not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError("exact SHA-1 revision required")
    state = Path(os.environ["STATE_DIRECTORY"]) if verb != "verify" else Path("/tmp")
    repo = state / "repo"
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

    if verb != "export" and not repo.exists():
        repo.mkdir()
        try:
            git("init", "--quiet", "--template=", "--object-format=sha1")
            git("index-pack", "--stdin", "--strict", input=base64.b64decode(data["pack"], validate=True),
                stdout=subprocess.DEVNULL)
            git("checkout", "--quiet", "--detach", revision)
            git("config", "user.name", "Isolated Worker")
            git("config", "user.email", "worker@example.invalid")
        except Exception:
            shutil.rmtree(repo)
            raise
    if verb == "export":
        base = data["base"]
        if not re.fullmatch(r"[a-f0-9]{40}", base):
            raise ValueError("exact base required")
        git("pack-objects", "--revs", "--stdout", "--threads=1", input=f"{revision}\n^{base}\n".encode())
        return 0
    if verb == "verify":
        os.chdir(repo)
        os.execvpe(data["argv"][0], data["argv"], env)
    return subprocess.run(data["argv"], cwd=repo, env=env, input=data["instruction"].encode()).returncode


if __name__ == "__main__":
    sys.exit(main())
