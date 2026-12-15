"""Deterministic, read-only telemetry collectors.

Collectors in this module never invoke a model, execute a worker command, or
return raw tool input/output. They are deliberately usable from fixtures and
from the runtime without making the dashboard a filesystem or shell proxy.
"""

from __future__ import annotations

import os
import json
import re
import shutil
import subprocess
import time
import urllib.request
from urllib.parse import urlsplit, urlunsplit
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_opencode_messages(messages: list[dict[str, Any]], *, session_id: str,
                            job_id: Optional[str], worker_id: Optional[str]) -> dict[str, Any]:
    """Reduce OpenCode messages to safe, bounded execution metadata."""
    tools: list[dict[str, Any]] = []
    last_activity: Optional[str] = None
    last_assistant: Optional[str] = None
    model: Optional[str] = None
    input_tokens = output_tokens = cached_tokens = 0
    token_seen = False
    for message in messages[-200:]:
        info = message.get("info") or {}
        created = (info.get("time") or {}).get("created")
        if created:
            last_activity = _millis_to_iso(created)
        if info.get("role") == "assistant":
            completed = (info.get("time") or {}).get("completed")
            if completed:
                last_assistant = _millis_to_iso(completed)
            provider, model_id = info.get("providerID"), info.get("modelID")
            if provider and model_id:
                model = f"{provider}/{model_id}"
            usage = info.get("tokens") or {}
            for key, target in (("input", "input_tokens"), ("output", "output_tokens"), ("cache", "cached_tokens")):
                if isinstance(usage.get(key), (int, float)):
                    token_seen = True
                    if target == "input_tokens": input_tokens += int(usage[key])
                    elif target == "output_tokens": output_tokens += int(usage[key])
                    else: cached_tokens += int(usage[key])
        for part in message.get("parts") or []:
            if part.get("type") != "tool":
                continue
            state = part.get("state") or {}
            timing = state.get("time") or {}
            started = _millis_to_iso(timing.get("start"))
            ended = _millis_to_iso(timing.get("end"))
            status = str(state.get("status") or "unknown")
            tools.append({"tool": str(part.get("tool") or "unknown")[:100],
                          "call_id": str(part.get("callID") or "")[:100],
                          "status": status, "started_at": started,
                          "completed_at": ended,
                          "duration_ms": _duration_ms(timing),
                          "success": status == "completed"})
    current = next((t for t in reversed(tools) if t["status"] in {"pending", "running"}), None)
    completed = [t for t in tools if t["status"] == "completed"]
    failed = [t for t in tools if t["status"] in {"error", "failed"}]
    last_success = completed[-1] if completed else None
    last_failure = failed[-1] if failed else None
    repeated = 1
    if len(tools) > 1:
        newest = tools[-1]["tool"]
        repeated = 0
        for item in reversed(tools):
            if item["tool"] != newest: break
            repeated += 1
    def category(tool: dict[str, Any]) -> str:
        name = tool["tool"].lower()
        prefix = "test" if any(word in name for word in ("test", "pytest", "cargo_test")) else "build" if any(word in name for word in ("build", "compile", "cargo")) else "tool"
        suffix = "started" if tool["status"] in {"pending", "running"} else "completed" if tool["success"] else "failed"
        return f"{prefix}_{suffix}"
    return {
        "schema_version": 1,
        "worker_id": worker_id, "job_id": job_id, "session_id": session_id,
        "correlation": "verified" if job_id and worker_id else "partial",
        "model": model, "last_activity": last_activity,
        "last_assistant_response": last_assistant,
        "activity": (f"Executing {current['tool']}" if current else
                      (f"Completed {last_success['tool']}" if last_success else "Session activity observed")),
        "tools": {
            "current": current["tool"] if current else None,
            "current_started": current["started_at"] if current else None,
            "last_success": last_success["completed_at"] if last_success else None,
            "last_failure": last_failure["completed_at"] if last_failure else None,
            "successful": len(completed), "failed": len(failed),
            "consecutive_failures": _consecutive_failures(tools),
            "repeated_identical": repeated,
        },
        "inference": {"state": "generating" if tools and current is None and not last_assistant else "waiting",
                       "attribution": "session", "model": model,
                       "input_tokens": input_tokens if token_seen else None,
                       "output_tokens": output_tokens if token_seen else None,
                       "cached_tokens": cached_tokens if token_seen else None},
        "timeline": [{"ts": t["started_at"] or t["completed_at"],
                      "category": category(t),
                      "status": "success" if t["success"] else "failure",
                      "tool": t["tool"], "duration_ms": t["duration_ms"]}
                     for t in tools[-50:]],
    }


def _millis_to_iso(value: Any) -> Optional[str]:
    if not isinstance(value, (int, float)) or value <= 0:
        return None
    return datetime.fromtimestamp(float(value) / 1000, timezone.utc).isoformat()


