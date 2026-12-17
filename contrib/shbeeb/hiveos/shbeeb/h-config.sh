#!/usr/bin/env bash
# Hive sources this file. Keep the caller's working directory and shell intact.
(
  cd "$(dirname "${BASH_SOURCE[0]}")" || exit 1
  . ./h-manifest.conf
  export CUSTOM_TEMPLATE CUSTOM_URL CUSTOM_PASS CUSTOM_USER_CONFIG WORKER_NAME
  python3 launcher.py configure "$CUSTOM_CONFIG_FILENAME"
)
