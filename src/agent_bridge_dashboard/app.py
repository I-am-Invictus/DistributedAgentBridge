"""Small authenticated dashboard server.

The dashboard is intentionally a presentation layer. It only calls an explicit
read-only allowlist on the runtime and never forwards arbitrary RPC requests.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
LOG = logging.getLogger("agent_bridge_dashboard")
PROTOCOL_VERSION = 1
READ_ONLY_OPS = frozenset({
    "worker_list", "worker_status", "worker_status_many", "worker_events",
    "job_list", "telemetry_snapshot",
    "project_list", "task_list", "task_get", "bridge_metrics", "cost_status",
    "principal_pending", "principal_status", "escalation_list", "integration_list",
})


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def json_bytes(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":"), default=str).encode("utf-8")


def safe_error(message: str) -> dict[str, str]:
    return {"message": message[:300]}


class RuntimeErrorState(Exception):
    pass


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
        except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise RuntimeErrorState(f"runtime unavailable: {exc}") from exc
        if not isinstance(payload, dict):
            raise RuntimeErrorState("runtime returned malformed JSON")
        if payload.get("ok") is False:
            error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
            raise RuntimeErrorState(str(error.get("message", "runtime rejected request")))
        return payload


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
    def __init__(self, mode: str, runtime: RuntimeClient | None) -> None:
        self.mode = mode
        self.runtime = runtime
        self.fixture = mock_data()
        self.lock = threading.Lock()
        self.last_success: str | None = None
        self.last_error: str | None = None
        self.event_cursor = 0
        self.events: list[dict[str, Any]] = []

    def snapshot(self) -> dict[str, Any]:
        if self.mode == "mock":
            data = self.fixture
        else:
            data = self._live_snapshot()
        data = dict(data)
        data["mode"] = self.mode
        data["read_only"] = True
        data["refreshed_at"] = now()
        data["last_successful_update"] = self.last_success
        data["runtime_error"] = self.last_error
        return data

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
        failures: list[str] = []
        for name, call, extract in calls:
            try:
                payload = call()
                value = payload.get("result", payload) if isinstance(payload, dict) else payload
                result[name] = extract(value) if isinstance(value, dict) else value
                result["source_status"][name] = {"status": "ok", "observed_at": now()}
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
            self._send(200, {"status": "ok", "mode": self._app().config["mode"], "read_only": True})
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


def make_config() -> dict[str, Any]:
    mode = os.getenv("DASHBOARD_MODE", "mock").lower()
    if mode not in {"mock", "live"}:
        raise ValueError("DASHBOARD_MODE must be mock or live")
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
    return {"mode": mode, "host": os.getenv("DASHBOARD_HOST", "127.0.0.1"), "port": int(os.getenv("DASHBOARD_PORT", "4390")), "username": os.getenv("DASHBOARD_USERNAME", "operator"), "password": password, "token": token, "secret": os.getenv("DASHBOARD_SESSION_SECRET", secrets.token_urlsafe(32)), "auth_disabled": mode == "mock" and os.getenv("DASHBOARD_MOCK_AUTH", "0") == "1", "allowed_networks": tuple(networks)}


def main() -> None:
    logging.basicConfig(level=os.getenv("DASHBOARD_LOG_LEVEL", "INFO"))
    config = make_config()
    runtime = None
    if config["mode"] == "live":
        runtime = RuntimeClient(os.getenv("AGENT_BRIDGE_RUNTIME_URL", "http://127.0.0.1:4310"), os.getenv("AGENT_BRIDGE_RUNTIME_TOKEN", ""))
    server = DashboardServer((config["host"], config["port"]), DashboardState(config["mode"], runtime), config)
    LOG.info("dashboard listening on http://%s:%d (%s, read-only)", config["host"], config["port"], config["mode"])
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
