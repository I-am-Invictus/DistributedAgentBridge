#!/usr/bin/env bash
# Health-check the DistributedAgentBridge runtime daemon.
#
# Reads the bearer token from the runtime env file (override with
# AGENT_BRIDGE_RUNTIME_ENV_FILE) and queries the health and readiness
# endpoints. Exits 0 when the runtime is up and ready, 1 otherwise.
#
# Usage:
#   scripts/runtime-health.sh
#   scripts/runtime-health.sh http://127.0.0.1:4310
set -euo pipefail

ENV_FILE="${AGENT_BRIDGE_RUNTIME_ENV_FILE:-$HOME/.config/agent-bridge/runtime.env}"
if [[ -f "$ENV_FILE" ]]; then
  set -a
  # shellcheck disable=SC1090
  . "$ENV_FILE"
  set +a
fi

BASE_URL="${1:-http://${AGENT_BRIDGE_RUNTIME_HOST:-127.0.0.1}:${AGENT_BRIDGE_RUNTIME_PORT:-4310}}"
TOKEN="${AGENT_BRIDGE_RUNTIME_TOKEN:-}"

if [[ -z "$TOKEN" ]]; then
  echo "runtime-health: no token (set AGENT_BRIDGE_RUNTIME_TOKEN or the env file)" >&2
  exit 1
fi

health="$(curl -sf -H "Authorization: Bearer ${TOKEN}" "${BASE_URL}/health")" || {
  echo "runtime-health: daemon not reachable at ${BASE_URL}" >&2
  exit 1
}
echo "health:  ${health}"

ready="$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer ${TOKEN}" "${BASE_URL}/ready")" || true
if [[ "$ready" == "200" ]]; then
  echo "ready:   yes"
  exit 0
fi
echo "ready:   no (HTTP ${ready}) — startup recovery may still be running" >&2
exit 1