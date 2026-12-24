#!/usr/bin/env bash
# Manage the local Cursor config for the Splunk MCP Server of this dev stack.
#
# Usage:
#   ./scripts/mcp-cursor.sh update   # mint a token, write the header file, update .cursor/mcp.json
#   ./scripts/mcp-cursor.sh verify   # check the config, then call tools/list with the token
#   ./scripts/mcp-cursor.sh park     # remove the server from .cursor/mcp.json and delete the token file
#
# The bearer token lives only in the header file (mode 600, outside the repo):
#   ${SPLUNK_MCP_HEADER_FILE:-~/.config/splunk-code-mode/headers}
# .cursor/mcp.json passes it to mcp-remote with --header-file, so the token is neither in
# the repo nor in process arguments (ps).
#
# Env: CURSOR_MCP_JSON, SPLUNK_MCP_HEADER_FILE, SPLUNK_MCP_USER (default admin),
#      MCP_REMOTE_PACKAGE (default mcp-remote@0.15.2).
# TLS: the container uses a self-signed certificate, so curl runs with -k and mcp-remote with
# NODE_TLS_REJECT_UNAUTHORIZED=0. Both only ever talk to 127.0.0.1.

set -euo pipefail
# Everything this script writes (header file, config, temp files) is owner-only.
umask 077

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

# shellcheck source=scripts/load-env.sh
source "${ROOT}/scripts/load-env.sh"
# shellcheck source=scripts/splunk-api-env.sh
source "${ROOT}/scripts/splunk-api-env.sh"

# Same name as in the splunk-mcp repo: the server is the native Splunk MCP Server; the
# splunk_code_mode app only contributes one tool (splunk_code_mode_search) to its list.
SERVER_NAME="splunk-mcp-server"
LEGACY_SERVER_NAMES=("splunk-code-mode")
CURSOR_MCP_JSON="${CURSOR_MCP_JSON:-${ROOT}/.cursor/mcp.json}"
HEADER_FILE="${SPLUNK_MCP_HEADER_FILE:-${XDG_CONFIG_HOME:-$HOME/.config}/splunk-code-mode/headers}"
MCP_REMOTE="${MCP_REMOTE_PACKAGE:-mcp-remote@0.15.2}"

die() {
  echo "Error: $*" >&2
  exit 1
}

usage() {
  sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//' >&2
  exit "${1:-1}"
}

need() {
  command -v "$1" >/dev/null 2>&1 || die "$1 not found in PATH (brew install $2)"
}

# Ports come from config.env; no secret needed.
load_ports() {
  CONFIG_ENV="${CONFIG_ENV:-${ROOT}/config.env}"
  [[ -f "$CONFIG_ENV" ]] || die "missing $CONFIG_ENV"
  set -a
  # shellcheck disable=SC1090
  . "$CONFIG_ENV"
  set +a
  splunk_api_env
  MGMT_PORT="${SPLUNK_MGMT_PORT:-$SPLUNK_PORT}"
  ENDPOINT="https://${SPLUNK_HOST}:${MGMT_PORT}/services/mcp"
}

mint_token() {
  local base code response body token
  local opts=(-k -s --connect-timeout "$SPLUNK_CURL_CONNECT_TIMEOUT" --max-time "$SPLUNK_CURL_MAX_TIME")
  base="https://${SPLUNK_HOST}:${MGMT_PORT}/services/mcp_token"

  # Encryption key pair: 201 created, 409 already exists.
  code="$(splunk_curl "${opts[@]}" -X POST -d output_mode=json -o /dev/null -w '%{http_code}' \
    "${base}/key-pair" || true)"
  case "$code" in
    201 | 409) ;;
    401) die "Splunk rejected the admin credentials (HTTP 401): check SPLUNK_ADMIN_PASSWORD in .env" ;;
    000) die "cannot reach ${SPLUNK_HOST}:${MGMT_PORT} (is the stack up? make up)" ;;
    404) die "no /services/mcp_token endpoint: is Splunk MCP Server 2.1+ installed? (make status)" ;;
    *) die "key-pair request failed (HTTP ${code})" ;;
  esac

  response="$(splunk_curl "${opts[@]}" -X POST --data-urlencode "username=${SPLUNK_MCP_USER}" \
    -d output_mode=json -w '\n%{http_code}' "${base}/tokens" || true)"
  code="${response##*$'\n'}"
  body="${response%$'\n'*}"
  token="$(jq -r '.token // .entry[0].content.token // empty' <<<"$body" 2>/dev/null || true)"
  [[ -n "$token" ]] || die "token request failed (HTTP ${code}): $(jq -r '.messages[0].text // empty' <<<"$body" 2>/dev/null || true)"
  printf '%s' "$token"
}

