"""CLI entry point: run the DistributedAgentBridge MCP stdio server.

Logging goes to stderr only; stdout is reserved for the JSON-RPC protocol.
"""

import argparse
import logging
import os
import sys
from typing import Optional, Sequence

from .config import ConfigError
from .server import create_server
from .service import BridgeService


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
        help="path to the SQLite job database (default: %(default)s)",
    )
    parser.add_argument(
        "--config",
        default="config/workers.yaml",
        help="path to the worker registry YAML (default: %(default)s)",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )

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