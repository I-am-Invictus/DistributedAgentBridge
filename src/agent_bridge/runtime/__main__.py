"""CLI entry point: run the persistent orchestration runtime daemon.

Usage::

    AGENT_BRIDGE_RUNTIME_TOKEN=... \\
        .venv/bin/python -m agent_bridge.runtime [--db PATH] [--config PATH]
            [--host 127.0.0.1] [--port 4310] ...

Logging goes to stderr; stdout is reserved for future machine-readable use.
Exit codes: ``0`` graceful shutdown, ``1`` startup failure (configuration,
schema, ownership conflict, or fenced ownership loss).

The daemon is fail-closed by design: it refuses to start when another live
runtime owns the database, and it never falls back to serving without
ownership. Deployment artifacts (systemd user unit template, launch and
health scripts, rollback notes) live in ``deploy/`` and ``scripts/`` and are
not installed by this phase.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys
from typing import Optional, Sequence

from ..config import ConfigError
from ..storage import SchemaVersionError
from .daemon import (
    DEFAULT_LEASE_HEARTBEAT_SECONDS,
    DEFAULT_LEASE_TTL_SECONDS,
    DEFAULT_RECOVERY_MAX_ATTEMPTS,
    DEFAULT_RECOVERY_RETRY_INTERVAL_SECONDS,
    OwnershipConflictError,
    OwnershipLostDuringStartupError,
    RuntimeDaemon,
)
from .protocol import PROTOCOL_VERSION
from .transport import (
    DEFAULT_HOST,
    DEFAULT_MAX_BODY_BYTES,
    DEFAULT_PORT,
    DEFAULT_REQUEST_TIMEOUT,
    is_loopback,
)

logger = logging.getLogger(__name__)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-bridge-runtime",
        description=(
            "Persistent orchestration runtime daemon: owns scheduling, worker "
            "monitoring, recovery, and durable state independently of MCP "
            "client lifetimes."
        ),
    )
    parser.add_argument(
        "--db",
        default="data/agent_bridge.db",
        help="path to the SQLite runtime database (default: %(default)s)",
    )
    parser.add_argument(
        "--config",
        default="config/workers.yaml",
        help="path to the worker registry YAML (default: %(default)s)",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("AGENT_BRIDGE_RUNTIME_HOST", DEFAULT_HOST),
        help=(
            "bind address (default: %(default)s; env AGENT_BRIDGE_RUNTIME_HOST). "
            "Loopback is the supported deployment; non-loopback binding is an "
            "explicit, warned operator choice."
        ),
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("AGENT_BRIDGE_RUNTIME_PORT", DEFAULT_PORT)),
        help="bind port, 0 for an ephemeral port (default: %(default)s; "
        "env AGENT_BRIDGE_RUNTIME_PORT)",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("AGENT_BRIDGE_RUNTIME_TOKEN"),
        help=(
            "bearer token for the control API (required; env "
            "AGENT_BRIDGE_RUNTIME_TOKEN — see config/runtime.example.env)"
        ),
    )
    parser.add_argument(
        "--principal-credentials",
        default=os.environ.get("AGENT_BRIDGE_PRINCIPAL_CREDENTIALS"),
        help="owner-only JSON credential binding file for V2 operations",
    )
    parser.add_argument(
        "--request-timeout",
        type=float,
        default=DEFAULT_REQUEST_TIMEOUT,
        help="per-request handler timeout in seconds (default: %(default)s)",
    )
    parser.add_argument(
        "--max-body-bytes",
        type=int,
        default=DEFAULT_MAX_BODY_BYTES,
        help="maximum RPC request body size (default: %(default)s)",
    )
    parser.add_argument(
        "--lease-heartbeat-seconds",
        type=float,
        default=DEFAULT_LEASE_HEARTBEAT_SECONDS,
        help="ownership heartbeat interval (default: %(default)s)",
    )
    parser.add_argument(
        "--lease-ttl-seconds",
        type=float,
        default=DEFAULT_LEASE_TTL_SECONDS,
        help="ownership lease TTL before stale takeover (default: %(default)s)",
    )
    parser.add_argument(
        "--recovery-max-attempts",
        type=int,
        default=DEFAULT_RECOVERY_MAX_ATTEMPTS,
        help="bounded reconciliation attempts for unlocatable sessions "
        "(default: %(default)s)",
    )
    parser.add_argument(
        "--recovery-retry-interval-seconds",
        type=float,
        default=DEFAULT_RECOVERY_RETRY_INTERVAL_SECONDS,
        help="interval between bounded reconciliation retries "
        "(default: %(default)s)",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )

    # Startup step 1: configuration validation — fail closed, explicitly.
    token = (args.token or "").strip()
    if not token:
        print(
            "error: a runtime token is required; set AGENT_BRIDGE_RUNTIME_TOKEN "
            "or pass --token (see config/runtime.example.env). The loopback "
            "API is shared across local users and must not run unauthenticated.",
            file=sys.stderr,
        )
        return 1
    if args.port < 0 or args.port > 65535:
        print(f"error: invalid port {args.port}", file=sys.stderr)
        return 1
    if not is_loopback(args.host):
        logger.warning(
            "binding to non-loopback host %s exposes the runtime API beyond "
            "this machine; the trust model assumes a local-only deployment",
            args.host,
        )
    try:
        db_dir = os.path.dirname(os.path.abspath(args.db))
        os.makedirs(db_dir, exist_ok=True)
    except OSError as exc:
        print(f"error: cannot create database directory: {exc}", file=sys.stderr)
        return 1

    try:
        from .identity import load_principal_tokens
        principal_tokens = load_principal_tokens(args.principal_credentials) if args.principal_credentials else {}
    except (OSError, ValueError) as exc:
        print(f"error: invalid principal credentials: {exc}", file=sys.stderr)
        return 1

    try:
        daemon = RuntimeDaemon(
            db_path=args.db,
            config_path=args.config,
            host=args.host,
            port=args.port,
            token=token,
            principal_tokens=principal_tokens,
            lease_heartbeat_seconds=args.lease_heartbeat_seconds,
            lease_ttl_seconds=args.lease_ttl_seconds,
            recovery_max_attempts=args.recovery_max_attempts,
            recovery_retry_interval_seconds=args.recovery_retry_interval_seconds,
            request_timeout=args.request_timeout,
            max_body_bytes=args.max_body_bytes,
            exit_requested=asyncio.Event(),
        )
    except (ConfigError, SchemaVersionError, ValueError) as exc:
        print(f"runtime configuration error: {exc}", file=sys.stderr)
        return 1

    try:
        return asyncio.run(_serve(daemon))
    except KeyboardInterrupt:
        return 0


async def _serve(daemon: RuntimeDaemon) -> int:
    loop = asyncio.get_running_loop()
    exit_requested = daemon.exit_event
    if exit_requested is None:  # pragma: no cover - defensive
        exit_requested = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, exit_requested.set)
        except (NotImplementedError, AttributeError):  # pragma: no cover
            pass

    try:
        await daemon.start()
    except OwnershipConflictError as exc:
        logger.error("runtime ownership conflict: %s", exc)
        return 1
    except OwnershipLostDuringStartupError as exc:
        logger.error("%s", exc)
        return 1
    except Exception:
        logger.exception("runtime startup failed")
        return 1

    logger.info(
        "runtime serving protocol v%d on http://%s:%s",
        PROTOCOL_VERSION,
        daemon.server.host,
        daemon.bound_port,
    )
    await exit_requested.wait()
    await daemon.stop()
    if daemon.ownership_lost:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
