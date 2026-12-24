#!/usr/bin/env bash
# Call the app's REST endpoints on the local Splunk as admin.
# Usage:
#   ./scripts/splunk-rest.sh register          # POST /services/splunk_code_mode/autoregister
#   ./scripts/splunk-rest.sh search '<json>'   # POST /services/splunk_code_mode/search
#   ./scripts/splunk-rest.sh registry          # GET  /services/mcp_tools (raw registry)
#
# The admin password reaches curl through a file descriptor (splunk_curl), not argv.
# TLS verification is off (-k): the target is the local container's self-signed cert
# on 127.0.0.1 only.

set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"

# shellcheck source=scripts/load-env.sh
source "${ROOT}/scripts/load-env.sh"
# shellcheck source=scripts/splunk-api-env.sh
source "${ROOT}/scripts/splunk-api-env.sh"
load_env
splunk_api_env

BASE="https://${SPLUNK_HOST}:${SPLUNK_MGMT_PORT:-${SPLUNK_PORT}}"
CURL_OPTS=(-k -sS --connect-timeout "$SPLUNK_CURL_CONNECT_TIMEOUT" --max-time "$SPLUNK_CURL_MAX_TIME")

pretty() {
  if command -v jq >/dev/null 2>&1; then jq .; else cat; echo; fi
}

case "${1:-}" in
  register)
    splunk_curl "${CURL_OPTS[@]}" -X POST \
      "${BASE}/services/splunk_code_mode/autoregister?output_mode=json" | pretty
    ;;
  search)
    splunk_curl "${CURL_OPTS[@]}" -X POST -H 'Content-Type: application/json' \
      --data "${2:-{\}}" "${BASE}/services/splunk_code_mode/search" | pretty
    ;;
  registry)
    splunk_curl "${CURL_OPTS[@]}" "${BASE}/services/mcp_tools?output_mode=json" | pretty
    ;;
  *)
    sed -n '2,6p' "$0" | sed 's/^# \{0,1\}//' >&2
    exit 1
    ;;
esac
