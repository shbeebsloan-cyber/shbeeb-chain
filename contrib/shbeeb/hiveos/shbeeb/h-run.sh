#!/usr/bin/env bash
set -eo pipefail
cd "$(dirname "$0")"
. ./h-manifest.conf
mkdir -p "$(dirname "$CUSTOM_LOG_BASENAME")" /run/shbeeb
exec > >(tee -a "${CUSTOM_LOG_BASENAME}.log") 2>&1
[[ -s "$CUSTOM_CONFIG_FILENAME" ]] || { echo "Apply a valid Shbeeb flight sheet first"; exit 1; }
PY="$PWD/venv/bin/python"
if [[ ! -x "$PY" ]]; then
  if ! python3 -m venv "$PWD/venv"; then
    apt-get update -q
    apt-get install -y python3-venv
    python3 -m venv "$PWD/venv"
  fi
fi
if ! "$PY" -m pip --version >/dev/null 2>&1; then
  python3 -m venv "$PWD/venv"
fi
exec "$PY" -u launcher.py run "$CUSTOM_CONFIG_FILENAME" /run/shbeeb