# Atomically replace the header file. printf is a builtin: the token is never an exec argument.
write_header_file() {
  local token="$1" tmp
  [[ -n "$token" && "$token" != *[[:space:]]* ]] || die "refusing to write an empty or multi-line token"
  mkdir -p "$(dirname "$HEADER_FILE")"
  tmp="$(mktemp "${HEADER_FILE}.XXXXXX")"
  printf '# Written by scripts/mcp-cursor.sh. Splunk MCP bearer token (local dev stack); do not share.\nAuthorization: Bearer %s\n' \
    "$token" >"$tmp"
  chmod 600 "$tmp"
  mv "$tmp" "$HEADER_FILE"
}

write_cursor_config() {
  local npx_cmd block current tmp
  npx_cmd="$(command -v npx)"
  block="$(jq -n \
    --arg endpoint "$ENDPOINT" --arg header_file "$HEADER_FILE" \
    --arg npx_cmd "$npx_cmd" --arg mcp_remote "$MCP_REMOTE" \
    '{
      command: $npx_cmd,
      args: ["-y", $mcp_remote, $endpoint, "--header-file", $header_file],
      env: {NODE_TLS_REJECT_UNAUTHORIZED: "0"}
    }')"
  mkdir -p "$(dirname "$CURSOR_MCP_JSON")"
  if [[ -f "$CURSOR_MCP_JSON" ]] && jq empty "$CURSOR_MCP_JSON" 2>/dev/null; then
    current="$(cat "$CURSOR_MCP_JSON")"
  else
    [[ -f "$CURSOR_MCP_JSON" ]] && cp "$CURSOR_MCP_JSON" "${CURSOR_MCP_JSON}.backup.$(date +%s)"
    current='{}'
  fi
  tmp="$(mktemp "${CURSOR_MCP_JSON}.XXXXXX")"
  jq --arg name "$SERVER_NAME" --argjson block "$block" --argjson legacy "$(printf '%s\n' "${LEGACY_SERVER_NAMES[@]}" | jq -R . | jq -s .)" \
    '.mcpServers = (.mcpServers // {}) | .mcpServers[$name] = $block | del(.mcpServers[$legacy[]])' <<<"$current" >"$tmp"
  chmod 600 "$tmp"
  mv "$tmp" "$CURSOR_MCP_JSON"
}

cmd_update() {
  need jq jq
  need npx node
  load_env
  load_ports
  echo "Minting an MCP token for user '${SPLUNK_MCP_USER}' on ${SPLUNK_HOST}:${MGMT_PORT}..."
  write_header_file "$(mint_token)"
  write_cursor_config
  echo "Wrote token to ${HEADER_FILE} (mode 600; not in the repo or in the config)."
  echo "Wrote ${SERVER_NAME} to ${CURSOR_MCP_JSON}."
  echo "Reload MCP servers in Cursor (or restart Cursor)."
}

# Start the server exactly as Cursor does (command + args from the config) and run an MCP
# handshake over stdio. This catches what the direct HTTP call cannot: a wrong npx path, a bad
# --header-file, or mcp-remote falling back to OAuth. stdin is closed after a few seconds, which
# makes mcp-remote exit by itself.
verify_stdio() {
  local cmd out count line
  local -a args
  cmd="$(jq -r --arg n "$SERVER_NAME" '.mcpServers[$n].command' "$CURSOR_MCP_JSON")"
  args=()
  while IFS= read -r line; do args+=("$line"); done \
    < <(jq -r --arg n "$SERVER_NAME" '.mcpServers[$n].args[]' "$CURSOR_MCP_JSON")
  out="$( ( printf '%s\n' \
      '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"mcp-cursor-verify","version":"0"}}}' \
      '{"jsonrpc":"2.0","method":"notifications/initialized"}' \
      '{"jsonrpc":"2.0","id":2,"method":"tools/list"}'
      sleep "${MCP_STDIO_WAIT:-12}" ) \
    | NODE_TLS_REJECT_UNAUTHORIZED=0 "$cmd" "${args[@]}" 2>/dev/null || true)"
  count="$(jq -rs '[.[] | select(.id==2) | .result.tools | length] | first // empty' <<<"$out" 2>/dev/null || true)"
  [[ -n "$count" ]] || die "the server does not start the way Cursor starts it (${cmd} ${args[0]} ...): run it by hand to see the error"
  echo "OK: stdio handshake through mcp-remote (the way Cursor starts it): ${count} tool(s)."
}

