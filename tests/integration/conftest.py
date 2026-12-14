"""Shared helpers for Phase 4C process-level integration tests.

These tests spawn real subprocesses (the runtime daemon and daemon-backed
MCP servers) and talk to them over real loopback HTTP / MCP stdio. They are
fully isolated: every test gets its own disposable database, worker config,
and loopback port under ``tmp_path``; no production resource (database,
service, port, tunnel, or repository) is ever touched.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
VENV_PYTHON = str(REPO_ROOT / ".venv" / "bin" / "python")

# tests/fake_opencode.py lives in the parent test directory; make it
# importable from integration tests (pytest only inserts this directory).
_TESTS_DIR = str(REPO_ROOT / "tests")
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)


def free_port() -> int:
    """Bind port 0, read the assigned port, release it. Small TOCTOU race
    window; acceptable for isolated test ports on loopback."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def clean_env(token: str, **extra: str) -> dict[str, str]:
    """A minimal environment: no inherited AGENT_BRIDGE_* or production
    credentials can leak into the subprocess."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "AGENT_BRIDGE_RUNTIME_TOKEN": token,
    }
    env.update(extra)
    return env


def http_request(
    port: int,
    path: str,
    token: str,
    *,
    method: str = "GET",
    body: Optional[dict] = None,
    timeout: float = 10.0,
) -> tuple[int, Any]:
    """One HTTP request against the runtime; returns ``(status, parsed)``."""
    url = f"http://127.0.0.1:{port}{path}"
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Authorization", f"Bearer {token}")
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, {"raw": raw[:200].decode(errors="replace")}


class DaemonProcess:
    """The runtime daemon as a real subprocess."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        token: str = "integration-token",
        port: Optional[int] = None,
        db_name: str = "jobs.db",
        config_name: str = "workers.yaml",
        extra_args: Optional[list[str]] = None,
    ) -> None:
        self.token = token
        self.port = port if port is not None else free_port()
        self.db_path = str(tmp_path / db_name)
        self.config_path = str(tmp_path / config_name)
        self.lease_path = self.db_path + ".lease"
        self._proc: Optional[subprocess.Popen] = None
        self._extra_args = extra_args or []

    def write_config(self, text: str) -> None:
        Path(self.config_path).write_text(text)

    @property
    def proc(self) -> subprocess.Popen:
        assert self._proc is not None, "daemon not started"
        return self._proc

    def start(self) -> "DaemonProcess":
        cmd = [
            VENV_PYTHON,
            "-m",
            "agent_bridge.runtime",
            "--db",
            self.db_path,
            "--config",
            self.config_path,
            "--host",
            "127.0.0.1",
            "--port",
            str(self.port),
            *self._extra_args,
        ]
        log = open(self.db_path + ".daemon.log", "ab")
        self._proc = subprocess.Popen(
            cmd,
            stdout=log,
            stderr=subprocess.STDOUT,
            env=clean_env(self.token),
            cwd=str(REPO_ROOT),
        )
        return self

    def wait_ready(self, timeout: float = 15.0) -> dict:
        deadline = time.monotonic() + timeout
        last_error: Optional[BaseException] = None
        while time.monotonic() < deadline:
            if self._proc is not None and self._proc.poll() is not None:
                raise RuntimeError(
                    f"daemon exited early with code {self._proc.returncode}"
                )
            try:
                status, payload = http_request(self.port, "/health", self.token)
                if status == 200 and payload.get("ready"):
                    return payload
            except (urllib.error.URLError, OSError, ValueError) as exc:
                last_error = exc
            time.sleep(0.1)
        raise TimeoutError(
            f"daemon not ready on port {self.port}: {last_error}"
        )

    def rpc(self, op: str, params: Optional[dict] = None) -> tuple[int, Any]:
        return http_request(
            self.port,
            "/v1/rpc",
            self.token,
            method="POST",
            body={
                "protocol_version": 1,
                "op": op,
                "params": params or {},
            },
        )

    def terminate(self, timeout: float = 15.0) -> int:
        """SIGTERM; the daemon must exit 0 after graceful shutdown."""
        assert self._proc is not None
        self._proc.send_signal(signal.SIGTERM)
        try:
            return self._proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            raise

    def kill(self) -> int:
        """SIGKILL: simulate a crash (no graceful shutdown)."""
        assert self._proc is not None
        self._proc.kill()
        return self._proc.wait(timeout=10)

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None


class McpBridge:
    """A daemon-backed MCP server subprocess speaking real MCP over stdio."""

    def __init__(
        self,
        runtime_port: int,
        token: str = "integration-token",
        log_path: Optional[Path] = None,
    ) -> None:
        self._token = token
        self._params_dict = {
            "command": VENV_PYTHON,
            "args": [
                "-m",
                "agent_bridge",
                "--mode",
                "daemon",
                "--runtime-url",
                f"http://127.0.0.1:{runtime_port}",
            ],
            "env": clean_env(token),
            "cwd": str(REPO_ROOT),
        }
        self._log = open(log_path, "ab") if log_path else None
        self._session = None
        self._stdio_cm = None

    async def __aenter__(self) -> "McpBridge":
        from mcp import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client

        params = StdioServerParameters(**self._params_dict)
        self._stdio_cm = stdio_client(params, errlog=self._log)
        read, write = await self._stdio_cm.__aenter__()
        self._session = ClientSession(read, write, read_timeout_seconds=30.0)
        await self._session.__aenter__()
        await self._session.initialize()
        return self

    async def __aexit__(self, *exc_info) -> None:
        try:
            if self._session is not None:
                await self._session.__aexit__(None, None, None)
        except BaseException:
            pass
        try:
            if self._stdio_cm is not None:
                await self._stdio_cm.__aexit__(None, None, None)
        except BaseException:
            pass
        if self._log is not None:
            self._log.close()

    async def tool(self, name: str, **arguments) -> Any:
        result = await self._session.call_tool(name, arguments)
        if result.is_error:
            text = "".join(
                block.text
                for block in result.content
                if getattr(block, "type", "") == "text"
            )
            raise RuntimeError(f"tool {name} failed: {text}")
        return result.structured_content

    async def wait_terminal(self, job_id: str, timeout: float = 30.0) -> dict:
        deadline = time.monotonic() + timeout
        last: dict = {}
        while time.monotonic() < deadline:
            last = await self.tool("worker_status", job_id=job_id)
            if last.get("is_terminal"):
                return last
            await _asleep(0.1)
        raise TimeoutError(f"job {job_id} not terminal in {timeout}s: {last}")


async def _asleep(seconds: float) -> None:
    import asyncio

    await asyncio.sleep(seconds)