def _duration_ms(timing: dict[str, Any]) -> Optional[int]:
    start, end = timing.get("start"), timing.get("end")
    if isinstance(start, (int, float)) and isinstance(end, (int, float)):
        return max(0, int(end - start))
    return None


def _consecutive_failures(tools: list[dict[str, Any]]) -> int:
    count = 0
    for tool in reversed(tools):
        if tool["status"] not in {"error", "failed"}: break
        count += 1
    return count


def parse_prometheus(text: str) -> dict[str, float]:
    """Parse scalar Prometheus samples; labels are intentionally ignored."""
    values: dict[str, float] = {}
    for line in text.splitlines()[:2000]:
        if not line or line.startswith("#"): continue
        match = re.match(r"([A-Za-z_:][A-Za-z0-9_:]*)(?:\{[^}]*\})?\s+([-+0-9.eE]+)", line)
        if match:
            try: values[match.group(1)] = float(match.group(2))
            except ValueError: pass
    return values


def collect_inference_endpoint(url: str, *, timeout: float = 1.5) -> dict[str, Any]:
    """Read a Prometheus endpoint and return aggregate, never per-worker data."""
    parsed = urlsplit(url)
    endpoint = urlunsplit((parsed.scheme, parsed.netloc, "/metrics", "", "")) if parsed.netloc else url.rstrip("/") + "/metrics"
    try:
        request = urllib.request.Request(endpoint, headers={"Accept": "text/plain"})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            metrics = parse_prometheus(response.read(256_000).decode("utf-8", "replace"))
        model = None
        try:
            with urllib.request.urlopen(urllib.request.Request(urlunsplit((parsed.scheme, parsed.netloc, "/v1/models", "", ""))), timeout=timeout) as response:
                models = json.loads(response.read(32_000).decode("utf-8", "replace"))
                items = models.get("data", []) if isinstance(models, dict) else []
                if items and isinstance(items[0], dict): model = items[0].get("id")
        except (OSError, ValueError, UnicodeError):
            pass
        active = metrics.get("llamacpp:requests_processing", metrics.get("llamaswap_active_requests", 0))
        queued = metrics.get("llamacpp:requests_deferred", metrics.get("llamaswap_queued_requests", 0))
        return {"status": "online", "observed_at": utc_now(), "attribution": "aggregate",
                "model": model, "active_requests": int(active), "queued_requests": int(queued),
                "input_tokens": _number(metrics, "llamacpp:prompt_tokens_total"),
                "output_tokens": _number(metrics, "llamacpp:tokens_predicted_total"),
                "cached_tokens": _number(metrics, "llamacpp:prompt_tokens_cached_total"),
                "gpu_util_percent": metrics.get("llamaswap_gpu_util_percent"),
                "gpu_memory_used_bytes": metrics.get("llamaswap_gpu_memory_used_bytes"),
                "gpu_power_watts": metrics.get("llamaswap_gpu_power_draw_watts"),
                "prompt_tokens_per_second": metrics.get("llamacpp:prompt_tokens_seconds"),
                "generation_tokens_per_second": metrics.get("llamacpp:predicted_tokens_seconds"),
                "last_activity": utc_now() if active else None}
    except (OSError, ValueError, UnicodeError) as exc:
        return {"status": "unavailable", "observed_at": utc_now(), "error": str(exc)[:200],
                "attribution": "unknown"}


def _number(values: dict[str, float], key: str) -> Optional[int]:
    value = values.get(key)
    return int(value) if value is not None else None


def collect_host(hostname: str, *, root: str = "/") -> dict[str, Any]:
    """Collect local OS/Jetson metrics without elevated privileges."""
    memory = _memory()
    cpu = _cpu_percent()
    disk = shutil.disk_usage(root)
    thermal = _thermal()
    gpu = _tegrastats()
    return {"hostname": hostname, "status": "online", "observed_at": utc_now(),
            "uptime_seconds": _uptime(), "cpu_percent": cpu,
            "memory_percent": memory.get("used_percent"), "memory_available_bytes": memory.get("available_bytes"),
            "swap_percent": _swap_percent(), "disk_percent": round(disk.used * 100 / disk.total, 2),
            "disk_available_bytes": disk.free, "gpu": gpu, "thermal": thermal,
            "source": {"proc": True, "sysfs": bool(thermal), "tegrastats": bool(gpu)}}


def collect_worktree(path: str, *, base: Optional[str] = None) -> dict[str, Any]:
    """Bounded git inspection of a runtime-registered worktree."""
    root = Path(path)
    if not root.is_dir():
        return {"status": "unavailable", "error": "registered worktree is absent"}
    def git(*args: str) -> str:
        result = subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                                text=True, timeout=2.0, check=False)
        return result.stdout[:20_000] if result.returncode == 0 else ""
    status = git("status", "--short", "--untracked-files=normal")
    numstat = git("diff", "--numstat", *( [base] if base else []))
    branch = git("branch", "--show-current").strip() or None
    head = git("rev-parse", "HEAD").strip() or None
    changed = [line for line in status.splitlines() if line.strip()]
    added = deleted = 0
    for line in numstat.splitlines():
        fields = line.split("\t")
        if len(fields) >= 2:
            try: added += int(fields[0]) if fields[0].isdigit() else 0; deleted += int(fields[1]) if fields[1].isdigit() else 0
            except ValueError: pass
    latest = git("log", "-1", "--format=%cI").strip() or None
    return {"status": "ok", "branch": branch, "head": head,
            "changed_files": len(changed), "added_lines": added, "deleted_lines": deleted,
            "uncommitted_changes": bool(changed), "most_recent_commit": latest,
            "observed_at": utc_now()}


