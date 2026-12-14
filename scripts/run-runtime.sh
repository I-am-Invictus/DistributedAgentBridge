#!/usr/bin/env bash
# Launch the DistributedAgentBridge persistent runtime daemon.
#
# The daemon owns orchestration (scheduling, worker monitoring, recovery,
# durable state) independently of any MCP client or OpenCode session
# lifetime. It binds to loopback by default and requires a bearer token.
#
# Runtime settings are loaded from a private env file that is never
# committed and never logged. Override its location with
# AGENT_BRIDGE_RUNTIME_ENV_FILE if needed.
#
# Usage:
#   scripts/run-runtime.sh                     # defaults from runtime env file
#   scripts/run-runtime.sh --port 4310 ...     # extra CLI args pass through
set -euo pipefail

ENV_FILE="${AGENT_BRIDGE_RUNTIME_ENV_FILE:-$HOME/.config/agent-bridge/runtime.env}"
if [[ -f "$ENV_FILE" ]]; then
  set -a
  # shellcheck disable=SC1090
  . "$ENV_FILE"
  set +a
fi

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"
exec "$REPO_ROOT/.venv/bin/agent-bridge-runtime" "$@"