cmd_verify() {
  need jq jq
  load_ports
  local tools
  [[ -f "$CURSOR_MCP_JSON" ]] || die "missing ${CURSOR_MCP_JSON} (run: make mcp-token)"
  jq -e --arg n "$SERVER_NAME" '.mcpServers[$n]' "$CURSOR_MCP_JSON" >/dev/null \
    || die "no mcpServers.${SERVER_NAME} in ${CURSOR_MCP_JSON} (run: make mcp-token)"
  if jq -e --arg n "$SERVER_NAME" '.mcpServers[$n].args | map(tostring) | any(test("^Authorization:"; "i"))' \
    "$CURSOR_MCP_JSON" >/dev/null; then
    die "the config passes the token on the command line (run: make mcp-token)"
  fi
  [[ -r "$HEADER_FILE" ]] || die "missing token file ${HEADER_FILE} (run: make mcp-token)"
  echo "OK: config ${CURSOR_MCP_JSON}"

  # Global on purpose: the EXIT trap runs after this function has returned.
  tmp="$(mktemp)"
  trap 'rm -f "$tmp"' EXIT
  # curl reads the header from the file (-H @file), so the token is not in its arguments.
  curl -ksS --fail --connect-timeout 10 --max-time 60 -X POST "$ENDPOINT" \
    -H "@${HEADER_FILE}" -H 'Content-Type: application/json' -H 'Accept: application/json' \
    --data '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' >"$tmp" \
    || die "tools/list failed at ${ENDPOINT} (token expired or revoked? run: make mcp-token)"
  jq -e '.jsonrpc=="2.0" and (.result.tools|type=="array")' "$tmp" >/dev/null \
    || die "unexpected response from ${ENDPOINT}"
  tools="$(jq -r '.result.tools | length' "$tmp")"
  echo "OK: token accepted, tools/list answered with ${tools} tool(s) (direct HTTP)."
  jq -r '.result.tools[].name | "  - " + .' "$tmp"
  verify_stdio
  if [[ "$tools" -eq 0 ]]; then
    echo "Warning: the MCP Server lists no tools, so Cursor will show none either." >&2
  elif ! jq -e 'any(.result.tools[]; .name == "splunk_code_mode_search")' "$tmp" >/dev/null; then
    echo "Warning: splunk_code_mode_search is not in the list (run: make register)." >&2
  else
    echo "OK: splunk_code_mode_search is listed with the native Splunk MCP Server tools."
  fi
}

cmd_park() {
  if [[ -f "$CURSOR_MCP_JSON" ]] && command -v jq >/dev/null 2>&1 && jq empty "$CURSOR_MCP_JSON" 2>/dev/null; then
    local tmp
    tmp="$(mktemp "${CURSOR_MCP_JSON}.XXXXXX")"
    jq --arg n "$SERVER_NAME" --argjson legacy "$(printf '%s\n' "${LEGACY_SERVER_NAMES[@]}" | jq -R . | jq -s .)" \
      'del(.mcpServers[$n]) | del(.mcpServers[$legacy[]])' "$CURSOR_MCP_JSON" >"$tmp"
    chmod 600 "$tmp"
    mv "$tmp" "$CURSOR_MCP_JSON"
    echo "Removed ${SERVER_NAME} from ${CURSOR_MCP_JSON}."
  fi
  if [[ -f "$HEADER_FILE" ]]; then
    rm -f "$HEADER_FILE"
    echo "Removed ${HEADER_FILE}."
  fi
}

case "${1:-}" in
  update) cmd_update ;;
  verify) cmd_verify ;;
  park) cmd_park ;;
  -h | --help) usage 0 ;;
  *) usage 1 ;;
esac
