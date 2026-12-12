#!/usr/bin/env bash
# Launch the DistributedAgentBridge MCP stdio server.
#
# Worker credentials are loaded from a private env file that is never
# committed and never logged. Override its location with
# AGENT_BRIDGE_ENV_FILE if needed.
#
# Usage:
#   scripts/run-bridge.sh                       # defaults from workers.yaml
#   scripts/run-bridge.sh --db /path/jobs.db    # extra CLI args pass through
set -euo pipefail

ENV_FILE="${AGENT_BRIDGE_ENV_FILE:-$HOME/.config/agent-bridge/bridge.env}"
if [[ -f "$ENV_FILE" ]]; then
  set -a
  # shellcheck disable=SC1090
  . "$ENV_FILE"
  set +a
fi

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"
exec "$REPO_ROOT/.venv/bin/agent-bridge" "$@"