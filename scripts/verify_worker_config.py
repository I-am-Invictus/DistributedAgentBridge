#!/usr/bin/env python3
"""Verify worker registry inference configuration against live OpenCode servers.

Read-only verification for the Phase 3B revised architecture (decision D9 /
plan section 6): each ``opencode`` worker's server is probed with

- ``GET /global/health``      liveness + version
- ``GET /config/providers``   the server's configured providers/models

Both endpoints were verified against the installed OpenCode 1.18.27 API
(``GET /doc`` schema + live probes) before use. The server-reported
configuration is then compared against the registry's *expected* values:

- ``model``               the model id the worker is expected to serve
- ``inference_endpoint``  the expected provider base URL — compared as a
                          **string only**; this script never dereferences it
                          and sends no inference traffic (the bridge must not
                          become an inference proxy)

Only what the registry declares is checked: a worker without ``model`` or
without ``inference_endpoint`` skips the corresponding comparison (reported
as "not declared"). Mismatches are explicit; nothing is silently ignored.

Credentials come from the environment variables named by the registry
(``metadata.opencode.username_env`` / ``password_env``; defaults
``OPENCODE_SERVER_USERNAME`` / ``OPENCODE_SERVER_PASSWORD``) and are never
read from, written to, or printed by this script.

Usage:
    .venv/bin/python scripts/verify_worker_config.py [--config PATH]
                                                     [--worker ID]...
                                                     [--json] [--timeout SECS]

Exit status: 0 when every checked worker verifies OK, 1 on any mismatch /
unhealthy / unreachable worker, 2 on a registry/config error.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any, Optional

# Allow running from a source checkout without installation.
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SRC = os.path.join(_REPO_ROOT, "src")
if os.path.isdir(_SRC):
    sys.path.insert(0, _SRC)

from agent_bridge.adapters.session_driver import (  # noqa: E402
    DEFAULT_PASSWORD_ENV,
    DEFAULT_USERNAME_ENV,
)
from agent_bridge.config import ConfigError, load_workers  # noqa: E402
from agent_bridge.models import WorkerConfig  # noqa: E402


# --------------------------------------------------------------------- HTTP


def basic_auth_header(worker: WorkerConfig) -> Optional[str]:
    """Basic-auth header value from the env vars the registry names."""
    opts = (worker.metadata or {}).get("opencode") or {}
    username_env = opts.get("username_env") or DEFAULT_USERNAME_ENV
    password_env = opts.get("password_env") or DEFAULT_PASSWORD_ENV
    username = os.environ.get(username_env, "")
    password = os.environ.get(password_env, "")
    if not username and not password:
        return None
    return base64.b64encode(f"{username}:{password}".encode()).decode()


def fetch_json(url: str, timeout: float, auth: Optional[str]) -> Any:
    """GET ``url`` and parse JSON. Raises ``urllib`` errors to the caller."""
    request = urllib.request.Request(url)
    if auth:
        request.add_header("Authorization", f"Basic {auth}")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


# ------------------------------------------------------- pure verification


def verify_worker(worker: WorkerConfig, health: dict, providers: dict) -> dict:
    """Compare registry expectations against server-reported configuration.

    Pure function (no I/O) so the comparison logic is unit-testable; the HTTP
    wrapper :func:`check_worker` turns fetch failures into verdicts too.
    Returns a report dict with ``verdict`` in
    ``ok | mismatch | unhealthy | error``.
    """
    opts = (worker.metadata or {}).get("opencode") or {}
    report: dict[str, Any] = {
        "worker_id": worker.worker_id,
        "url": opts.get("url"),
        "expected_model": worker.model,
        "expected_endpoint": worker.inference_endpoint,
        "healthy": bool((health or {}).get("healthy")),
        "version": (health or {}).get("version"),
        "provider_id": None,
        "base_url": None,
        "limits": None,
        "model_found": False,
        "endpoint_match": None,
        "verdict": "ok",
        "details": [],
    }
    details = report["details"]

    if not report["healthy"]:
        report["verdict"] = "unhealthy"
        details.append("server reports unhealthy via GET /global/health")
        return report

    expected_model = worker.model
    expected_endpoint = worker.inference_endpoint
    if expected_model is None and expected_endpoint is None:
        details.append(
            "registry declares no model and no inference_endpoint; "
            "nothing to verify"
        )
        return report

    provider_list = (providers or {}).get("providers") or []

    if expected_model is None:
        # No model anchor: confirm the declared endpoint appears on any
        # provider (a multi-provider server has no unique baseURL otherwise).
        base_urls = [
            (p.get("options") or {}).get("baseURL") for p in provider_list
        ]
        if expected_endpoint in base_urls:
            report["endpoint_match"] = True
            report["base_url"] = expected_endpoint
            details.append(
                f"inference endpoint matches {expected_endpoint!r} "
                "(no model declared; matched on any provider)"
            )
        else:
            report["verdict"] = "mismatch"
            details.append(
                "no provider reports baseURL "
                f"{expected_endpoint!r} (string comparison only)"
            )
        return report

    # Find every provider offering the expected model.
    matches = [
        p for p in provider_list if expected_model in (p.get("models") or {})
    ]
    if not matches:
        report["verdict"] = "mismatch"
        details.append(
            f"expected model {expected_model!r} is not offered by any "
            "provider on the server"
        )
        return report

    provider = matches[0]
    report["provider_id"] = provider.get("id")
    report["base_url"] = (provider.get("options") or {}).get("baseURL")
    model_info = (provider.get("models") or {}).get(expected_model) or {}
    report["limits"] = model_info.get("limit")
    report["model_found"] = True
    details.append(
        f"model {expected_model!r} found (provider "
        f"{report['provider_id']!r}, baseURL {report['base_url']!r})"
    )

    if expected_endpoint is not None:
        if report["base_url"] is None:
            report["verdict"] = "mismatch"
            details.append(
                "server reports no baseURL for the expected model; cannot "
                f"confirm endpoint {expected_endpoint!r}"
            )
        elif report["base_url"] != expected_endpoint:
            report["verdict"] = "mismatch"
            details.append(
                "endpoint mismatch: server baseURL "
                f"{report['base_url']!r} != registry inference_endpoint "
                f"{expected_endpoint!r} (string comparison only; the "
                "endpoint was never dereferenced)"
            )
        else:
            report["endpoint_match"] = True
            details.append(f"inference endpoint matches {expected_endpoint!r}")

    return report


# ------------------------------------------------------------ HTTP wrapper


def check_worker(worker: WorkerConfig, timeout: float = 5.0) -> dict:
    """Probe one worker's server and verify it; never raises for server
    failures — they become explicit verdicts."""
    opts = (worker.metadata or {}).get("opencode") or {}
    url = (opts.get("url") or "").rstrip("/")
    report: dict[str, Any] = {
        "worker_id": worker.worker_id,
        "url": url or None,
        "expected_model": worker.model,
        "expected_endpoint": worker.inference_endpoint,
        "healthy": None,
        "version": None,
        "provider_id": None,
        "base_url": None,
        "limits": None,
        "model_found": False,
        "endpoint_match": None,
        "verdict": "ok",
        "details": [],
    }
    if not url:
        report["verdict"] = "error"
        report["details"].append("registry declares no metadata.opencode.url")
        return report

    auth = basic_auth_header(worker)
    try:
        health = fetch_json(f"{url}/global/health", timeout, auth)
        providers = fetch_json(f"{url}/config/providers", timeout, auth)
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            report["verdict"] = "error"
            report["details"].append(
                "server rejected credentials (401); check the username_env/"
                "password_env variables named by the registry"
            )
        else:
            report["verdict"] = "error"
            report["details"].append(f"server returned HTTP {exc.code}")
        return report
    except (urllib.error.URLError, OSError, ValueError) as exc:
        report["verdict"] = "unreachable"
        report["details"].append(f"server unreachable at {url}: {exc}")
        return report

    return verify_worker(worker, health or {}, providers or {})


# --------------------------------------------------------------------- CLI


def _format(report: dict) -> str:
    lines = [
        f"worker {report['worker_id']} ({report['url']})",
        f"  health: {'ok' if report['healthy'] else 'NOT OK'}"
        + (f" (version {report['version']})" if report["version"] else ""),
    ]
    if report["expected_model"]:
        lines.append(
            f"  expected model: {report['expected_model']} -> "
            + (
                f"found (provider {report['provider_id']}, "
                f"baseURL {report['base_url']})"
                if report["model_found"]
                else "NOT FOUND on the server"
            )
        )
    else:
        lines.append("  expected model: not declared")
    if report["expected_endpoint"]:
        match = report["endpoint_match"]
        lines.append(
            f"  expected endpoint: {report['expected_endpoint']} -> "
            + ("match" if match is True else "MISMATCH/UNCONFIRMED")
        )
    else:
        lines.append("  expected endpoint: not declared")
    if report["limits"]:
        lines.append(f"  limits: {json.dumps(report['limits'])}")
    for detail in report["details"]:
        lines.append(f"  - {detail}")
    lines.append(f"  verdict: {report['verdict']}")
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--config",
        default=os.path.join(_REPO_ROOT, "config", "workers.yaml"),
        help="worker registry YAML (default: config/workers.yaml)",
    )
    parser.add_argument(
        "--worker",
        action="append",
        default=None,
        help="only check this worker id (repeatable)",
    )
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--timeout", type=float, default=5.0, help="per-request seconds")
    args = parser.parse_args(argv)

    try:
        config = load_workers(args.config)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2

    workers = [w for w in config.workers if w.adapter == "opencode"]
    if args.worker:
        known = {w.worker_id for w in workers}
        unknown = [wid for wid in args.worker if wid not in known]
        if unknown:
            print(
                f"unknown opencode worker id(s): {', '.join(unknown)}",
                file=sys.stderr,
            )
            return 2
        workers = [w for w in workers if w.worker_id in args.worker]

    if not workers:
        print("no opencode workers in the registry; nothing to verify")
        return 0

    reports = [check_worker(w, timeout=args.timeout) for w in workers]
    if args.json:
        print(json.dumps(reports, indent=2))
    else:
        for report in reports:
            print(_format(report))
            print()

    all_ok = all(r["verdict"] == "ok" for r in reports)
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())