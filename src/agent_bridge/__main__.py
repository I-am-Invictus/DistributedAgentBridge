"""CLI entry point: run the DistributedAgentBridge MCP stdio server.

Two explicit runtime modes (Phase 4C §8):

* ``legacy`` (default) — the in-process orchestration runtime, exactly as in
  Phases 1-4B: this process owns the store, scheduler, watchers, and
  recovery, guarded by the database lease. Existing users keep a supported
  path without deploying the daemon.
* ``daemon`` — thin client of the persistent runtime daemon: this process
  proxies the MCP tools over HTTP to the authoritative runtime and owns no
  scheduler, no watchers, and no recovery. Its termination never cancels
  active jobs.

Mode selection is deterministic and fail-closed: ``--mode`` wins over the
``AGENT_BRIDGE_RUNTIME_MODE`` environment variable; daemon mode requires an
explicit ``--runtime-url`` (or ``AGENT_BRIDGE_RUNTIME_URL``) and
``AGENT_BRIDGE_RUNTIME_TOKEN``. There is deliberately **no automatic
fallback** to in-process scheduling when the daemon is unreachable — a
fallback could create a competing scheduler; instead every tool reports a
clear "runtime unavailable" error until the daemon is back.

Logging goes to stderr only; stdout is reserved for the JSON-RPC protocol.
"""

import argparse
import logging
import os
import sys
from typing import Optional, Sequence

from .config import ConfigError
from .runtime.client import DaemonClient
from .server import create_server
from .service import BridgeService

logger = logging.getLogger(__name__)

MODE_LEGACY = "legacy"
MODE_DAEMON = "daemon"


def _resolve_mode(explicit: Optional[str]) -> str:
    mode = (explicit or os.environ.get("AGENT_BRIDGE_RUNTIME_MODE") or MODE_LEGACY).strip().lower()
    if mode not in (MODE_LEGACY, MODE_DAEMON):
        raise ValueError(
            f"unknown runtime mode {mode!r}; supported modes: "
            f"{MODE_LEGACY}, {MODE_DAEMON}"
        )
    return mode


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="agent-bridge",
        description=(
            "MCP stdio server for delegating coding tasks to remote worker agents."
        ),
    )
    parser.add_argument(
        "--db",
        default="data/agent_bridge.db",
        help="path to the SQLite job database (legacy mode; default: %(default)s)",
    )
    parser.add_argument(
        "--config",
        default="config/workers.yaml",
        help="path to the worker registry YAML (legacy mode; default: %(default)s)",
    )
    parser.add_argument(
        "--mode",
        choices=[MODE_LEGACY, MODE_DAEMON],
        default=None,
        help=(
            "runtime mode (default: legacy, or AGENT_BRIDGE_RUNTIME_MODE). "
            "'daemon' proxies to the persistent runtime daemon and owns no "
            "scheduler; there is no automatic fallback between modes."
        ),
    )
    parser.add_argument(
        "--runtime-url",
        default=None,
        help=(
            "daemon base URL, e.g. http://127.0.0.1:4310 (daemon mode; "
            "default: AGENT_BRIDGE_RUNTIME_URL)"
        ),
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )

    try:
        mode = _resolve_mode(args.mode)
    except ValueError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 1

    if mode == MODE_DAEMON:
        runtime_url = (args.runtime_url or os.environ.get("AGENT_BRIDGE_RUNTIME_URL") or "").strip()
        if not runtime_url:
            print(
                "config error: daemon mode requires --runtime-url or "
                "AGENT_BRIDGE_RUNTIME_URL (e.g. http://127.0.0.1:4310)",
                file=sys.stderr,
            )
            return 1
        token = (os.environ.get("AGENT_BRIDGE_RUNTIME_TOKEN") or "").strip()
        if not token:
            print(
                "config error: daemon mode requires AGENT_BRIDGE_RUNTIME_TOKEN "
                "(the runtime daemon refuses unauthenticated requests; see "
                "config/runtime.example.env)",
                file=sys.stderr,
            )
            return 1
        client = DaemonClient(runtime_url=runtime_url, token=token)
        logger.info(
            "agent-bridge MCP server running in daemon-backed mode against %s",
            runtime_url,
        )
        server = create_server(client)
        server.run(transport="stdio")
        return 0

    # Legacy in-process mode: unchanged behavior (Phases 1-4B).
    try:
        db_dir = os.path.dirname(os.path.abspath(args.db))
        os.makedirs(db_dir, exist_ok=True)
        service = BridgeService(db_path=args.db, config_path=args.config)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 1

    server = create_server(service)
    server.run(transport="stdio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())