def classify_stall(job: dict[str, Any], activity: Optional[dict[str, Any]], *, now: Optional[float] = None) -> Optional[dict[str, Any]]:
    """Classify only multi-signal inactivity; never treats low GPU as failure."""
    if job.get("state") not in {"RUNNING", "CANCEL_REQUESTED"}:
        return None
    current = time.time() if now is None else now
    last = activity.get("last_activity") if activity else job.get("last_activity")
    if not last:
        return {"kind": "insufficient_telemetry", "severity": "info", "certainty": "unknown", "evidence": "active job has no activity timestamp"}
    try: age = current - datetime.fromisoformat(last).timestamp()
    except (TypeError, ValueError): return {"kind": "insufficient_telemetry", "severity": "info", "certainty": "unknown", "evidence": "activity timestamp is malformed"}
    tools = (activity or {}).get("tools") or {}
    if tools.get("current"):
        return None
    failures = tools.get("consecutive_failures") or 0
    if age >= 900 and failures >= 3:
        return {"kind": "potential_tool_loop", "severity": "warning", "certainty": "suspected", "duration_seconds": round(age), "evidence": f"no activity for {round(age)}s and {failures} consecutive tool failures"}
    if age >= 900:
        return {"kind": "potential_lack_of_progress", "severity": "warning", "certainty": "suspected", "duration_seconds": round(age), "evidence": f"no observable activity for {round(age)}s; current tool and inference activity are unavailable"}
    return None


def _memory() -> dict[str, Any]:
    values = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, value = line.split(":", 1); values[key] = int(value.split()[0]) * 1024
    except (OSError, ValueError): return {}
    total, available = values.get("MemTotal"), values.get("MemAvailable")
    return {"available_bytes": available, "used_percent": round((total - available) * 100 / total, 2) if total and available is not None else None}


def _swap_percent() -> Optional[float]:
    try:
        values = {line.split(":", 1)[0]: int(line.split()[1]) for line in Path("/proc/meminfo").read_text().splitlines() if line.startswith(("SwapTotal", "SwapFree"))}
        return round((values["SwapTotal"] - values["SwapFree"]) * 100 / values["SwapTotal"], 2) if values.get("SwapTotal") else 0.0
    except (OSError, ValueError, KeyError): return None


def _cpu_percent() -> Optional[float]:
    def read() -> tuple[int, int]:
        fields = Path("/proc/stat").read_text().splitlines()[0].split()[1:]
        nums = [int(x) for x in fields]; return sum(nums), nums[3] + (nums[4] if len(nums) > 4 else 0)
    try:
        first = read(); time.sleep(0.05); second = read(); total = second[0] - first[0]; idle = second[1] - first[1]
        return round((total - idle) * 100 / total, 2) if total else None
    except (OSError, ValueError, IndexError): return None


def _uptime() -> Optional[float]:
    try: return float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError): return None


def _thermal() -> dict[str, Any]:
    result: dict[str, Any] = {}
    for path in Path("/sys/class/thermal").glob("thermal_zone*/temp"):
        try: result[path.parent.name] = round(int(path.read_text()) / 1000, 2)
        except (OSError, ValueError): continue
    return result


def _tegrastats() -> dict[str, Any]:
    try:
        completed = subprocess.run(["timeout", "0.8", "tegrastats", "--interval", "100"],
                                   capture_output=True, text=True, timeout=2.0, check=False)
        stdout = completed.stdout or ""
    except OSError: return {}
    if isinstance(stdout, bytes):
        stdout = stdout.decode("utf-8", "replace")
    line = stdout.splitlines()[0] if stdout else ""
    result: dict[str, Any] = {"raw_fields": {}}
    for key, value in re.findall(r"(GR3D_FREQ|VDD_GPU|VDD_IN|VDD_CPU_GPU_CV|RAM)\s*[^0-9]*([0-9.]+)", line):
        result["raw_fields"][key] = float(value)
    temps = re.findall(r"(?:cpu|tj|gpu)@([0-9.]+)C", line, flags=re.IGNORECASE)
    if temps:
        result["temperature_celsius"] = max(float(value) for value in temps)
    power = re.search(r"VDD_GPU\s+([0-9.]+)mW", line)
    if power:
        result["power_mw"] = float(power.group(1))
    result["available"] = bool(result["raw_fields"])
    return result
