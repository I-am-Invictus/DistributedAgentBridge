#!/usr/bin/env python3
"""Manual principal-engineer CLI for the DistributedAgentBridge (Phase 4E).

Renders, submits, and inspects principal decision packets, and reports/sets
cost-policy controls. This is the human-facing surface of the principal
workflow: compact packets in, structured responses out. It invokes no model
and never proxies inference — every operation is deterministic.

Backends (exactly one; there is no automatic fallback):

* daemon mode (recommended when the runtime daemon is running):
  ``--runtime-url URL`` (or ``AGENT_BRIDGE_RUNTIME_URL``) plus
  ``--token TOKEN`` (or ``AGENT_BRIDGE_RUNTIME_TOKEN``). The CLI is then a
  thin client of the authoritative runtime, like the MCP server.
* direct mode (standalone/embedded deployments only):
  ``--db PATH --config PATH``. Opens the SQLite database in-process. If a
  lease file exists for the database, the CLI warns that a live runtime
  peer may own it — direct writes from two processes are not supported.

Usage:
    principal_cli.py pending [--project ID] [--json]
    principal_cli.py export --kind KIND --project ID
        [--milestone ID] [--escalation ID] [--objective TEXT]
        [--decision TEXT] [--requirement TEXT]... [--alternative TEXT]...
        [--permit ACTION]... [--json]
    principal_cli.py submit --packet ID (--response TEXT | --response-file PATH) [--json]
    principal_cli.py status [--packet ID] [--project ID] [--status S] [--json]
    principal_cli.py cost-status [--json]
    principal_cli.py cost-set KEY VALUE [--json]
    principal_cli.py cost-clear KEY [--json]

Exit codes: 0 success (for ``submit``: the response was *accepted*);
1 runtime/config error; 3 the response was rejected at the boundary (a
legitimate outcome — see the printed reason; a corrected decision requires
re-exporting a fresh packet).

Packet kinds: project_init, milestone_plan, architecture_decision,
escalation_resolution, critical_review, milestone_acceptance.
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import os
import sys
from typing import Any, Optional

# Allow running from a source checkout without installation.
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SRC = os.path.join(_REPO_ROOT, "src")
if os.path.isdir(_SRC) and _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from agent_bridge.runtime.client import DaemonClient, RuntimeUnavailableError  # noqa: E402

PACKET_KINDS = (
    "project_init",
    "milestone_plan",
    "architecture_decision",
    "escalation_resolution",
    "critical_review",
    "milestone_acceptance",
)


async def _call(backend: Any, name: str, /, **kwargs: Any) -> Any:
    """Normalize sync (BridgeService) and async (DaemonClient) operations."""
    result = getattr(backend, name)(**kwargs)
    if inspect.isawaitable(result):
        result = await result
    return result


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False, default=str))


def _warn_lease(db_path: str) -> None:
    """Best-effort warning when a lease file suggests a live runtime peer
    owns the database (direct mode only)."""
    lease_path = os.path.abspath(db_path) + ".lease"
    if not os.path.exists(lease_path):
        return
    try:
        with open(lease_path, "r", encoding="utf-8") as handle:
            lease = json.load(handle)
        pid = int(lease.get("pid", 0))
    except (OSError, ValueError, json.JSONDecodeError):
        pid = 0
    if pid > 0:
        try:
            os.kill(pid, 0)
            alive = True
        except OSError:
            alive = False
        if alive:
            print(
                f"warning: lease file {lease_path} names live pid {pid}; a "
                "runtime peer may own this database. Direct mode is for "
                "standalone use only — prefer --runtime-url when the daemon "
                "is running.",
                file=sys.stderr,
            )


def _build_backend(args: argparse.Namespace) -> Any:
    runtime_url = (args.runtime_url or os.environ.get("AGENT_BRIDGE_RUNTIME_URL") or "").strip()
    if runtime_url:
        token = (args.token or os.environ.get("AGENT_BRIDGE_RUNTIME_TOKEN") or "").strip()
        if not token:
            raise SystemExit(
                "daemon mode requires --token or AGENT_BRIDGE_RUNTIME_TOKEN "
                "(the runtime daemon refuses unauthenticated requests)"
            )
        return DaemonClient(runtime_url=runtime_url, token=token), True
    if not os.path.exists(args.db):
        raise SystemExit(
            f"database not found: {args.db} (direct mode requires an existing "
            "database, or use --runtime-url for daemon mode)"
        )
    if not os.path.exists(args.config):
        raise SystemExit(f"worker registry not found: {args.config}")
    from agent_bridge.service import BridgeService

    _warn_lease(args.db)
    return BridgeService(args.db, args.config), False


# ------------------------------------------------------------------- commands


async def cmd_pending(backend: Any, args: argparse.Namespace) -> int:
    result = await _call(backend, "principal_pending", project_id=args.project)
    if args.json:
        _print_json(result)
        return 0
    packets = result.get("packets", [])
    if not packets:
        print("no pending principal packets")
        return 0
    print(f"{len(packets)} pending packet(s):")
    for packet in packets:
        objective = (packet.get("objective") or "").strip()
        if len(objective) > 72:
            objective = objective[:71] + "..."
        print(
            f"  {packet['packet_id']}  [{packet['kind']}]  "
            f"project={packet['project_id']}  created={packet['created_at']}"
        )
        if objective:
            print(f"      {objective}")
    return 0


async def cmd_export(backend: Any, args: argparse.Namespace) -> int:
    result = await _call(
        backend,
        "principal_export",
        kind=args.kind,
        project_id=args.project,
        milestone_id=args.milestone,
        escalation_id=args.escalation,
        objective=args.objective or "",
        decision_requested=args.decision or "",
        requirements=args.requirement or None,
        alternatives=args.alternative or None,
        permitted=args.permit or None,
    )
    if args.json:
        _print_json(result)
        return 0
    # The packet markdown goes to stdout (pipeable into an editor); the
    # identity/omission notice goes to stderr so stdout stays clean.
    print(result["markdown"])
    print(
        f"\npacket={result['packet_id']} fingerprint={result['fingerprint']} "
        f"path={result['path']}"
        + (" [context truncated — see 'omitted']" if result["omitted"] else ""),
        file=sys.stderr,
    )
    return 0


async def cmd_submit(backend: Any, args: argparse.Namespace) -> int:
    if bool(args.response) == bool(args.response_file):
        raise SystemExit("submit requires exactly one of --response / --response-file")
    if args.response_file:
        with open(args.response_file, "r", encoding="utf-8") as handle:
            response: Any = handle.read()
    else:
        response = args.response
    result = await _call(
        backend, "principal_submit", packet_id=args.packet, response=response
    )
    if args.json:
        _print_json(result)
    elif result["accepted"]:
        print(f"response {result['response_id']} accepted for packet {result['packet_id']}")
        if result["applied"]:
            print(json.dumps(result["applied"], indent=2, default=str))
    else:
        print(
            f"response REJECTED for packet {result['packet_id']}: {result['reason']}",
            file=sys.stderr,
        )
        if result["failures"]:
            print(json.dumps(result["failures"], indent=2), file=sys.stderr)
    return 0 if result["accepted"] else 3


async def cmd_status(backend: Any, args: argparse.Namespace) -> int:
    result = await _call(
        backend,
        "principal_status",
        packet_id=args.packet,
        project_id=args.project,
        status=args.status,
    )
    if args.json:
        _print_json(result)
        return 0
    if args.packet:
        packet = result.get("packet") or {}
        print(f"packet {packet.get('packet_id')}")
        print(f"  kind:       {packet.get('kind')}")
        print(f"  status:     {packet.get('status')}")
        print(f"  project:    {packet.get('project_id')}")
        if packet.get("milestone_id"):
            print(f"  milestone:  {packet['milestone_id']}")
        if packet.get("escalation_id"):
            print(f"  escalation: {packet['escalation_id']}")
        print(f"  objective:  {packet.get('objective', '')}")
        print(f"  fingerprint: {packet.get('fingerprint')}")
        print(f"  path:       {packet.get('path')}")
        response = result.get("response")
        if response is None:
            print("  response:   (none — packet is pending)")
        else:
            print(f"  response:   {response.get('response_id')} "
                  f"[{response.get('validation')}]")
            if response.get("validation_reason"):
                print(f"    reason:   {response['validation_reason']}")
            if response.get("applied"):
                print(f"    applied:  {json.dumps(response['applied'], default=str)}")
        return 0
    packets = result.get("packets", [])
    if not packets:
        print("no principal packets match the filter")
        return 0
    print(f"{len(packets)} packet(s):")
    for packet in packets:
        print(
            f"  {packet['packet_id']}  [{packet['kind']}]  {packet['status']}  "
            f"project={packet['project_id']}  created={packet['created_at']}"
        )
    return 0


async def cmd_cost_status(backend: Any, args: argparse.Namespace) -> int:
    result = await _call(backend, "cost_status")
    if args.json:
        _print_json(result)
        return 0
    policy = result.get("policy", {})
    budget = policy.get("budget", {})
    print(f"profile:                     {policy.get('profile')}")
    print(f"external inference enabled:  {policy.get('external_inference_enabled')}")
    print(f"automatic external allowed:  {policy.get('automatic_external_inference')}")
    print(f"allowed providers:           {policy.get('allowed_providers') or '(all)'}")
    print(f"allowed models:              {policy.get('allowed_models') or '(all)'}")
    print(f"period:                      {result.get('period')}")
    print(f"budget invocations/period:   {budget.get('invocations_per_period')}")
    print(f"budget est. cost/period:     {budget.get('estimated_cost_per_period')}")
    print(f"budget tokens/period:        {budget.get('tokens_per_period')}")
    print(f"budget escalations/period:   {budget.get('escalations_per_period')}")
    usage = result.get("usage", {})
    if usage:
        print("usage this period:")
        for counter, by_source in sorted(usage.items()):
            for source, amount in sorted(by_source.items()):
                print(f"  {counter} [{source}] = {amount}")
    else:
        print("usage this period:        (none)")
    remaining = result.get("remaining", {})
    print(
        "remaining:                 "
        f"invocations={remaining.get('invocations')} "
        f"estimated_cost={remaining.get('estimated_cost')} "
        f"escalations={remaining.get('escalations')}"
    )
    honesty = result.get("honesty", {}).get("note")
    if honesty:
        print(f"\nnote: {honesty}")
    overrides = policy.get("overrides") or {}
    if overrides:
        print(f"overrides: {json.dumps(overrides)}")
    return 0


async def cmd_cost_set(backend: Any, args: argparse.Namespace) -> int:
    value: Optional[str] = None if args.command == "cost-clear" else args.value
    result = await _call(backend, "cost_policy_set", key=args.key, value=value)
    if args.json:
        _print_json(result)
    else:
        action = "cleared" if value is None else "set"
        print(f"override {args.key} {action}; effective policy:")
        _print_json(result)
    return 0


# ---------------------------------------------------------------------- main


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="principal_cli",
        description=(
            "Manual principal-engineer interface: decision packets, "
            "responses, and cost-policy controls. Invokes no model."
        ),
        epilog=(
            "Backend: --runtime-url/--token (daemon) or --db/--config "
            "(direct, standalone only). No automatic fallback between them. "
            "--json may appear before or after the subcommand."
        ),
    )
    parser.add_argument("--runtime-url", default=None,
                        help="daemon base URL (default: AGENT_BRIDGE_RUNTIME_URL)")
    parser.add_argument("--token", default=None,
                        help="daemon auth token (default: AGENT_BRIDGE_RUNTIME_TOKEN)")
    parser.add_argument("--db", default="data/agent_bridge.db",
                        help="SQLite database path (direct mode; default: %(default)s)")
    parser.add_argument("--config", default="config/workers.yaml",
                        help="worker registry YAML (direct mode; default: %(default)s)")
    parser.add_argument("--json", action="store_true",
                        help="emit the raw operation result as JSON")

    sub = parser.add_subparsers(dest="command", required=True)

    def _with_json(subparser: argparse.ArgumentParser) -> argparse.ArgumentParser:
        # SUPPRESS keeps a subcommand-level --json from clobbering a
        # top-level --json (and vice versa), so both placements work.
        subparser.add_argument(
            "--json", action="store_true", default=argparse.SUPPRESS,
            help="emit the raw operation result as JSON",
        )
        return subparser

    pending = _with_json(sub.add_parser("pending", help="list packets awaiting a decision"))
    pending.add_argument("--project", default=None)

    export = _with_json(sub.add_parser("export", help="render one decision packet"))
    export.add_argument("--kind", required=True, choices=PACKET_KINDS)
    export.add_argument("--project", required=True)
    export.add_argument("--milestone", default=None)
    export.add_argument("--escalation", default=None)
    export.add_argument("--objective", default=None)
    export.add_argument("--decision", default=None, help="decision requested text")
    export.add_argument("--requirement", action="append", default=None)
    export.add_argument("--alternative", action="append", default=None)
    export.add_argument("--permit", action="append", default=None,
                        help="narrow the permitted actions (repeatable)")

    submit = _with_json(sub.add_parser("submit", help="submit one principal response"))
    submit.add_argument("--packet", required=True)
    submit.add_argument("--response", default=None,
                        help="response text (bare/fenced/prose JSON)")
    submit.add_argument("--response-file", default=None,
                        help="path to a file holding the response text")

    status = _with_json(sub.add_parser("status", help="inspect packets and responses"))
    status.add_argument("--packet", default=None)
    status.add_argument("--project", default=None)
    status.add_argument("--status", default=None,
                        help="filter: rendered | answered")

    _with_json(sub.add_parser("cost-status", help="effective policy, usage, remaining budget"))

    cost_set = _with_json(sub.add_parser("cost-set", help="set one cost-policy override"))
    cost_set.add_argument("key")
    cost_set.add_argument("value")

    cost_clear = _with_json(sub.add_parser("cost-clear", help="clear one cost-policy override"))
    cost_clear.add_argument("key")

    return parser


async def _run() -> int:
    args = _build_parser().parse_args()
    backend, is_daemon = _build_backend(args)
    try:
        if is_daemon:
            await backend.startup()  # health probe; never raises
        handlers = {
            "pending": cmd_pending,
            "export": cmd_export,
            "submit": cmd_submit,
            "status": cmd_status,
            "cost-status": cmd_cost_status,
            "cost-set": cmd_cost_set,
            "cost-clear": cmd_cost_set,
        }
        return await handlers[args.command](backend, args)
    except KeyError as exc:
        # KeyError's str() adds quotes; unwrap for a clean message.
        arg = exc.args[0] if exc.args else exc
        print(f"error: {arg}", file=sys.stderr)
        return 1
    except (RuntimeUnavailableError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        if is_daemon:
            await backend.shutdown()


def main() -> int:
    try:
        return asyncio.run(_run())
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())