"""Small authenticated dashboard server.

The dashboard is intentionally a presentation layer. It only calls an explicit
read-only allowlist on the runtime and never forwards arbitrary RPC requests.
"""

from __future__ import annotations

import base64
import grp
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import stat
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .operator_sessions import OperatorSessionStore
from .documents import git_common_dir, read_document

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
LOG = logging.getLogger("agent_bridge_dashboard")
PROTOCOL_VERSION = 1
READ_ONLY_OPS = frozenset({
    "worker_list", "worker_status", "worker_status_many", "worker_events",
    "job_list", "telemetry_snapshot",
    "project_list", "task_list", "task_get", "bridge_metrics", "cost_status",
    "principal_pending", "principal_status", "escalation_list", "integration_list", "v2_project_projection",
    "v2_activation_list", "v2_activation_status", "v2_execution_roles", "v2_visible_projects",
})
MUTATION_OPS = frozenset({"project_create", "project_set_mode", "project_set_execution", "task_cancel",
                           "project_update_metadata", "project_provision",
                           "project_register",
                           "project_unregister", "project_delete", "project_purge",
                           "v2_set_suspension", "v2_acknowledge_responsibility", "v2_accept_milestone", "v2_correct_milestone",
                            "v2_start_chief_turn", "v2_stop_activation", "v2_activation_retry", "v2_set_activation_enabled",
                            "v2_activation_reconcile", "v2_refer_responsibility", "v2_grant_correction_revision", "v2_retry_delivery"})
V2_ACTIONS = {
    "suspension": ("v2_set_suspension", {"suspended", "expected_revision", "reason"}),
    "acknowledge": ("v2_acknowledge_responsibility", {"responsibility_id", "expected_revision"}),
    "accept": ("v2_accept_milestone", {"responsibility_id", "expected_revision", "evidence_id", "evidence_revision", "feedback"}),
    "correct": ("v2_correct_milestone", {"responsibility_id", "expected_revision", "evidence_id", "evidence_revision", "feedback", "reopen_task_ids"}),
    "retry": ("v2_activation_retry", {"activation_id", "operator_note", "recover_checkpoint"}),
    "reconcile": ("v2_activation_reconcile", {"activation_id", "expected_status", "responsibility_id", "expected_responsibility_revision", "authorization"}),
    "refer": ("v2_refer_responsibility", {"responsibility_id", "expected_revision", "intent", "instructions"}),
    "grant-correction": ("v2_grant_correction_revision", {"task_id", "submission_id", "reason"}),
    "retry-delivery": ("v2_retry_delivery", {"milestone_id", "expected_revision", "failure_event_id", "reason"}),
}
PROJECT_MODES = frozenset({"direct", "hierarchical", "graph-autonomous"})


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def json_bytes(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":"), default=str).encode("utf-8")


def safe_error(message: str) -> dict[str, str]:
    return {"message": message[:300]}


_PRIVATE_DIRECTORY_NAMES = {".ssh", ".gnupg", ".config", "credentials", "secrets", "runtime-private"}


def _registration_roots(value: Any) -> tuple[Path, ...]:
    roots: list[Path] = []
    for raw in value if isinstance(value, (list, tuple)) else str(value or "").split(","):
        if not str(raw).strip():
            continue
        root = Path(str(raw).strip()).expanduser().resolve()
        if root.is_dir() and root not in roots:
            roots.append(root)
    return tuple(roots)


def _safe_registration_path(raw: str, roots: tuple[Path, ...], *, must_exist: bool = True) -> Path:
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        raise RuntimeRejection(400, "A valid server path is required")
    path = Path(raw.strip()).expanduser().resolve(strict=False)
    if not any(path == root or path.is_relative_to(root) for root in roots):
        raise RuntimeRejection(403, "Path is outside the operator-approved directories")
    if any(part in _PRIVATE_DIRECTORY_NAMES for part in path.parts):
        raise RuntimeRejection(403, "Credential and runtime-private directories are not browseable")
    if must_exist and not path.is_dir():
        raise RuntimeRejection(404, "Directory is not available")
    return path


