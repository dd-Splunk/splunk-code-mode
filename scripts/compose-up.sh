#!/usr/bin/env bash
# Start the local Splunk with the app mounted, wait until it is healthy, then
# register the app's MCP tool.
# Usage: ./scripts/compose-up.sh
# Env overrides: ENV_OUT, CONFIG_ENV, DC, SPLUNK_WAIT_TIMEOUT (seconds, default 1200).

set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

DC="${DC:-docker compose}"

# shellcheck source=scripts/load-env.sh
source "${ROOT}/scripts/load-env.sh"
# shellcheck source=scripts/license-env.sh
source "${ROOT}/scripts/license-env.sh"
load_env
load_license_env

if [[ -z "${SPLUNKBASE_USER:-}" || -z "${SPLUNKBASE_PASS:-}" ]]; then
  echo "Error: SPLUNKBASE_USER and SPLUNKBASE_PASS must be set (Splunk MCP Server download)." >&2
  exit 1
fi

echo "Starting Splunk (first start downloads the Splunk MCP Server and can take several minutes)..."
$DC up -d --wait --wait-timeout "${SPLUNK_WAIT_TIMEOUT:-1200}"

./scripts/splunk-rest.sh register
