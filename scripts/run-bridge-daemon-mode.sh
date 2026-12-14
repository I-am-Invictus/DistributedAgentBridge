#!/usr/bin/env bash
# Launch the DistributedAgentBridge MCP stdio server in daemon-backed mode.
#
# In this mode the MCP process is a thin client of the persistent runtime
# daemon: it owns no scheduler, no watchers, and no recovery, and its
# termination never cancels active jobs. The daemon must already be running
# (see scripts/run-runtime.sh); this server fails closed at startup if the
# runtime URL or token is missing — there is no silent in-process fallback.
#
# Usage:
#   scripts/run-bridge-daemon-mode.sh
#   scripts/run-bridge-daemon-mode.sh --runtime-url http://127.0.0.1:4310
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
exec "$REPO_ROOT/.venv/bin/agent-bridge" --mode daemon "$@"