def _git(path: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", *args], cwd=path, check=True, capture_output=True, text=True,
            timeout=4, env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeErrorState("Git repository inspection failed") from exc
    return result.stdout.strip()


def inspect_repository(path: Path) -> dict[str, Any]:
    if not (path / ".git").exists():
        return {"is_repository": False, "accessible": True, "path": str(path)}
    try:
        top = Path(_git(path, "rev-parse", "--show-toplevel")).resolve()
        if top != path:
            return {"is_repository": False, "accessible": True, "path": str(path), "error": "Select the repository root"}
        branch = _git(path, "branch", "--show-current") or "(detached HEAD)"
        try:
            revision = _git(path, "rev-parse", "HEAD")
        except RuntimeErrorState:
            revision = None
        dirty = bool(_git(path, "status", "--porcelain=v1"))
        return {"is_repository": True, "accessible": True, "path": str(path), "branch": branch,
                "revision": revision, "dirty": dirty, "validation": "valid"}
    except RuntimeErrorState:
        return {"is_repository": True, "accessible": False, "path": str(path),
                "validation": "blocked", "error": "Git repository is not readable or has no valid HEAD"}


def _make_managed_repository_runtime_removable(path: Path) -> None:
    group_name = os.getenv("DASHBOARD_MANAGED_REPOSITORY_GROUP", "")
    if not group_name:
        return
    try:
        group_id = grp.getgrnam(group_name).gr_gid
        for current, directories, files in os.walk(path):
            os.chown(current, -1, group_id)
            os.chmod(current, 0o775)
            for name in (*directories, *files):
                item = Path(current) / name
                os.chown(item, -1, group_id)
                os.chmod(item, 0o775 if item.is_dir() else 0o664)
    except (OSError, KeyError) as exc:
        raise RuntimeErrorState("Could not establish managed repository cleanup permissions") from exc


class RuntimeErrorState(Exception):
    pass


class RuntimeRejection(RuntimeErrorState):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class RuntimeClient:
    """Authenticated runtime client with a closed read-only operation set."""

    def __init__(self, url: str, token: str, timeout: float = 4.0) -> None:
        self.url = url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def get_health(self) -> dict[str, Any]:
        return self._request("GET", "/health")

    def rpc(self, operation: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if operation not in READ_ONLY_OPS:
            raise RuntimeErrorState("dashboard operation is not read-only")
        body = json_bytes({"protocol_version": PROTOCOL_VERSION, "op": operation, "params": params or {}})
        return self._request("POST", "/v1/rpc", body)

    def mutate(self, operation: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if operation not in MUTATION_OPS:
            raise RuntimeErrorState("dashboard mutation is not authorized")
        body = json_bytes({"protocol_version": PROTOCOL_VERSION, "op": operation, "params": params or {}})
        return self._request("POST", "/v1/rpc", body)

    def _request(self, method: str, path: str, body: bytes | None = None) -> dict[str, Any]:
        request = urllib.request.Request(
            self.url + path,
            data=body,
            method=method,
            headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload = json.loads(response.read(1_500_000))
        except urllib.error.HTTPError as exc:
            try:
                error = json.loads(exc.read(8192)).get("error", {})
                message = str(error.get("message", "runtime rejected request"))
            except (ValueError, AttributeError):
                message = "runtime rejected request"
            if 400 <= exc.code < 500:
                raise RuntimeRejection(exc.code, message) from exc
            raise RuntimeErrorState("runtime did not confirm the operation") from exc
        except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise RuntimeErrorState(f"runtime unavailable: {exc}") from exc
        if not isinstance(payload, dict):
            raise RuntimeErrorState("runtime returned malformed JSON")
        if payload.get("ok") is False:
            error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
            raise RuntimeErrorState(str(error.get("message", "runtime rejected request")))
        return payload


class OpenCodeSessionClient:
    """Read-only, allowlisted access to one configured OpenCode server."""

    def __init__(self, url: str, credentials_file: str, timeout: float = 20.0, pinned_model: str | None = None) -> None:
        self.url = url.rstrip("/")
        self.credentials_file = credentials_file
        self.timeout = timeout
        self.pinned_model = pinned_model

    def _credentials(self) -> tuple[str, str]:
        values: dict[str, str] = {}
        try:
            for line in Path(self.credentials_file).read_text(encoding="utf-8").splitlines():
                if "=" in line and not line.lstrip().startswith("#"):
                    key, value = line.split("=", 1)
                    values[key.strip()] = value.strip().strip('"').strip("'")
        except (OSError, UnicodeError) as exc:
            raise RuntimeErrorState("OpenCode credentials unavailable") from exc
        username, password = values.get("OPENCODE_SERVER_USERNAME"), values.get("OPENCODE_SERVER_PASSWORD")
        if not username or not password:
            raise RuntimeErrorState("OpenCode credentials are incomplete")
        return username, password

    def _get(self, path: str) -> Any:
        username, password = self._credentials()
        token = base64.b64encode(f"{username}:{password}".encode()).decode()
        request = urllib.request.Request(self.url + path, headers={"Authorization": "Basic " + token})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read(12_000_000))
        except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise RuntimeErrorState("OpenCode session source unavailable") from exc

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        username, password = self._credentials()
        token = base64.b64encode(f"{username}:{password}".encode()).decode()
        request = urllib.request.Request(self.url + path, data=json_bytes(body) if body is not None else None,
                                         method=method, headers={"Authorization": "Basic " + token, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read(12_000_000)
                return json.loads(raw) if raw else {}
        except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise RuntimeErrorState("OpenCode session mutation failed") from exc

    def create_session(self, directory: str, title: str, model: str) -> dict[str, Any]:
        provider, model_id = model.split("/", 1)
        result = self._request("POST", "/session?directory=" + urllib.parse.quote(directory, safe=""),
                               {"title": title, "model": {"providerID": provider, "id": model_id}})
        if not isinstance(result, dict) or not result.get("id"):
            raise RuntimeErrorState("OpenCode returned an invalid session")
        return self._session(result)

    def available_models(self) -> list[dict[str, str]]:
        payload = self._get("/provider")
        connected = set(payload.get("connected", [])) if isinstance(payload, dict) else set()
        models: list[dict[str, str]] = []
        for provider in payload.get("all", []) if isinstance(payload, dict) else []:
            if not isinstance(provider, dict):
                continue
            provider_id = provider.get("id")
            if provider_id not in connected or provider_id != (self.pinned_model.split("/", 1)[0] if self.pinned_model else "openai"):
                continue
            for model_id, item in (provider.get("models") or {}).items():
                full_id = f"{provider_id}/{model_id}"
                if self.pinned_model and full_id != self.pinned_model:
                    continue
                name = item.get("name") if isinstance(item, dict) else None
                models.append({"id": full_id, "name": str(name or model_id)[:200]})
        return sorted(models, key=lambda item: item["id"])

    def prompt(self, session_id: str, text: str, model: str) -> None:
        provider, model_id = model.split("/", 1)
        self._request("POST", f"/session/{urllib.parse.quote(session_id, safe='')}/prompt_async", {
            "model": {"providerID": provider, "modelID": model_id}, "parts": [{"type": "text", "text": text}],
        })

    def abort(self, session_id: str) -> bool:
        result = self._request("POST", f"/session/{urllib.parse.quote(session_id, safe='')}/abort", {})
        return result is True or (isinstance(result, dict) and result.get("accepted") is True)

    def list_sessions(self) -> list[dict[str, Any]]:
        payload = self._get("/api/session")
        sessions = payload.get("data", []) if isinstance(payload, dict) else []
        return [self._session(item) for item in sessions if isinstance(item, dict) and item.get("id")]

    def session(self, session_id: str) -> dict[str, Any]:
        item = self._get(f"/session/{urllib.parse.quote(session_id, safe='')}")
        if not isinstance(item, dict) or item.get("id") != session_id:
            raise RuntimeErrorState("OpenCode returned an invalid session")
        return self._session(item)

    def messages(self, session_id: str, limit: int | None = None) -> list[dict[str, Any]]:
        query = f"?limit={int(limit)}" if limit else ""
        payload = self._get(f"/session/{urllib.parse.quote(session_id, safe='')}/message{query}")
        if not isinstance(payload, list):
            return []
        messages: list[dict[str, Any]] = []
        for item in payload:
            if not isinstance(item, dict):
                continue
            try:
                messages.append(self._message(item))
            except (TypeError, ValueError, KeyError):
                continue
        return messages

    def stopped(self, session_id: str) -> bool:
        messages = self.messages(session_id, limit=3)
        if not messages:
            return False
        latest = messages[-1]
        pending = any(part.get("status") in {"pending", "running"} for part in latest.get("parts", []))
        return bool(latest.get("completed_at")) and not pending

    @staticmethod
    def _session(item: dict[str, Any]) -> dict[str, Any]:
        model = item.get("model") if isinstance(item.get("model"), dict) else {}
        location = item.get("location") if isinstance(item.get("location"), dict) else {}
        timing = item.get("time") if isinstance(item.get("time"), dict) else {}
        tokens = item.get("tokens") if isinstance(item.get("tokens"), dict) else {}
        cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
        return {"id": str(item.get("id")), "title": str(item.get("title") or "Untitled session")[:200],
                "directory": str(location.get("directory") or item.get("directory") or "")[:500], "project_id": item.get("projectID"),
                "model": "/".join(str(model.get(key)) for key in ("providerID", "id") if model.get(key)) or None,
                "provider": str(model.get("providerID") or "") or None,
                "created_at": _millis_iso(timing.get("created")), "updated_at": _millis_iso(timing.get("updated")),
                "tokens": {"input": tokens.get("input"), "output": tokens.get("output"),
                           "reasoning": tokens.get("reasoning"), "cached": cache.get("read")}}

    @staticmethod
    def _message(item: dict[str, Any]) -> dict[str, Any]:
        info = item.get("info") if isinstance(item.get("info"), dict) else {}
        role = str(info.get("role") or "unknown")
        safe_parts: list[dict[str, Any]] = []
        for part in item.get("parts") or []:
            if not isinstance(part, dict) or str(part.get("type")) in {"reasoning", "thinking", "redacted-reasoning"}:
                continue
            kind = str(part.get("type") or "unknown")
            if kind == "text":
                safe_parts.append({"type": "text", "text": str(part.get("text") or "")[:20_000]})
            elif kind == "tool":
                state = part.get("state") if isinstance(part.get("state"), dict) else {}
                safe_parts.append({"type": "tool", "tool": str(part.get("tool") or "unknown")[:100],
                                   "status": str(state.get("status") or "unknown"),
                                   "output": _redact_output(state.get("output") or state.get("error")),
                                   "started_at": _millis_iso((state.get("time") or {}).get("start")),
                                   "completed_at": _millis_iso((state.get("time") or {}).get("end"))})
            elif kind == "patch":
                safe_parts.append({"type": "patch", "files": _patch_files(part)})
            elif kind in {"step-start", "step-finish"}:
                safe_parts.append({"type": kind})
        return {"id": str(info.get("id") or item.get("id") or ""), "role": role,
                 "created_at": _millis_iso((info.get("time") or {}).get("created")), "parts": safe_parts,
                 "completed_at": _millis_iso((info.get("time") or {}).get("completed")),
                 "finish": info.get("finish"),
                 "model": ((info.get("model") or {}).get("providerID") if isinstance(info.get("model"), dict) else None)}


def _millis_iso(value: Any) -> str | None:
    if not isinstance(value, (int, float)) or value <= 0:
        return None
    return datetime.fromtimestamp(value / 1000, timezone.utc).isoformat()


def _redact_output(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    text = re.sub(r"(?i)(authorization|token|password|secret|api[_-]?key)\s*[:=]\s*\S+", r"\1=[REDACTED]", text)
    return text[:12_000]


def _patch_files(part: dict[str, Any]) -> list[dict[str, Any]]:
    files = part.get("files") or part.get("file") or []
    if isinstance(files, str):
        files = [files]
    return [{"path": str(path)[:500]} for path in files[:100]] if isinstance(files, list) else []


def _collect_authorized_git(directory: str, roots: list[str]) -> dict[str, Any]:
    if not directory or not roots:
        return {"status": "unavailable", "reason": "session directory is not an authorized worktree root"}
    try:
        path = Path(directory).resolve(strict=True)
        allowed = any(path == Path(root).resolve(strict=True) or path.is_relative_to(Path(root).resolve(strict=True)) for root in roots)
    except (OSError, RuntimeError):
        return {"status": "unavailable", "reason": "registered worktree is unavailable"}
    if not allowed:
        return {"status": "unavailable", "reason": "session directory is outside authorized worktrees"}

    def git(*args: str, limit: int = 200_000) -> str:
        try:
            result = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, timeout=3, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return ""
        return result.stdout[:limit] if result.returncode == 0 else ""

    status = git("status", "--short", "--untracked-files=normal")
    files: list[dict[str, Any]] = []
    for line in status.splitlines()[:200]:
        if len(line) < 4:
            continue
        code, name = line[:2].strip() or "M", line[3:]
        files.append({"path": name[:500], "status": code})
    numstat: dict[str, tuple[int | None, int | None]] = {}
    for line in git("diff", "HEAD", "--numstat").splitlines()[:200]:
        fields = line.split("\t")
        if len(fields) >= 3:
            numstat[fields[2]] = (int(fields[0]) if fields[0].isdigit() else None, int(fields[1]) if fields[1].isdigit() else None)
    for item in files:
        item["added"], item["removed"] = numstat.get(item["path"], (None, None))
    return {"status": "ok", "branch": git("branch", "--show-current").strip() or None,
            "commit": git("rev-parse", "HEAD").strip() or None, "files": files,
            "uncommitted": bool(files), "diff": git("diff", "HEAD", "--no-ext-diff", "--unified=3"),
            "source": "authorized worktree", "observed_at": now()}


def _dt(minutes: int = 0) -> str:
    return datetime.fromtimestamp(datetime.now(timezone.utc).timestamp() - minutes * 60, timezone.utc).isoformat()


def mock_data() -> dict[str, Any]:
    """Deterministic, richly populated fixture for development and tests."""
    return {
        "health": {"status": "ok", "runtime": "mock-runtime", "ready": True, "version": "fixture", "uptime_seconds": 18420},
        "workers": [
            {"worker_id": "worker-thor-a", "display_name": "Thor A", "available": True, "enabled": True, "active_jobs": 1, "message": "Running implementation", "machine": "thor128", "model": "qwen4-35b-a3b", "execution_host": "thor128", "inference_host": "thor128-2", "current_job_id": "job-1042", "status": "running", "last_observed": _dt(), "tokens": {"input": 18420, "output": 9420, "cached": 2100}},
            {"worker_id": "worker-thor-b", "display_name": "Thor B", "available": True, "enabled": True, "active_jobs": 0, "message": "Idle", "machine": "thor128-2", "model": "qwen4-35b-a3b", "execution_host": "thor128-2", "inference_host": "thor128-2", "current_job_id": None, "status": "idle", "last_observed": _dt(1), "tokens": {"input": 41200, "output": 18500, "cached": 3900}},
            {"worker_id": "worker-orin", "display_name": "Orin lab", "available": False, "enabled": False, "active_jobs": 0, "message": "Disabled by operator", "machine": "orin-01", "model": None, "execution_host": "orin-01", "inference_host": "orin-01", "current_job_id": None, "status": "disabled", "last_observed": _dt(98), "tokens": {"input": None, "output": None, "cached": None}},
        ],
        "projects": [
            {"project_id": "proj-forgecad", "name": "ForgeCAD", "repo_path": "/srv/forgecad", "metadata": {"orchestration_mode": "hierarchical", "verification_command": "cargo test", "autonomous_integration": False}, "status": "active", "milestone": "Sketch solver foundations", "objective": "Reliable constraint solving for parametric sketches", "acceptance": ["Solver handles coincident constraints", "Regression suite passes"], "progress": {"implementation": 62, "verification": 38, "integration": 25, "acceptance": 0}},
            {"project_id": "proj-runtime", "name": "Bridge Runtime", "repo_path": "/srv/DistributedAgentBridge", "metadata": {"orchestration_mode": "direct", "verification_command": "pytest", "autonomous_integration": False}, "status": "active", "milestone": "Operator visibility", "objective": "Expose safe, deterministic runtime telemetry", "acceptance": ["Read-only protocol remains compatible"], "progress": {"implementation": 84, "verification": 76, "integration": 64, "acceptance": 50}},
        ],
        "tasks": [
            {"task_id": "task-sketch", "project_id": "proj-forgecad", "title": "Implement constraint propagation", "spec": "Add exact propagation for coincident and horizontal constraints.", "state": "RUNNING", "attempts_used": 1, "max_attempts": 3, "acceptance_criteria": ["No panic on malformed constraint graph", "Solver regression tests pass"], "worker_id": "worker-thor-a", "dependencies": []},
            {"task_id": "task-fixtures", "project_id": "proj-forgecad", "title": "Add solver regression fixtures", "spec": "Cover under-constrained and conflicting sketches.", "state": "AWAITING_REVIEW", "attempts_used": 1, "max_attempts": 3, "acceptance_criteria": ["Fixtures are deterministic"], "worker_id": "worker-thor-b", "dependencies": ["task-sketch"]},
            {"task_id": "task-dashboard", "project_id": "proj-runtime", "title": "Publish operator telemetry", "spec": "Expose bounded visibility without mutation.", "state": "COMPLETED", "attempts_used": 1, "max_attempts": 2, "acceptance_criteria": ["RPC allowlist is enforced"], "worker_id": "worker-thor-b", "dependencies": []},
            {"task_id": "task-blocked", "project_id": "proj-runtime", "title": "Enable remote Orin collector", "spec": "Requires operator-approved collector deployment.", "state": "BLOCKED", "attempts_used": 0, "max_attempts": 1, "acceptance_criteria": ["Collector deployment reviewed"], "worker_id": None, "dependencies": []},
        ],
        "jobs": [
            {"job_id": "job-1042", "project": "ForgeCAD", "project_id": "proj-forgecad", "task": "Implement constraint propagation", "task_id": "task-sketch", "worker": "worker-thor-a", "model": "qwen4-35b-a3b", "state": "RUNNING", "created_at": _dt(18), "started_at": _dt(17), "completed_at": None, "duration_seconds": 1020, "summary": "Implementing solver propagation", "worktree": "/var/worktrees/job-1042", "branch": "agent-bridge/job-1042"},
            {"job_id": "job-1041", "project": "ForgeCAD", "project_id": "proj-forgecad", "task": "Add solver regression fixtures", "task_id": "task-fixtures", "worker": "worker-thor-b", "model": "qwen4-35b-a3b", "state": "COMPLETED", "created_at": _dt(52), "started_at": _dt(51), "completed_at": _dt(24), "duration_seconds": 1620, "summary": "Added 8 deterministic fixtures", "worktree": "/var/worktrees/job-1041", "branch": "agent-bridge/job-1041", "tokens": 51200},
            {"job_id": "job-1039", "project": "Bridge Runtime", "project_id": "proj-runtime", "task": "Publish operator telemetry", "task_id": "task-dashboard", "worker": "worker-thor-b", "model": "qwen4-35b-a3b", "state": "FAILED", "created_at": _dt(180), "started_at": _dt(179), "completed_at": _dt(150), "duration_seconds": 1740, "summary": "Verification command failed", "error": "pytest: 2 failures", "error_class": "worker", "tokens": 28400},
        ],
        "nodes": [
            {"hostname": "thor128", "node_type": "Jetson Thor", "status": "online", "last_update": _dt(), "cpu": 47, "memory": 61, "available_memory_gb": 49.8, "temperature": 54, "gpu": 68, "disk": 42, "endpoints": [{"name": "worker-a inference", "status": "healthy", "model": "qwen4-35b-a3b", "slots": 2, "active": 1}], "history": [42, 48, 44, 53, 47, 47]},
            {"hostname": "thor128-2", "node_type": "Jetson Thor", "status": "online", "last_update": _dt(1), "cpu": 31, "memory": 48, "available_memory_gb": 66.5, "temperature": 49, "gpu": 39, "disk": 28, "endpoints": [{"name": "worker-b inference", "status": "healthy", "model": "qwen4-35b-a3b", "slots": 2, "active": 0}], "history": [35, 29, 31, 34, 27, 31]},
            {"hostname": "orin-01", "node_type": "Jetson AGX Orin", "status": "offline", "last_update": _dt(42), "cpu": None, "memory": None, "available_memory_gb": None, "temperature": None, "gpu": None, "disk": None, "endpoints": [], "history": []},
        ],
        "approvals": [{"id": "pkt-204", "kind": "milestone_acceptance", "project": "ForgeCAD", "project_id": "proj-forgecad", "title": "Accept solver foundations milestone", "requested": "Review verification evidence and accept or request changes.", "created_at": _dt(35), "status": "rendered", "evidence": "8 regression fixtures completed; integration pending."}],
        "escalations": [{"escalation_id": "esc-17", "project_id": "proj-runtime", "severity": "high", "status": "open", "title": "Verification failures need review", "detail": "Two tests failed after telemetry changes.", "created_at": _dt(28), "occurrences": 2}],
        "events": [{"id": 1042, "ts": _dt(2), "kind": "job.started", "severity": "info", "entity_id": "job-1042", "project_id": "proj-forgecad", "description": "Worker Thor A started Implement constraint propagation"}, {"id": 1041, "ts": _dt(24), "kind": "job.completed", "severity": "success", "entity_id": "job-1041", "project_id": "proj-forgecad", "description": "Worker Thor B completed Add solver regression fixtures"}, {"id": 1040, "ts": _dt(28), "kind": "escalation.created", "severity": "warning", "entity_id": "esc-17", "project_id": "proj-runtime", "description": "Escalation raised: Verification failures need review"}, {"id": 1039, "ts": _dt(50), "kind": "integration.requested", "severity": "info", "entity_id": "int-88", "project_id": "proj-forgecad", "description": "Integration request recorded for solver fixtures"}],
        "metrics": {"jobs_completed": 18, "jobs_failed": 3, "tokens_input": 142800, "tokens_output": 68400, "tokens_cached": 9200, "integrations_landed": 7, "verification_passed": 15, "verification_failed": 3, "manager_invocations": 12, "tasks_accepted": 7},
        "cost": {"policy": {"profile": "local_only", "external_inference_enabled": False, "automatic_external_inference": False, "budget": {"estimated_cost_per_period": 0}}, "usage": {"external_spend": None, "local_tokens": 211200, "measured": True}, "honesty_note": "Local inference is not equivalent to zero hardware cost; external spend is unmeasured."},
        "integrations": [{"integration_id": "int-88", "task_id": "task-fixtures", "status": "open", "decided_by": "manager", "created_at": _dt(50), "worker_commit": "a1b2c3d", "verification": {"status": "passed"}}],
        "telemetry": {
            "schema_version": 1,
            "collected_at": _dt(),
            "retention": {"events": 100, "seconds": 3600},
            "workers": [
                {
                    "worker_id": "worker-thor-a", "phase": "implementation", "activity": "Modified solver propagation source", "activity_source": "tool_execution",
                    "inference": {"state": "generating", "input_tokens": 18420, "output_tokens": 9420, "cached_tokens": 2100, "tokens_per_minute": 552, "last_token_at": _dt(), "attribution": "worker_job"},
                    "tools": {"current": None, "last": "apply_patch", "last_success": _dt(1), "last_failure": None, "successful": 12, "failed": 0, "consecutive_failures": 0, "repeated_identical": 1},
                    "progress": {"last_source_modified": _dt(2), "last_test": _dt(8), "last_activity": _dt(), "changed_files": 3, "added_lines": 84, "deleted_lines": 12, "branch": "agent-bridge/job-1042", "head": "8af31c2", "commits": 0, "worktree_label": "job-1042"},
                    "timeline": [
                        {"ts": _dt(12), "category": "source_read", "status": "success", "tool": "read", "duration_ms": 94, "description": "Read solver constraint module"},
                        {"ts": _dt(8), "category": "test_started", "status": "started", "tool": "cargo test", "duration_ms": None, "description": "Started targeted solver tests"},
                        {"ts": _dt(7), "category": "test_completed", "status": "success", "tool": "cargo test", "duration_ms": 61300, "description": "Targeted solver tests passed"},
                        {"ts": _dt(2), "category": "source_modified", "status": "success", "tool": "apply_patch", "duration_ms": 182, "description": "Modified src/solver/propagation.rs"},
                    ],
                    "warnings": [], "intervention": None,
                },
                {
                    "worker_id": "worker-thor-b", "phase": "testing", "activity": "Running long compilation", "activity_source": "tool_execution",
                    "inference": {"state": "waiting", "input_tokens": None, "output_tokens": None, "cached_tokens": None, "tokens_per_minute": None, "last_token_at": _dt(19), "attribution": "unavailable"},
                    "tools": {"current": "cargo build --release", "current_started": _dt(14), "last": "cargo build --release", "last_success": _dt(32), "last_failure": None, "successful": 7, "failed": 0, "consecutive_failures": 0, "repeated_identical": 1},
                    "progress": {"last_source_modified": _dt(40), "last_test": _dt(32), "last_activity": _dt(1), "changed_files": 8, "added_lines": 231, "deleted_lines": 4, "branch": "agent-bridge/job-1041", "head": "a1b2c3d", "commits": 1, "worktree_label": "job-1041"},
                    "timeline": [{"ts": _dt(14), "category": "build_started", "status": "started", "tool": "cargo build --release", "duration_ms": None, "description": "Started release compilation"}],
                    "warnings": [], "intervention": None,
                },
                {
                    "worker_id": "worker-orin", "phase": "unresponsive", "activity": "No observable activity", "activity_source": "runtime_event",
                    "inference": {"state": "unknown", "input_tokens": None, "output_tokens": None, "cached_tokens": None, "tokens_per_minute": None, "last_token_at": _dt(28), "attribution": "unavailable"},
                    "tools": {"current": None, "last": "read", "last_success": _dt(31), "last_failure": _dt(30), "successful": 1, "failed": 3, "consecutive_failures": 3, "repeated_identical": 3},
                    "progress": {"last_source_modified": _dt(34), "last_test": None, "last_activity": _dt(31), "changed_files": 0, "added_lines": 0, "deleted_lines": 0, "branch": "agent-bridge/job-1039", "head": None, "commits": 0, "worktree_label": "job-1039"},
                    "timeline": [{"ts": _dt(30), "category": "tool_failed", "status": "failure", "tool": "read", "duration_ms": 4100, "description": "Tool failed: worktree unavailable"}],
                    "warnings": [{"severity": "warning", "kind": "potential_stall", "since": _dt(31), "evidence": "No observable activity for 31 minutes; three identical tool failures", "certainty": "suspected"}],
                    "intervention": {"category": "worker_potentially_stalled", "severity": "warning", "reason": "Human review may be required; dashboard will not cancel or restart this worker."},
                },
            ],
        },
        "capability_matrix": [
            {"metric": "Tool execution events", "source": "runtime event log", "availability": "mock fixture only", "method": "bounded cursor snapshot", "cost": "low", "frequency": "5s", "limitation": "live runtime does not expose tool records", "future": "versioned telemetry_snapshot"},
            {"metric": "Source modifications", "source": "registered worker worktree", "availability": "unavailable live", "method": "bounded git inspection", "cost": "medium", "frequency": "30s", "limitation": "dashboard cannot inspect remote worktrees", "future": "worker-published worktree summary"},
            {"metric": "Inference tokens", "source": "job result/cost counters", "availability": "aggregate live", "method": "read-only runtime metrics", "cost": "low", "frequency": "30s", "limitation": "not attributable per worker", "future": "session/request correlation"},
            {"metric": "Host resources", "source": "host collector", "availability": "mock fixture only", "method": "none in current deployment", "cost": "unknown", "frequency": "5s", "limitation": "no collector operation", "future": "authenticated host telemetry"},
        ],
        "warnings": [{"id": "op-17", "kind": "worker_potentially_stalled", "severity": "warning", "worker_id": "worker-orin", "first_observed": _dt(31), "last_observed": _dt(), "evidence": "No observable activity for 31 minutes; three identical tool failures", "certainty": "suspected", "formal_escalation": False}],
        "notifications": [{"id": "notification-op-17", "kind": "potential_worker_stall", "severity": "warning", "ts": _dt(), "worker_id": "worker-orin", "title": "Potential worker stall", "detail": "No observable activity and repeated tool failures; human review only."}],
    }


class DashboardState:
    def __init__(self, mode: str, runtime: RuntimeClient | None, deployment: dict[str, Any] | None = None, session_config: dict[str, Any] | None = None) -> None:
        self.mode = mode
        self.runtime = runtime
        self.deployment = deployment or {}
        self.session_config = session_config or {}
        owner_token = self.session_config.get("_v2_owner_token")
        self.v2_owner = RuntimeClient(runtime.url, owner_token) if isinstance(runtime, RuntimeClient) and owner_token else None
        chief_token = self.session_config.get("_v2_chief_token")
        self.v2_chief = RuntimeClient(runtime.url, chief_token) if isinstance(runtime, RuntimeClient) and chief_token else None
        self.v2_projects = set(self.session_config.get("_v2_projects", []))
        self.bound_sessions_only = self.session_config.get("_bound_sessions_only", False)
        self.authorized_worktree_roots = self.session_config.get("_authorized_worktree_roots", [])
        self.session_clients = {role: OpenCodeSessionClient(item["url"], item["credentials_file"], pinned_model=item.get("model") if item.get("pin_model") else None)
                                for role, item in self.session_config.items()
                                if not role.startswith("_") and item.get("url") and item.get("credentials_file")}
        self.session_cache: dict[tuple[str, str], dict[str, Any]] = {}
        self.fixture = mock_data()
        self.lock = threading.Lock()
        self.mutation_lock = threading.Lock()
        self.started_at = now()
        self.last_success: str | None = None
        self.last_error: str | None = None
        self.event_cursor = 0
        self.events: list[dict[str, Any]] = []
        self.registration_roots = _registration_roots(self.session_config.get("_registration_roots", ()))
        self.operator_store = OperatorSessionStore(self.session_config.get("_operator_db", ":memory:"))
        self.operator_csrf = secrets.token_urlsafe(24)

    def mutation_token(self) -> str:
        return self.operator_csrf

    def organization_projection(self, project_id: str, section: str, milestone_id: str, after: str) -> dict:
        if self.v2_owner is None or project_id not in self.v2_projects:
            raise RuntimeRejection(404, "V2 organization is not configured for this project")
        params = {"project_id": project_id, "section": section, "limit": 20}
        if milestone_id:
            params["milestone_id"] = milestone_id
        if after:
            params["after"] = after
        return self.v2_owner.rpc("v2_project_projection", params)["result"]

    def organization_action(self, action: str, body: dict, request_id: str) -> dict:
        project_id = body.get("project_id")
        if self.v2_owner is None or not isinstance(project_id, str) or project_id not in self.v2_projects:
            raise RuntimeRejection(404, "V2 organization is not configured for this project")
        operation, required = V2_ACTIONS[action]
        if set(body) != required | {"project_id"}:
            raise ValueError("Invalid fields for engineering action")
        payload = {**body, "request_id": request_id}
        if action in {"accept", "correct"}:
            payload["verdict"] = action
        return self.v2_owner.mutate(operation, payload)["result"]

    def v2_start_chief_turn(self, project_id: str, instruction: str, request_id: str, now_value: str) -> dict[str, Any]:
        """Start the runtime-owned Chief turn; never create a dashboard session."""
        if self.v2_chief is None or project_id not in self.v2_projects:
            raise RuntimeRejection(404, "V2 Chief execution is not configured for this project")
        body = {"project_id": project_id, "instruction": instruction}
        previous = self.operator_store.request(request_id, "v2_start_chief_turn", body, now_value)
        if previous is not None:
            if previous.get("delivery") == "unknown":
                for activation in self.v2_activation_list(project_id):
                    if activation.get("origin_id") == request_id:
                        reconciled = {**previous, "accepted": True, "delivery": "accepted", "activation": activation}
                        self.operator_store.complete_prompt(request_id, reconciled)
                        return reconciled
            return previous
        # In scoped mode the runtime authorizes the project; its repository is private.
        if not self.session_config.get("_v2_scoped"):
            self._authorized_project(project_id)
        self._assert_execution_allowed(project_id)
        if not isinstance(instruction, str) or not instruction.strip() or len(instruction) > 12000:
            raise ValueError("instruction must contain 1 to 12,000 characters")
        unknown = {"accepted": False, "delivery": "unknown", "project_id": project_id, "request_id": request_id}
        try:
            payload = self.v2_chief.mutate("v2_start_chief_turn", {
                "project_id": project_id, "request_id": request_id, "instruction": instruction,
            })
            activation = payload.get("result", payload).get("activation", {})
            response = {"accepted": True, "delivery": "accepted", "project_id": project_id,
                        "request_id": request_id, "activation": activation}
            session_id = activation.get("session_id") if isinstance(activation, dict) else None
            self.operator_store.save_request(request_id, "v2_start_chief_turn", body, response, now_value)
            self.operator_store.audit("v2_start_chief_turn", project_id, session_id, request_id, "activation accepted", now_value)
            return response
        except RuntimeRejection:
            raise
        except RuntimeErrorState:
            # A timeout may occur after the runtime has durably claimed the request.
            self.operator_store.save_request(request_id, "v2_start_chief_turn", body, unknown, now_value)
            return unknown

    def v2_activation_list(self, project_id: str) -> list[dict[str, Any]]:
        if self.v2_owner is None or project_id not in self.v2_projects:
            raise RuntimeRejection(404, "V2 activation records are not configured for this project")
        result = self.v2_owner.rpc("v2_activation_list", {"project_id": project_id, "limit": 100}).get("result", {})
        records = result.get("activations") if isinstance(result, dict) else None
        if not isinstance(records, list):
            raise RuntimeErrorState("runtime returned an invalid activation list")
        return [record for record in records if isinstance(record, dict) and record.get("project_id") == project_id]

    def v2_activation_stop(self, project_id: str, activation_id: str, request_id: str, now_value: str) -> dict[str, Any]:
        if self.v2_owner is None or project_id not in self.v2_projects:
            raise RuntimeRejection(404, "V2 activation records are not configured for this project")
        body = {"project_id": project_id, "activation_id": activation_id}
        previous = self.operator_store.request(request_id, "v2_stop_activation", body, now_value)
        if previous is not None:
            return previous
        activations = self.v2_activation_list(project_id)
        if not any(item.get("activation_id") == activation_id for item in activations):
            raise RuntimeRejection(404, "activation is not authorized for this project")
        result = self.v2_owner.mutate("v2_stop_activation", {"activation_id": activation_id})
        response = {"accepted": True, "activation": result.get("result", result).get("activation", {})}
        self.operator_store.save_request(request_id, "v2_stop_activation", body, response, now_value)
        return response

    def v2_activation_retry(self, project_id: str, activation_id: str, request_id: str, now_value: str) -> dict[str, Any]:
        body = {"project_id": project_id, "activation_id": activation_id}
        previous = self.operator_store.request(request_id, "v2_activation_retry", body, now_value)
        if previous is not None:
            return previous
        result = self.organization_action("retry", {**body, "operator_note": "", "recover_checkpoint": False}, request_id)
        response = {"accepted": True, "activation": result["activation"]}
        self.operator_store.save_request(request_id, "v2_activation_retry", body, response, now_value)
        return response

    def v2_set_activation_enabled(self, project_id: str, enabled: bool, request_id: str, now_value: str) -> dict[str, Any]:
        if self.v2_owner is None or project_id not in self.v2_projects:
            raise RuntimeRejection(404, "V2 activation controls are not configured for this project")
        body = {"project_id": project_id, "enabled": bool(enabled)}
        previous = self.operator_store.request(request_id, "v2_set_activation_enabled", body, now_value)
        if previous is not None:
            return previous
        result = self.v2_owner.mutate("v2_set_activation_enabled", body).get("result", {})
        response = {"accepted": True, "project": result}
        self.operator_store.save_request(request_id, "v2_set_activation_enabled", body, response, now_value)
        return response

    def document(self, project_id: str, path: str, role: str, session_id: str) -> dict:
        project = self._authorized_project(project_id)
        directory = Path(project.get("directory") or project["repo_path"]).resolve()
        if role or session_id:
            _, session = self._authorized_session(role, project_id, session_id)
            worktree = Path(session.get("directory") or "/").resolve()
            if worktree != directory:
                if not any(worktree.is_relative_to(Path(root).resolve()) for root in self.authorized_worktree_roots):
                    raise RuntimeRejection(403, "Worktree is outside authorized roots")
                if git_common_dir(worktree) != git_common_dir(directory):
                    raise RuntimeRejection(403, "Worktree does not belong to the selected repository")
            directory = worktree
        return {**read_document(directory, path), "project_id": project_id, "session_id": session_id or None}

    def _assert_execution_allowed(self, project_id: str) -> None:
        if project_id in self.v2_projects:
            project = self.organization_projection(project_id, "roadmap", "", "")["project"]
            if project.get("metadata", {}).get("execution_suspended"):
                raise RuntimeRejection(409, "Project execution is suspended")

    def authorized_projects(self) -> list[dict[str, Any]]:
        scoped = self.session_config.get('_v2_scoped')
        configured = [] if scoped else [item for item in self.session_config.get("_chief_projects", []) if isinstance(item, dict) and item.get("project_id")]
        if configured and scoped and self.v2_owner is None:
            return configured
        if self.runtime is None:
            return configured
        try:
            payload = self.v2_owner.rpc('v2_visible_projects') if scoped else self.runtime.rpc('project_list')
            result = payload.get("result", payload) if isinstance(payload, dict) else {}
            projects = result.get("projects", []) if isinstance(result, dict) else []
        except RuntimeErrorState:
            return configured
        discovered = [
            {"project_id": item.get("project_id"), "name": item.get("name") or item.get("project_id"),
             "directory": item.get("repo_path"), "repo_path": item.get("repo_path"),
             "metadata": item.get("metadata", {})}
            for item in projects if isinstance(item, dict) and item.get("project_id") and item.get("repo_path")
        ]
        visible = {item.get("project_id"): item for item in configured}
        for item in discovered:
            try:
                directory = Path(str(item["repo_path"])).resolve()
                if any(directory == root or directory.is_relative_to(root) for root in self.registration_roots):
                    visible.setdefault(item["project_id"], item)
            except (OSError, RuntimeError):
                continue
        result = [item for item in visible.values() if not (item.get("metadata") or {}).get("unregistered")]
        if scoped:
            self.v2_projects.update(item["project_id"] for item in result if item.get("project_id"))
        return result

    def _authorized_project(self, project_id: str) -> dict[str, Any]:
        project = next((item for item in self.authorized_projects() if item.get("project_id") == project_id), None)
        if project is None:
            raise RuntimeErrorState("project_not_registered: select a registered project")
        directory = str(project.get("directory") or project.get("repo_path") or "")
        if not directory:
            raise RuntimeErrorState("project_directory_unavailable: the registered project has no authorized directory")
        if not Path(directory).is_dir():
            raise RuntimeErrorState("project_directory_unavailable: the registered project directory is unavailable")
        return project

    def register_project(
        self, name: str, repo_path: str, mode: str, request_id: str, now_value: str,
        registration_mode: str = "existing", parent_path: str = ""
    ) -> dict[str, Any]:
        with self.mutation_lock:
            body = {"name": name.strip(), "repo_path": repo_path.strip(), "mode": mode,
                    "registration_mode": registration_mode, "parent_path": parent_path.strip()}
            previous = self.operator_store.request(request_id, "register_project", body, now_value)
            if previous is not None:
                return previous
            if registration_mode not in {"new", "existing"}:
                raise RuntimeRejection(400, "Registration mode must be new or existing")
            if not self.registration_roots:
                raise RuntimeRejection(503, "No operator-approved registration directory is configured")
            if registration_mode == "new":
                parent = _safe_registration_path(body["parent_path"], self.registration_roots)
                if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", body["name"]):
                    raise RuntimeRejection(400, "Project name must be a safe directory name")
                directory = (parent / body["name"]).resolve(strict=False)
                if not (directory == parent or directory.is_relative_to(parent)):
                    raise RuntimeRejection(403, "New project path escapes the selected directory")
                if directory.exists():
                    raise RuntimeRejection(409, "The project directory already exists")
                try:
                    directory.mkdir()
                    directory.chmod(0o775)
                    subprocess.run(["git", "init", "--initial-branch=main"], cwd=directory, check=True,
                                   capture_output=True, text=True, timeout=8)
                    _make_managed_repository_runtime_removable(directory)
                except (OSError, subprocess.SubprocessError) as exc:
                    raise RuntimeErrorState("Could not create and initialize the project repository") from exc
            else:
                directory = _safe_registration_path(body["repo_path"], self.registration_roots)
                info = inspect_repository(directory)
                if not info.get("is_repository") or not info.get("accessible"):
                    raise RuntimeRejection(400, str(info.get("error") or "Select an existing Git repository"))
                if not info.get("revision") or info.get("branch") == "(detached HEAD)":
                    raise RuntimeRejection(400, "Existing repository must have a committed, named branch")
                body["repo_path"] = str(directory)
            info = inspect_repository(directory)
            body["repo_path"] = str(directory)
            if not body["name"] or not body["repo_path"]:
                raise RuntimeErrorState("invalid_request: name and repo_path are required")
            if mode not in PROJECT_MODES:
                raise ValueError("Unsupported orchestration mode")
            if self.runtime is None:
                raise RuntimeErrorState("runtime_unavailable: project registration requires the runtime")
            existing_projects = self.authorized_projects()
            if any(item.get("name") == body["name"] for item in existing_projects):
                raise RuntimeRejection(409, "A project with this name is already registered")
            if any(str(item.get("repo_path")) == body["repo_path"] for item in existing_projects):
                raise RuntimeRejection(409, "This repository is already registered")
            registration_client = self.v2_owner or self.runtime
            registration = registration_client.mutate(
                "project_register", {
                    "name": body["name"], "repo_path": body["repo_path"], "mode": mode,
                    "delivery_branch": f"refs/heads/{info.get('branch') or 'main'}",
                    "verification_command": "",
                    "registration_mode": registration_mode,
                    "managed_repository": registration_mode == "new",
                    "managed_repository_root": body["parent_path"] if registration_mode == "new" else "",
                }
            )
            project = registration.get("result", registration)
            project_id = project.get("project_id") if isinstance(project, dict) else None
            if not project_id:
                raise RuntimeErrorState("runtime returned an invalid project")
            metadata = {"registration_mode": registration_mode,
                        "repository_branch": info.get("branch") or "main",
                        "repository_revision": info.get("revision") or "",
                        "repository_dirty": bool(info.get("dirty")),
                        "integration_target_branch": f"refs/heads/{info.get('branch') or 'main'}",
                        "autonomous_integration": False, "verification_command": ""}
            # The owner-bound operation performs creation, mode selection, and
            # role provisioning without introducing a legacy bearer token.
            response = {"accepted": True, "project": project, "repository": info,
                        "mode_confirmed": True, "team": project.get("metadata", {}).get("engineering_bindings", {}),
                        "readiness": "registered and provisioned; no engineering work was started"}
            self.operator_store.save_request(request_id, "register_project", body, response, now_value)
            self.operator_store.audit("register_project", project_id, None, request_id, "project registered", now_value)
            return response

    def configure_project_mode(self, body: dict, request_id: str, now_value: str) -> dict:
        project_id, mode = body.get("project_id"), body.get("mode")
        if set(body) != {"project_id", "mode"} or not isinstance(project_id, str) or not isinstance(mode, str) or mode not in PROJECT_MODES:
            raise ValueError("A project ID and supported orchestration mode are required")
        with self.mutation_lock:
            previous = self.operator_store.request(request_id, "configure_project_mode", body, now_value)
            if previous is not None:
                return previous
            if self.runtime is None:
                raise RuntimeRejection(503, "Project configuration requires the runtime")
            if not any(project.get("project_id") == project_id for project in self.authorized_projects()):
                raise RuntimeRejection(404, "Project is not authorized or could not be observed")
            updated = self.runtime.mutate("project_set_mode", body)
            response = {"accepted": True, "project": updated.get("result", updated)}
            self.operator_store.save_request(request_id, "configure_project_mode", body, response, now_value)
            self.operator_store.audit("configure_project_mode", project_id, None, request_id, "orchestration mode configured", now_value)
            return response

    def browse_registration(self, raw_path: str = "") -> dict[str, Any]:
        if not self.registration_roots:
            raise RuntimeRejection(503, "No operator-approved registration directory is configured")
        path = _safe_registration_path(raw_path or str(self.registration_roots[0]), self.registration_roots)
        entries = []
        for item in sorted(path.iterdir(), key=lambda value: (not value.is_dir(), value.name.lower())):
            try:
                resolved = item.resolve(strict=False)
                if not (resolved == path or resolved.is_relative_to(path)):
                    continue
                if any(part in _PRIVATE_DIRECTORY_NAMES for part in resolved.parts):
                    continue
                if not item.is_dir():
                    continue
                info = inspect_repository(resolved)
                entries.append({"name": item.name, "path": str(resolved), "repository": bool(info.get("is_repository")),
                                "dirty": info.get("dirty"), "branch": info.get("branch")})
            except OSError:
                continue
        parent = path.parent if any(path != root and path.is_relative_to(root) for root in self.registration_roots) else None
        return {"path": str(path), "name": path.name or str(path), "roots": [str(root) for root in self.registration_roots],
                "parent": str(parent) if parent else None, "entries": entries, "repository": inspect_repository(path)}

    def create_registration_folder(self, raw_parent: str, name: str) -> dict[str, Any]:
        parent = _safe_registration_path(raw_parent, self.registration_roots)
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", name or ""):
            raise RuntimeRejection(400, "Folder name must be a safe directory name")
        target = (parent / name).resolve(strict=False)
        if not target.is_relative_to(parent) or target.exists():
            raise RuntimeRejection(409, "Folder already exists or is outside the selected directory")
        target.mkdir()
        target.chmod(0o775)
        return self.browse_registration(str(parent))

    def unregister_project(self, project_id: str) -> dict[str, Any]:
        client = self.v2_owner or self.runtime
        if client is None:
            raise RuntimeErrorState("runtime owner authorization is required")
        return client.mutate("project_unregister", {"project_id": project_id})

    def delete_project(self, project_id: str, options: dict[str, Any]) -> dict[str, Any]:
        client = self.v2_owner or self.runtime
        if client is None:
            raise RuntimeErrorState("runtime owner authorization is required")
        return client.mutate("project_purge", {"project_id": project_id, **options})

    def _authorized_model(self, client: OpenCodeSessionClient, model: str) -> None:
        if not model or "/" not in model:
            raise RuntimeErrorState("invalid_request: model must use provider/model format")
        try:
            models = client.available_models()
        except RuntimeErrorState as exc:
            raise RuntimeErrorState("provider_unavailable: authenticated model inventory is unavailable") from exc
        available = {item["id"] for item in models}
        if model not in available:
            raise RuntimeErrorState("model_not_authorized: select an available authorized model")

    def chief_preflight(self, project_id: str, model: str) -> dict[str, Any]:
        self._require_legacy_session(project_id)
        project = self._authorized_project(project_id)
        client = self.session_clients.get("chief_engineer")
        if client is None:
            raise RuntimeErrorState("provider_unavailable: Chief Engineer is not configured")
        self._assert_execution_allowed(project_id)
        self._authorized_model(client, model)
        return {"authorized": True, "project_id": project_id, "project_name": project.get("name", project_id), "directory": str(project.get("directory") or project.get("repo_path")), "model": model}

    def create_chief_session(self, project_id: str, model: str, request_id: str, now_value: str, title: str | None = None) -> dict[str, Any]:
        with self.mutation_lock:
            return self._create_chief_session(project_id, model, request_id, now_value, title)

    def _create_chief_session(self, project_id: str, model: str, request_id: str, now_value: str, title: str | None = None) -> dict[str, Any]:
        self._require_legacy_session(project_id)
        body = {"project_id": project_id, "model": model, "title": (title or "").strip()[:200]}
        previous = self.operator_store.request(request_id, "create_chief_session", body, now_value)
        if previous is not None:
            return previous
        project = self._authorized_project(project_id)
        client = self.session_clients.get("chief_engineer")
        if client is None:
            raise RuntimeErrorState("chief engineer is not configured")
        self._assert_execution_allowed(project_id)
        self._authorized_model(client, model)
        session = client.create_session(str(project["directory"]), body["title"] or f"Chief Engineer · {project.get('name', project_id)}", model)
        response = {"session": session, "project_id": project_id, "model": model, "accepted": True}
        self.operator_store.save_session("chief_engineer", project_id, str(project["directory"]), model, session["id"], now_value)
        self.operator_store.save_request(request_id, "create_chief_session", body, response, now_value)
        self.operator_store.audit("create_chief_session", project_id, session["id"], request_id, "session created", now_value)
        return response

    def prompt_chief_session(self, session_id: str, project_id: str, model: str, text: str, request_id: str, now_value: str) -> dict[str, Any]:
        with self.mutation_lock:
            return self._prompt_chief_session(session_id, project_id, model, text, request_id, now_value)

    def _prompt_chief_session(self, session_id: str, project_id: str, model: str, text: str, request_id: str, now_value: str) -> dict[str, Any]:
        self._require_legacy_session(project_id, session_id)
        body = {"session_id": session_id, "project_id": project_id, "model": model, "text": text}
        previous = self.operator_store.request(request_id, "prompt_chief_session", body, now_value)
        if previous is not None:
            return previous
        self._authorized_project(project_id)
        if not (1 <= len(text) <= 20_000):
            raise RuntimeErrorState("invalid_request: prompt must contain 1 to 20,000 characters")
        self._assert_execution_allowed(project_id)
        client, _ = self._authorized_session("chief_engineer", project_id, session_id)
        self._authorized_model(client, model)
        unknown = {"accepted": False, "delivery": "unknown", "session_id": session_id, "project_id": project_id, "model": model, "request_id": request_id}
        if not self.operator_store.claim_prompt(request_id, body, unknown, now_value):
            return self.operator_store.request(request_id, "prompt_chief_session", body, now_value)
        try:
            client.prompt(session_id, text, model)
            response = {"accepted": True, "delivery": "accepted", "session_id": session_id, "project_id": project_id, "model": model, "request_id": request_id}
            self.operator_store.complete_prompt(request_id, response)
        except Exception:
            LOG.exception("Prompt delivery outcome unknown for request %s", request_id)
            return unknown
        self.operator_store.audit("prompt_chief_session", project_id, session_id, request_id, "prompt accepted", now_value)
        return response

    def _require_legacy_session(self, project_id: str | None, session_id: str = "") -> None:
        if project_id in self.v2_projects or (session_id and self.operator_store.project_for_session(session_id) in self.v2_projects):
            raise RuntimeRejection(403, "Confined projects use runtime activation records, not shared OpenCode sessions")

    def _authorized_session(self, role: str, project_id: str, session_id: str) -> tuple[OpenCodeSessionClient, dict[str, Any]]:
        self._require_legacy_session(project_id, session_id)
        self._authorized_project(project_id)
        client = self.session_clients.get(role)
        if client is None:
            raise RuntimeErrorState("agent role is not configured")
        bound = self.operator_store.sessions_for_project(project_id, role)
        if self.bound_sessions_only:
            if session_id not in bound:
                raise RuntimeRejection(403, "Session is not bound to this project and role")
            return client, client.session(session_id)
        session = next((item for item in client.list_sessions() if item["id"] == session_id), None)
        if session is None:
            raise RuntimeErrorState("session is not authorized for this role")
        if session_id not in bound and session.get("project_id") != project_id:
            raise RuntimeErrorState("session_project_mismatch: session is not associated with the selected project")
        return client, session

    def stop_agent(self, role: str, project_id: str, session_id: str, request_id: str, now_value: str) -> dict[str, Any]:
        self._require_legacy_session(project_id, session_id)
        with self.mutation_lock:
            body = {"role": role, "project_id": project_id, "session_id": session_id}
            previous = self.operator_store.request(request_id, "stop_agent", body, now_value)
            if previous is not None:
                return previous
            client, _ = self._authorized_session(role, project_id, session_id)
            if not client.abort(session_id):
                raise RuntimeErrorState("stop_unconfirmed: OpenCode did not acknowledge cancellation")
            confirmed = False
            for _ in range(6):
                time.sleep(0.25)
                if client.stopped(session_id):
                    confirmed = True
                    break
            outcome = "stopped" if confirmed else "stop_unconfirmed"
            response = {"accepted": True, "outcome": outcome, **body}
            self.operator_store.save_request(request_id, "stop_agent", body, response, now_value)
            self.operator_store.audit("stop_agent", project_id, session_id, request_id, outcome, now_value)
            return response

    def stop_project(self, project_id: str, request_id: str, now_value: str) -> dict[str, Any]:
        with self.mutation_lock:
            body = {"project_id": project_id}
            previous = self.operator_store.request(request_id, "stop_project", body, now_value)
            if previous is not None:
                return previous
            self._authorized_project(project_id)
            if self.runtime is None:
                raise RuntimeErrorState("runtime_unavailable: project suspension requires the runtime")
            v2 = project_id in self.v2_projects
            if v2:
                self._set_v2_suspension(project_id, True, "operator stop all agents", request_id)
            else:
                self.runtime.mutate("project_set_execution", {"project_id": project_id, "suspended": True, "reason": "operator stop all agents"})
            stopped = []
            errors = []
            partial = False
            for role, client in (() if v2 else self.session_clients.items()):
                bound_sessions = self.operator_store.sessions_for_project(project_id, role)
                try:
                    sessions = client.list_sessions()
                except Exception as exc:
                    errors.append({"operation": "list_sessions", "role": role, "error": str(exc)[:300]})
                    partial = True
                    continue
                for session in sessions:
                    if session.get("project_id") in self.v2_projects or self.operator_store.project_for_session(session["id"]) in self.v2_projects:
                        continue
                    if session.get("project_id") != project_id and session["id"] not in bound_sessions:
                        continue
                    item = {"role": role, "session_id": session["id"]}
                    try:
                        acknowledged = client.abort(session["id"])
                        item["outcome"] = "stop_requested" if acknowledged else "stop_unconfirmed"
                        if not acknowledged:
                            partial = True
                    except Exception as exc:
                        item.update(outcome="stop_failed", error=str(exc)[:300])
                        partial = True
                    stopped.append(item)
            cancelled = []
            task_results = []
            try:
                task_payload = {} if v2 else self.runtime.rpc("task_list", {"project_id": project_id, "limit": 200})
                tasks = (task_payload.get("result", task_payload) or {}).get("tasks", [])
                if len(tasks) >= 200:
                    errors.append({"operation": "task_list", "error": "task list may be truncated at 200 entries"})
                    partial = True
            except Exception as exc:
                errors.append({"operation": "task_list", "error": str(exc)[:300]})
                partial = True
                tasks = []
            for task in tasks:
                if task.get("state") in {"QUEUED", "RUNNING", "CANCEL_REQUESTED"}:
                    item = {"task_id": task["task_id"]}
                    try:
                        result = self.runtime.mutate("task_cancel", {"task_id": task["task_id"], "reason": "operator stopped project"})
                        state = (result.get("result", result) or {}).get("state")
                        if state == "CANCELLED":
                            item["outcome"] = "cancelled"
                            cancelled.append(task["task_id"])
                        elif state == "CANCEL_REQUESTED":
                            item["outcome"] = "cancel_requested"
                        else:
                            item["outcome"] = "cancel_unconfirmed"
                            partial = True
                    except Exception as exc:
                        item.update(outcome="cancel_failed", error=str(exc)[:300])
                        partial = True
                    task_results.append(item)
            outcome = "partial_failure" if partial else "stop_requested"
            response = {"accepted": True, "outcome": outcome, **body, "sessions": stopped, "tasks_cancelled": cancelled, "tasks": task_results, "errors": errors}
            self.operator_store.save_request(request_id, "stop_project", body, response, now_value)
            self.operator_store.audit("stop_project", project_id, None, request_id, outcome, now_value)
            return response

    def resume_project(self, project_id: str, request_id: str, now_value: str) -> dict[str, Any]:
        with self.mutation_lock:
            body = {"project_id": project_id}
            previous = self.operator_store.request(request_id, "resume_project", body, now_value)
            if previous is not None:
                return previous
            self._authorized_project(project_id)
            if self.runtime is None:
                raise RuntimeErrorState("runtime_unavailable: project resume requires the runtime")
            if project_id in self.v2_projects:
                self._set_v2_suspension(project_id, False, "operator resumed project", request_id)
            else:
                self.runtime.mutate("project_set_execution", {"project_id": project_id, "suspended": False, "reason": "operator resumed project"})
            response = {"accepted": True, "outcome": "resumed", **body}
            self.operator_store.save_request(request_id, "resume_project", body, response, now_value)
            self.operator_store.audit("resume_project", project_id, None, request_id, "resumed; stopped and historical tasks were not retried", now_value)
            return response

    def _set_v2_suspension(self, project_id: str, suspended: bool, reason: str, request_id: str) -> None:
        metadata = self.organization_projection(project_id, "roadmap", "", "")["project"]["metadata"]
        if bool(metadata.get("execution_suspended")) != suspended:
            self.organization_action("suspension", {"project_id": project_id, "suspended": suspended,
                                     "reason": reason, "expected_revision": metadata.get("execution_revision", 0)}, request_id)

    def snapshot(self) -> dict[str, Any]:
        if self.mode == "mock":
            data = self.fixture
        else:
            data = self._live_snapshot()
        data = dict(data)
        data["mode"] = self.mode
        data["read_only"] = True
        data["refreshed_at"] = now()
        data["startup_at"] = self.started_at
        data["deployment"] = self._deployment_snapshot(data.get("health", {}))
        data["last_successful_update"] = self.last_success
        data["runtime_error"] = self.last_error
        data["v2_projects"] = sorted(self.v2_projects)
        return data

    def _v2_session_overview(self, project_id: str) -> dict[str, Any]:
        roles: list[dict[str, Any]] = []
        roles_unavailable = False
        try:
            if self.v2_owner is None:
                raise RuntimeErrorState("V2 execution roles are not configured")
            result = self.v2_owner.rpc("v2_execution_roles", {"project_id": project_id}).get("result")
            if not isinstance(result, dict) or not isinstance(result.get("roles"), list):
                raise RuntimeErrorState("runtime returned invalid execution roles")
            roles = [item for item in result["roles"] if isinstance(item, dict) and item.get("principal_id")]
        except RuntimeErrorState:
            roles_unavailable = True

        activations_unavailable = False
        try:
            activations = self.v2_activation_list(project_id)
        except RuntimeErrorState:
            activations = []
            activations_unavailable = True
        activations.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)

        def dashboard_role(item: dict[str, Any]) -> str:
            role, slot = item.get("role"), item.get("worker_slot")
            return f"worker_{slot}" if slot in ("a", "b") else str(role or "")

        agents: dict[str, dict[str, Any]] = {}
        by_principal = {item["principal_id"]: dashboard_role(item) for item in roles}
        for item in roles:
            role = dashboard_role(item)
            if not role:
                continue
            agents[role] = {"role": role, "principal_id": item["principal_id"], "worker_slot": item.get("worker_slot"),
                            "configured_model": item.get("model"), "endpoint_key": item.get("endpoint_key"),
                            "inference_host": item.get("inference_host"), "sessions": [], "activations": []}
        for activation in activations:
            role = by_principal.get(activation.get("principal_id")) or dashboard_role(activation)
            if role:
                agents.setdefault(role, {"role": role, "sessions": [], "activations": []})["activations"].append(activation)
        for agent in agents.values():
            latest = next(iter(agent["activations"]), {})
            agent["status"] = "unknown" if activations_unavailable else latest.get("status") or "not observed"
        return {"agents": list(agents.values()), "activations": activations, "v2": True, "isolated": True,
                "activations_unavailable": activations_unavailable, "execution_roles_unavailable": roles_unavailable,
                "chief_turn_configured": self.v2_chief is not None, "observed_at": now(), "source": "runtime V2 activation records"}

    def session_overview(self, project_id: str | None = None) -> dict[str, Any]:
        if project_id is not None and project_id in self.v2_projects:
            return self._v2_session_overview(project_id)
        agents: list[dict[str, Any]] = []
        configured_roles = {role for role in self.session_config if not role.startswith("_")}
        confined_sessions = {sid for sid, pid in self.operator_store.project_for_sessions().items() if pid in self.v2_projects}
        for role in sorted(configured_roles):
            config = self.session_config.get(role, {})
            item = {"role": role, "display_name": config.get("display_name", role),
                    "configured_model": config.get("model"), "endpoint": config.get("url"),
                    "status": "not connected", "sessions": [], "current_session_id": config.get("session_id")}
            client = self.session_clients.get(role)
            if client is None:
                agents.append(item)
                continue
            try:
                sessions = [session for session in client.list_sessions()
                            if session["id"] not in confined_sessions and session.get("project_id") not in self.v2_projects]
                if self.bound_sessions_only and not project_id:
                    sessions = []
                elif project_id:
                    bound = self.operator_store.sessions_for_project(project_id, role)
                    if self.bound_sessions_only:
                        sessions = [session for session in sessions if session["id"] in bound]
                        missing = bound - confined_sessions - {session["id"] for session in sessions}
                        for session_id in sorted(missing)[-5:]:
                            try:
                                sessions.append(client.session(session_id))
                            except RuntimeErrorState:
                                continue
                        sessions.sort(key=lambda item: item.get("updated_at") or "", reverse=True)
                    else:
                        sessions = [session for session in sessions if session["id"] in bound or session.get("project_id") == project_id]
                item["sessions"] = sessions
                item["endpoint_reachable"] = True
                item["status"] = "available"
                if item["current_session_id"] and not any(s["id"] == item["current_session_id"] for s in item["sessions"]):
                    item["current_session_id"] = None
            except RuntimeErrorState as exc:
                item["status"] = "disconnected"
                item["endpoint_reachable"] = False
                item["error"] = str(exc)
            if role == "chief_engineer" and item.get("endpoint_reachable"):
                try:
                    item["models"] = client.available_models()
                    item["default_model"] = "openai/gpt-5.6-luna" if any(model["id"] == "openai/gpt-5.6-luna" for model in item["models"]) else (item["models"][0]["id"] if item["models"] else None)
                except RuntimeErrorState as exc:
                    item["model_inventory_error"] = str(exc)
            agents.append(item)
        return {"agents": agents, "activations": [], "v2": False, "chief_turn_configured": False,
                "projects": self.authorized_projects(), "observed_at": now(), "source": "authorized OpenCode session APIs"}

    def jobs_events(self, project_id: str | None = None) -> dict[str, Any]:
        """Read the operational history without waiting for unrelated sources."""
        if self.runtime is None:
            raise RuntimeErrorState("live runtime is not configured")
        jobs: list[dict[str, Any]] = []
        events: list[dict[str, Any]] = []
        failures: list[str] = []
        try:
            payload = self.runtime.rpc("job_list", {"limit": 100})
            value = payload.get("result", payload) if isinstance(payload, dict) else {}
            jobs = value.get("jobs", []) if isinstance(value, dict) else []
        except RuntimeErrorState as exc:
            failures.append(f"jobs: {exc}")
        try:
            payload = self.runtime.rpc("worker_events", {"since_cursor": 0, "limit": 100})
            value = payload.get("result", payload) if isinstance(payload, dict) else {}
            events = value.get("events", []) if isinstance(value, dict) else []
        except RuntimeErrorState as exc:
            failures.append(f"events: {exc}")
        if project_id:
            jobs = [item for item in jobs if item.get("project_id") == project_id]
            events = [item for item in events if item.get("project_id") == project_id]
        return {
            "jobs": jobs,
            "events": events,
            "project_id": project_id,
            "observed_at": now(),
            "source_status": {
                "jobs": "ok" if not any(item.startswith("jobs:") for item in failures) else "unavailable",
                "events": "ok" if not any(item.startswith("events:") for item in failures) else "unavailable",
            },
            "unavailable": [name for name in ("jobs", "events") if any(item.startswith(name + ":") for item in failures)],
            "error": "; ".join(failures)[:500] if failures else None,
        }

    def usage(self) -> dict[str, Any]:
        """Persist provider-reported session totals without reading transcripts."""
        project_by_session = self.operator_store.project_for_sessions()
        samples: list[dict[str, Any]] = []
        failures: list[str] = []
        for role, client in self.session_clients.items():
            try:
                for session in client.list_sessions():
                    if (project_by_session.get(session.get("id")) in self.v2_projects
                            or session.get("project_id") in self.v2_projects):
                        continue
                    if self.bound_sessions_only and session.get("id") not in project_by_session:
                        continue
                    tokens = session.get("tokens") if isinstance(session.get("tokens"), dict) else {}
                    model = str(session.get("model") or "")
                    sample_key = ":".join((role, str(session.get("id") or ""), str(session.get("updated_at") or "")))
                    samples.append({
                        "sample_key": sample_key, "role": role,
                        "project_id": project_by_session.get(str(session.get("id"))) or session.get("project_id"),
                        "session_id": session.get("id"), "provider": session.get("provider"),
                        "model": model or None, "observed_at": now(),
                        "session_updated_at": session.get("updated_at"),
                        "input_tokens": tokens.get("input"), "output_tokens": tokens.get("output"),
                        "reasoning_tokens": tokens.get("reasoning"), "cached_tokens": tokens.get("cached"),
                        "source": "authenticated OpenCode session metadata",
                    })
            except RuntimeErrorState as exc:
                failures.append(f"{role}: {exc}")
        if samples:
            self.operator_store.save_usage_samples(samples)
        stored = self.operator_store.usage_samples()
        # OpenCode reports cumulative session totals. Historical snapshots are
        # retained for audit, but totals must use only the newest observation
        # for each session or every refresh double-counts prior work.
        latest: dict[str, dict[str, Any]] = {}
        for sample in stored:
            session_id = str(sample.get("session_id") or "")
            current = latest.get(session_id)
            sample_order = str(sample.get("session_updated_at") or sample.get("observed_at") or "")
            current_order = str((current or {}).get("session_updated_at") or (current or {}).get("observed_at") or "")
            if current is None or sample_order >= current_order:
                latest[session_id] = sample
        def total(key: str) -> int | None:
            values = [item[key] for item in latest.values() if isinstance(item.get(key), int)]
            return sum(values) if values else None
        return {"samples": stored, "totals": {"input_tokens": total("input_tokens"), "output_tokens": total("output_tokens"), "reasoning_tokens": total("reasoning_tokens"), "cached_tokens": total("cached_tokens")}, "collected_at": now(), "source": "authenticated OpenCode session metadata", "unavailable": failures, "allowance": {"available": False, "reason": "OpenCode provider does not expose authoritative account-wide subscription allowance"}}

    def session_monitor(self, role: str, session_id: str, before: int = 0, known: bool = False, project_id: str | None = None) -> dict[str, Any]:
        self._require_legacy_session(project_id, session_id)
        config = self.session_config.get(role)
        client = self.session_clients.get(role)
        if not config or not client or not session_id:
            raise RuntimeErrorState("session role is not configured")
        if self.bound_sessions_only:
            if not project_id:
                raise RuntimeRejection(403, "Select the project for this session")
            _, session = self._authorized_session(role, project_id, session_id)
        else:
            sessions = client.list_sessions()
            session = next((item for item in sessions if item["id"] == session_id), None)
            if session is None:
                raise RuntimeErrorState("session is not authorized for this role")
            if project_id and session_id not in self.operator_store.sessions_for_project(project_id, role) and session.get("project_id") != project_id:
                raise RuntimeErrorState("session_project_mismatch: session is not associated with the selected project")
        self._require_legacy_session(session.get("project_id"))
        key = (role, session_id)
        cached = self.session_cache.get(key)
        unchanged = known and cached is not None and cached.get("updated_at") == session.get("updated_at") and before == 0
        if cached is None or cached.get("updated_at") != session.get("updated_at"):
            messages: list[dict[str, Any]] = []
            for raw in client.messages(session_id, limit=15):
                try:
                    messages.append(raw)
                except (TypeError, ValueError):
                    continue
            cached = {"updated_at": session.get("updated_at"), "messages": messages, "complete": False, "fetched_at": now()}
            self.session_cache[key] = cached
            if len(self.session_cache) > 24:
                self.session_cache.pop(next(iter(self.session_cache)))
        if before > 0 and not cached.get("complete"):
            cached["messages"] = client.messages(session_id)
            cached["complete"] = True
        all_messages = cached["messages"]
        initial_limit = 15
        before = max(0, min(int(before), len(all_messages)))
        end = len(all_messages) - before
        start = max(0, end - initial_limit)
        return {"role": role, "display_name": config.get("display_name", role),
                "configured_model": config.get("model"), "session": session,
                "unchanged": unchanged, "messages": [] if unchanged else all_messages[start:end], "history": {"has_older": (not cached.get("complete") and len(all_messages) >= initial_limit) or start > 0,
                "before": before + (end - start), "loaded": end - start, "total": len(all_messages) if cached.get("complete") else None},
                "git": _collect_authorized_git(session.get("directory", ""), self.authorized_worktree_roots),
                "observed_at": now(), "source": "authorized OpenCode message API"}

    def _deployment_snapshot(self, health: Any) -> dict[str, Any]:
        deployment = {key: dict(value) for key, value in self.deployment.items()}
        runtime = deployment.setdefault("runtime", {})
        if isinstance(health, dict):
            runtime["service_version"] = health.get("version", runtime.get("service_version", "unknown"))
            runtime["commit"] = health.get("deployment_commit", runtime.get("commit", "unknown"))
            runtime["startup_timestamp"] = health.get("started_at", "unknown")
        return deployment

    def _live_snapshot(self) -> dict[str, Any]:
        if self.runtime is None:
            raise RuntimeErrorState("live runtime is not configured")
        result: dict[str, Any] = {
            "health": {}, "workers": [], "projects": [], "tasks": [],
            "events": [], "metrics": {}, "cost": {}, "approvals": [],
            "escalations": [], "integrations": [], "nodes": [], "jobs": [],
            "telemetry": {"schema_version": None, "collected_at": now(),
                          "workers": [], "retention": {"events": 0, "seconds": 0}},
            "warnings": [], "notifications": [],
            "capabilities": {"job_history": False, "hardware_telemetry": False,
                             "execution_telemetry": False, "worktree_inspection": False,
                             "inference_attribution": False},
            "capability_matrix": [
                {"metric": "Tool execution events", "availability": "unavailable live",
                 "limitation": "runtime protocol has no telemetry_snapshot operation"},
                {"metric": "Job history", "availability": "unavailable live",
                 "limitation": "runtime protocol has no bounded job_list operation"},
                {"metric": "Host resources", "availability": "unavailable live",
                 "limitation": "runtime protocol has no host collector operation"},
                {"metric": "Inference attribution", "availability": "aggregate only",
                 "limitation": "metrics are not correlated to worker sessions"},
            ],
             "source_status": {}, "unavailable": [], "stale": False,
         }
        calls = [
            ("health", self.runtime.get_health, lambda value: value),
            ("workers", lambda: self.runtime.rpc("worker_list"), self._workers_value),
            ("projects", lambda: self.runtime.rpc("project_list"), lambda value: value.get("projects", [])),
            ("tasks", lambda: self.runtime.rpc("task_list", {"limit": 200}), lambda value: value.get("tasks", [])),
            ("events", lambda: self.runtime.rpc("worker_events", {"since_cursor": self.event_cursor, "limit": 100}), self._events_value),
            ("jobs", lambda: self.runtime.rpc("job_list", {"limit": 100}), lambda value: value.get("jobs", [])),
            ("telemetry", lambda: self.runtime.rpc("telemetry_snapshot", {"since_cursor": self.event_cursor, "limit": 100}), lambda value: value),
            ("metrics", lambda: self.runtime.rpc("bridge_metrics"), lambda value: value.get("counters", {})),
            ("cost", lambda: self.runtime.rpc("cost_status"), lambda value: value.get("status", {})),
            ("approvals", lambda: self.runtime.rpc("principal_pending"), lambda value: value.get("packets", [])),
            ("escalations", lambda: self.runtime.rpc("escalation_list"), lambda value: value.get("escalations", [])),
            ("integrations", lambda: self.runtime.rpc("integration_list", {"limit": 100}), lambda value: value.get("integrations", [])),
        ]
        if self.session_config.get('_v2_scoped'):
            calls = [('health', self.v2_owner.get_health, lambda value: value),
                     ('projects', lambda: self.v2_owner.rpc('v2_visible_projects'),
                      lambda value: value.get('projects', []))]
        failures: list[str] = []
        for name, call, extract in calls:
            try:
                payload = call()
                value = payload.get("result", payload) if isinstance(payload, dict) else payload
                result[name] = extract(value) if isinstance(value, dict) else value
                result["source_status"][name] = {"status": "ok", "observed_at": now()}
                if name == "projects" and self.session_config.get("_v2_scoped"):
                    # Reinitialize from the runtime's owner-scoped portfolio on a cold start.
                    self.v2_projects = {item["project_id"] for item in result[name]
                                        if isinstance(item, dict) and item.get("project_id")}
                if name == "jobs":
                    result["capabilities"]["job_history"] = True
                elif name == "telemetry":
                    result["capabilities"]["execution_telemetry"] = True
                    result["nodes"] = result[name].get("nodes", [])
                    result["inference"] = result[name].get("inference", [])
                    result["warnings"] = result[name].get("warnings", [])
                    result["synchronization"] = result[name].get("synchronization", [])
                    result["project_progress"] = result[name].get("project_progress", [])
                    result["capabilities"]["hardware_telemetry"] = bool(result["nodes"])
                    progress_by_project = {item.get("project_id"): item for item in result["project_progress"]}
                    for project in result.get("projects", []):
                        item = progress_by_project.get(project.get("project_id"))
                        if item and item.get("total"):
                            total = item["total"]
                            project["progress"] = {
                                "implementation": round(item["completed"] * 100 / total),
                                "verification": round(item["verified"] * 100 / total),
                                "integration": round(item["integrated"] * 100 / total),
                                "calculation": item.get("calculation"),
                            }
            except RuntimeErrorState as exc:
                failures.append(f"{name}: {exc}")
                result["source_status"][name] = {"status": "unavailable", "error": str(exc), "observed_at": now()}
                result["unavailable"].append(name)
                if name == "health":
                    raise
        result["stale"] = bool(failures)
        self.last_success = now()
        self.last_error = "; ".join(failures)[:1000] if failures else None
        return result

    def _events_value(self, value: dict[str, Any]) -> list[dict[str, Any]]:
        events = value.get("events", [])
        cursor = value.get("cursor")
        if isinstance(cursor, int) and cursor >= self.event_cursor:
            self.event_cursor = cursor
        if isinstance(events, list):
            self.events.extend(item for item in events if isinstance(item, dict))
            self.events = self.events[-100:]
        return list(self.events)

    @staticmethod
    def _workers_value(value: dict[str, Any]) -> list[dict[str, Any]]:
        workers = value.get("workers", [])
        if not isinstance(workers, list):
            return []
        normalized = []
        for worker in workers:
            if not isinstance(worker, dict):
                continue
            item = dict(worker)
            active_jobs = item.get("active_jobs")
            item.setdefault("display_name", item.get("worker_id", "Worker"))
            if item.get("available") is False:
                item.setdefault("status", "unavailable")
            elif isinstance(active_jobs, int) and active_jobs > 0:
                item.setdefault("status", "running")
            else:
                item.setdefault("status", "idle")
            normalized.append(item)
        return normalized


def _secret_cookie(value: str, secret: str) -> str:
    sig = hmac.new(secret.encode(), value.encode(), hashlib.sha256).hexdigest()
    return value + "." + sig


def _valid_cookie(value: str, secret: str) -> bool:
    try:
        raw, sig = value.rsplit(".", 1)
    except ValueError:
        return False
    expected = hmac.new(secret.encode(), raw.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected) and raw


class Handler(BaseHTTPRequestHandler):
    server_version = "EngineeringControlCenter/0.1"

    def _app(self) -> "DashboardServer":
        return self.server  # type: ignore[return-value]

    def _auth(self) -> bool:
        if self._app().config["mode"] == "mock" and self._app().config["auth_disabled"]:
            return True
        header = self.headers.get("Authorization", "")
        if header.startswith("Bearer ") and hmac.compare_digest(header[7:], self._app().config["token"]):
            return True
        cookie = self.headers.get("Cookie", "")
        for part in cookie.split(";"):
            if part.strip().startswith("dab_session=") and _valid_cookie(part.strip().split("=", 1)[1], self._app().config["secret"]):
                return True
        return False

    def _send(self, status: int, payload: Any, content_type: str = "application/json", extra: dict[str, str] | None = None) -> None:
        body = payload if isinstance(payload, bytes) else (json_bytes(payload) if content_type == "application/json" else str(payload).encode())
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if not self._network_allowed():
            self._send(403, safe_error("source network is not permitted"))
            return
        path = self.path.split("?", 1)[0]
        if path.startswith("/static/"):
            file = STATIC / path.removeprefix("/static/")
            if file.is_file() and file.resolve().is_relative_to(STATIC.resolve()):
                content_type = "text/css" if file.suffix == ".css" else "application/javascript" if file.suffix == ".js" else "image/svg+xml" if file.suffix == ".svg" else "text/plain"
                self._send(200, file.read_bytes(), content_type)
                return
        if path in ("/", "/index.html"):
            self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
            return
        if path == "/sw.js":
            self._send(200, (STATIC / "sw.js").read_bytes(), "application/javascript")
            return
        if path == "/manifest.webmanifest":
            self._send(200, (STATIC / "manifest.webmanifest").read_bytes(), "application/manifest+json")
            return
        if path == "/api/health":
            self._send(200, {"status": "ok", "mode": self._app().config["mode"], "read_only": True, "deployment": self._app().state.deployment, "startup_at": self._app().state.started_at})
            return
        if path in {"/api/organization", "/api/document"}:
            if not self._auth():
                self._send(401, safe_error("authentication required"))
                return
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            def param(key: str, default: str = "") -> str:
                return query.get(key, [default])[0]
            try:
                if path == "/api/document":
                    result = self._app().state.document(param("project_id"), param("path"), param("role"), param("session_id"))
                else:
                    result = self._app().state.organization_projection(param("project_id"), param("section", "roadmap"),
                                                                       param("milestone_id"), param("after"))
                self._send(200, result)
            except RuntimeRejection as exc:
                self._send(exc.status, safe_error(str(exc)))
            except ValueError as exc:
                self._send(400, safe_error(str(exc)))
            except RuntimeErrorState as exc:
                self._send(503, safe_error(str(exc)))
            return
        if path in {"/api/session-overview", "/api/session-monitor", "/api/chief-engineer/preflight"}:
            if not self._auth():
                self._send(401, safe_error("authentication required"))
                return
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            try:
                if path == "/api/session-overview":
                    project_id = query.get("project_id", [""])[0][:200] or None
                    self._send(200, self._app().state.session_overview(project_id=project_id))
                elif path == "/api/chief-engineer/preflight":
                    project_id = query.get("project_id", [""])[0][:200]
                    model = query.get("model", [""])[0][:200]
                    self._send(200, self._app().state.chief_preflight(project_id, model))
                else:
                    role = query.get("role", [""])[0][:100]
                    session_id = query.get("session_id", [""])[0][:200]
                    before = int(query.get("before", ["0"])[0] or 0)
                    known = query.get("known", ["0"])[0] == "1"
                    project_id = query.get("project_id", [""])[0][:200] or None
                    self._send(200, self._app().state.session_monitor(role, session_id, before=before, known=known, project_id=project_id))
            except RuntimeRejection as exc:
                self._send(exc.status, {"error": safe_error(str(exc))})
            except RuntimeErrorState as exc:
                self._send(503, {"error": safe_error(str(exc)), "stale": True})
            return
        if path == "/api/jobs-events":
            if not self._auth():
                self._send(401, safe_error("authentication required"))
                return
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            try:
                project_id = query.get("project_id", [""])[0][:200] or None
                self._send(200, self._app().state.jobs_events(project_id=project_id))
            except RuntimeErrorState as exc:
                self._send(503, {"error": safe_error(str(exc)), "stale": True})
            return
        if path == "/api/usage":
            if not self._auth():
                self._send(401, safe_error("authentication required"))
                return
            try:
                self._send(200, self._app().state.usage())
            except RuntimeErrorState as exc:
                self._send(503, {"error": safe_error(str(exc)), "stale": True})
            return
        if path == "/api/session-mutation-token":
            if not self._auth():
                self._send(401, safe_error("authentication required"))
            else:
                self._send(200, {"csrf_token": self._app().state.mutation_token()})
            return
        if path == "/api/registration/browse":
            if not self._auth():
                self._send(401, safe_error("authentication required"))
                return
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            try:
                self._send(200, self._app().state.browse_registration(query.get("path", [""])[0]))
            except RuntimeRejection as exc:
                self._send(exc.status, {"error": safe_error(str(exc))})
            except RuntimeErrorState as exc:
                self._send(503, {"error": safe_error(str(exc))})
            return
        if path == "/api/snapshot":
            if not self._auth():
                self._send(401, safe_error("authentication required"))
                return
            try:
                self._send(200, self._app().state.snapshot())
            except RuntimeErrorState as exc:
                self._app().state.last_error = str(exc)
                self._send(503, {"error": safe_error(str(exc)), "mode": self._app().config["mode"], "stale": True})
            return
        self._send(404, safe_error("not found"))

    def do_POST(self) -> None:  # noqa: N802
        if not self._network_allowed():
            self._send(403, safe_error("source network is not permitted"))
            return
        path = self.path.split("?", 1)[0]
        if path == "/api/logout":
            self._send(
                200,
                {"authenticated": False},
                extra={"Set-Cookie": "dab_session=; Max-Age=0; HttpOnly; SameSite=Strict; Path=/"},
            )
            return
        org_action = path.removeprefix("/api/organization/")
        if org_action in V2_ACTIONS or path in {"/api/projects/register", "/api/projects/mode", "/api/projects/unregister", "/api/projects/delete", "/api/registration/folder", "/api/chief-engineer/session", "/api/chief-engineer/prompt", "/api/v2/chief-turn", "/api/v2/activation-stop", "/api/v2/activation-retry", "/api/v2/activation-enabled", "/api/agents/stop", "/api/projects/stop", "/api/projects/resume"}:
            if not self._auth():
                self._send(401, safe_error("authentication required"))
                return
            csrf = self.headers.get("X-CSRF-Token", "")
            origin = self.headers.get("Origin")
            if not hmac.compare_digest(csrf, self._app().state.mutation_token()) or (origin and urllib.parse.urlsplit(origin).netloc != self.headers.get("Host")):
                self._send(403, safe_error("CSRF validation failed"))
                return
            try:
                limit = 80_000 if path == "/api/v2/chief-turn" else 25_000
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 <= length <= limit:
                    raise ValueError("Request body exceeds the allowed size")
                body = json.loads(self.rfile.read(length)) if length else {}
                request_id = self.headers.get("Idempotency-Key", "")[:120]
                if not request_id:
                    raise ValueError("Idempotency-Key is required")
                if not isinstance(body, dict):
                    raise ValueError("request body must be an object")
                if org_action in V2_ACTIONS:
                    result = self._app().state.organization_action(org_action, body, request_id)
                elif path == "/api/v2/chief-turn":
                    if set(body) != {"project_id", "instruction"} or not all(isinstance(value, str) for value in body.values()):
                        raise ValueError("A project ID and instruction are required")
                    result = self._app().state.v2_start_chief_turn(body["project_id"], body["instruction"], request_id, now())
                elif path == "/api/v2/activation-stop":
                    result = self._app().state.v2_activation_stop(str(body.get("project_id", "")), str(body.get("activation_id", "")), request_id, now())
                elif path == "/api/v2/activation-retry":
                    result = self._app().state.v2_activation_retry(str(body.get("project_id", "")), str(body.get("activation_id", "")), request_id, now())
                elif path == "/api/v2/activation-enabled":
                    if set(body) != {"project_id", "enabled"} or not isinstance(body["project_id"], str) or not isinstance(body["enabled"], bool):
                        raise ValueError("A project ID and boolean activation policy are required")
                    result = self._app().state.v2_set_activation_enabled(body["project_id"], body["enabled"], request_id, now())
                elif path == "/api/projects/register":
                    result = self._app().state.register_project(str(body.get("name", "")), str(body.get("repo_path", "")), str(body.get("mode", "direct")), request_id, now(), str(body.get("registration_mode", "existing")), str(body.get("parent_path", "")))
                elif path == "/api/projects/mode":
                    result = self._app().state.configure_project_mode(body, request_id, now())
                elif path == "/api/registration/folder":
                    result = self._app().state.create_registration_folder(str(body.get("parent_path", "")), str(body.get("name", "")))
                elif path == "/api/projects/unregister":
                    result = self._app().state.unregister_project(str(body.get("project_id", "")))
                elif path == "/api/projects/delete":
                    result = self._app().state.delete_project(str(body.get("project_id", "")), {
                        "remove_history": bool(body.get("remove_history", False)),
                        "remove_artifacts": bool(body.get("remove_artifacts", False)),
                        "remove_repository": bool(body.get("remove_repository", False)),
                    })
                elif path == "/api/agents/stop":
                    result = self._app().state.stop_agent(str(body.get("role", "")), str(body.get("project_id", "")), str(body.get("session_id", "")), request_id, now())
                elif path == "/api/projects/stop":
                    result = self._app().state.stop_project(str(body.get("project_id", "")), request_id, now())
                elif path == "/api/projects/resume":
                    result = self._app().state.resume_project(str(body.get("project_id", "")), request_id, now())
                elif path.endswith("/session"):
                    result = self._app().state.create_chief_session(str(body.get("project_id", "")), str(body.get("model", "")), request_id, now(), str(body.get("title", "")))
                else:
                    result = self._app().state.prompt_chief_session(str(body.get("session_id", "")), str(body.get("project_id", "")), str(body.get("model", "")), str(body.get("text", "")), request_id, now())
                self._send(200, result)
            except RuntimeRejection as exc:
                self._send(exc.status, {"error": safe_error(str(exc))})
            except (ValueError, json.JSONDecodeError) as exc:
                self._send(400, safe_error(str(exc)))
            except RuntimeErrorState as exc:
                self._send(409, {"error": safe_error(str(exc))})
            return
        if path != "/api/login":
            self._send(404, safe_error("not found"))
            return
        try:
            length = min(int(self.headers.get("Content-Length", "0")), 4096)
            body = json.loads(self.rfile.read(length)) if length else {}
        except (ValueError, json.JSONDecodeError):
            self._send(400, safe_error("invalid request"))
            return
        config = self._app().config
        username = str(body.get("username", ""))
        password = str(body.get("password", ""))
        if hmac.compare_digest(username, config["username"]) and hmac.compare_digest(password, config["password"]):
            token = _secret_cookie(secrets.token_urlsafe(18), config["secret"])
            self._send(200, {"authenticated": True, "mode": config["mode"]}, extra={"Set-Cookie": f"dab_session={token}; HttpOnly; SameSite=Strict; Path=/"})
            return
        self._send(401, safe_error("invalid credentials"))

    def log_message(self, fmt: str, *args: Any) -> None:
        LOG.info("%s - %s", self.address_string(), fmt % args)

    def _network_allowed(self) -> bool:
        address = self.client_address[0]
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return False
        networks = self._app().config.get("allowed_networks")
        if networks is None:
            networks = (ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("::1/128"))
        return any(ip in network for network in networks)


class DashboardServer(ThreadingHTTPServer):
    def __init__(self, address: tuple[str, int], state: DashboardState, config: dict[str, Any]) -> None:
        super().__init__(address, Handler)
        self.state, self.config = state, config
        self.daemon_threads = True


def _v2_token(variable: str) -> str:
    value = os.getenv(variable, "")
    path = os.getenv(f"{variable}_FILE")
    if not path:
        return value
    if value:
        raise ValueError(f"set only one of {variable} and {variable}_FILE")
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise ValueError(f"{variable}_FILE must be an owner-only regular file")
            raw = stream.read(4097)
    except OSError:
        raise ValueError(f"cannot read {variable}_FILE") from None
    token = raw.rstrip(b"\n")
    if len(raw) > 4096 or not token or any(not 33 <= char <= 126 for char in token):
        raise ValueError(f"invalid credential in {variable}_FILE")
    return token.decode("ascii")


def make_config() -> dict[str, Any]:
    mode = os.getenv("DASHBOARD_MODE", "mock").lower()
    if mode not in {"mock", "live"}:
        raise ValueError("DASHBOARD_MODE must be mock or live")
    if os.getenv("DASHBOARD_PRODUCTION", "0").lower() in {"1", "true", "yes"} and mode != "live":
        raise ValueError("production dashboard must run in live mode")
    password = os.getenv("DASHBOARD_PASSWORD", "")
    token = os.getenv("DASHBOARD_TOKEN", "")
    if mode == "live" and not (password or token):
        raise ValueError("DASHBOARD_PASSWORD or DASHBOARD_TOKEN is required in live mode")
    networks = []
    for value in os.getenv("DASHBOARD_ALLOWED_NETWORKS", "127.0.0.0/8,::1/128").split(","):
        value = value.strip()
        if value:
            networks.append(ipaddress.ip_network(value, strict=False))
    if not networks:
        raise ValueError("DASHBOARD_ALLOWED_NETWORKS must not be empty")
    deployment = {
        "dashboard": {
            "service_version": os.getenv("DASHBOARD_SERVICE_VERSION", "0.1.0"),
            "commit": os.getenv("DASHBOARD_DEPLOYMENT_COMMIT", "unknown"),
            "deployment_timestamp": os.getenv("DASHBOARD_DEPLOYMENT_TIMESTAMP", "unknown"),
            "provenance": os.getenv("DASHBOARD_DEPLOYMENT_PROVENANCE", "unknown"),
        },
        "telemetry_contract": {
            "version": os.getenv("DASHBOARD_TELEMETRY_CONTRACT_VERSION", "unknown"),
            "compatibility": "unknown",
        },
        "runtime": {"commit": "unknown", "service_version": "unknown", "provenance": "runtime health"},
        "local_collector": {"version": "unknown", "compatibility": "reported by runtime"},
        "remote_collector": {"version": "unknown", "compatibility": "reported by runtime"},
    }
    session_config: dict[str, Any] = {}
    for role, label, prefix in (
        ("chief_engineer", "Chief Engineer", "CHIEF_ENGINEER"),
        ("engineering_manager", "Engineering Manager", "ENGINEERING_MANAGER"),
        ("worker_a", "Worker A", "WORKER_A"),
        ("worker_b", "Worker B", "WORKER_B"),
    ):
        url = os.getenv(f"DASHBOARD_{prefix}_URL", "")
        credentials_file = os.getenv(f"DASHBOARD_{prefix}_CREDENTIALS_FILE", "")
        if url or credentials_file or os.getenv(f"DASHBOARD_{prefix}_MODEL"):
            session_config[role] = {"display_name": label, "url": url, "credentials_file": credentials_file,
                                    "model": os.getenv(f"DASHBOARD_{prefix}_MODEL") or None,
                                    "pin_model": os.getenv(f"DASHBOARD_{prefix}_PIN_MODEL") == "1",
                                    "session_id": os.getenv(f"DASHBOARD_{prefix}_SESSION_ID") or None}
    additional = os.getenv("DASHBOARD_ADDITIONAL_SESSIONS", "")
    if additional:
        try:
            values = json.loads(additional)
            if isinstance(values, list):
                for item in values:
                    if isinstance(item, dict) and item.get("role") and item.get("url") and item.get("credentials_file"):
                        session_config[str(item["role"])] = item
        except json.JSONDecodeError as exc:
            raise ValueError("DASHBOARD_ADDITIONAL_SESSIONS must be valid JSON") from exc
    roots = [item.strip() for item in os.getenv("DASHBOARD_AUTHORIZED_WORKTREE_ROOTS", "").split(",") if item.strip()]
    session_config["_authorized_worktree_roots"] = roots
    configured_projects = os.getenv("DASHBOARD_CHIEF_ENGINEER_PROJECTS")
    try:
        projects = json.loads(configured_projects) if configured_projects else []
    except json.JSONDecodeError as exc:
        raise ValueError("chief engineer project configuration must be valid JSON") from exc
    session_config["_chief_projects"] = projects if isinstance(projects, list) else []
    session_config["_operator_db"] = os.getenv("DASHBOARD_OPERATOR_DB", "/home/nmc220/.local/state/agent-bridge-dashboard/operator.sqlite3")
    session_config["_v2_owner_token"] = _v2_token("DASHBOARD_V2_OWNER_TOKEN")
    session_config["_v2_chief_token"] = _v2_token("DASHBOARD_V2_CHIEF_TOKEN")
    session_config["_v2_projects"] = [item.strip() for item in os.getenv("DASHBOARD_V2_PROJECTS", "").split(",") if item.strip()]
    session_config['_v2_scoped'] = os.getenv('DASHBOARD_V2_SCOPED') == '1'
    if session_config['_v2_scoped'] and (mode != 'live' or not session_config['_v2_owner_token']
            or not session_config['_v2_projects'] or os.getenv('AGENT_BRIDGE_RUNTIME_TOKEN')):
        raise ValueError('scoped dashboard requires explicit V2 projects and an owner token, without a legacy bearer')
    if session_config["_v2_chief_token"]:
        if not session_config["_v2_projects"] or not session_config["_v2_owner_token"]:
            raise ValueError("V2 Chief execution requires explicit projects and a separate owner credential")
        if session_config["_v2_chief_token"] in {session_config["_v2_owner_token"], os.getenv("AGENT_BRIDGE_RUNTIME_TOKEN", ""), token, password}:
            raise ValueError("V2 Chief credential must be distinct from other dashboard credentials")
    registration_roots = os.getenv("DASHBOARD_REGISTRATION_ROOTS", "") or os.getenv("DASHBOARD_REGISTRATION_ROOT", "")
    session_config["_registration_roots"] = [item.strip() for item in registration_roots.split(",") if item.strip()]
    session_config["_registration_root"] = registration_roots
    session_config["_bound_sessions_only"] = os.getenv("DASHBOARD_BOUND_SESSIONS_ONLY") == "1"
    return {"mode": mode, "host": os.getenv("DASHBOARD_HOST", "127.0.0.1"), "port": int(os.getenv("DASHBOARD_PORT", "4390")), "username": os.getenv("DASHBOARD_USERNAME", "operator"), "password": password, "token": token, "secret": os.getenv("DASHBOARD_SESSION_SECRET", secrets.token_urlsafe(32)), "auth_disabled": mode == "mock" and os.getenv("DASHBOARD_MOCK_AUTH", "0") == "1", "allowed_networks": tuple(networks), "deployment": deployment, "session_config": session_config}


def main() -> None:
    logging.basicConfig(level=os.getenv("DASHBOARD_LOG_LEVEL", "INFO"))
    config = make_config()
    runtime = None
    if config["mode"] == "live":
        runtime = RuntimeClient(os.getenv("AGENT_BRIDGE_RUNTIME_URL", "http://127.0.0.1:4310"), os.getenv("AGENT_BRIDGE_RUNTIME_TOKEN", ""))
    server = DashboardServer((config["host"], config["port"]), DashboardState(config["mode"], runtime, config["deployment"], config["session_config"]), config)
    LOG.info("dashboard listening on http://%s:%d (%s, read-only)", config["host"], config["port"], config["mode"])
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
