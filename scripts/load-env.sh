#!/usr/bin/env bash
# Source this file, then call: load_env
#
# Exports the secrets from $ENV_OUT (default .env) when that file exists; otherwise
# keeps what is already in the environment. Then exports config.env, which wins over
# leftover copies of its keys in .env.

load_env() {
  local root
  root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
  ENV_OUT="${ENV_OUT:-${root}/.env}"
  CONFIG_ENV="${CONFIG_ENV:-${root}/config.env}"

  if [[ -f "$ENV_OUT" ]]; then
    set -a
    # shellcheck disable=SC1090
    . "$ENV_OUT" || { echo "Error: could not read $ENV_OUT (see .env.example)." >&2; exit 1; }
    set +a
  fi

  [[ -f "$CONFIG_ENV" ]] || { echo "Error: missing $CONFIG_ENV." >&2; exit 1; }
  set -a
  # shellcheck disable=SC1090
  . "$CONFIG_ENV"
  set +a

  if [[ -z "${SPLUNK_ADMIN_PASSWORD:-}" ]]; then
    echo "Error: SPLUNK_ADMIN_PASSWORD is not set. cp .env.example .env and fill it in." >&2
    exit 1
  fi
}
