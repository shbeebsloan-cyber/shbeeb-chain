#!/usr/bin/env bash
# Sourced by the HiveOS agent every few seconds; must set $khs (total kH/s) and $stats (JSON).
_shb_dir=$(dirname "${BASH_SOURCE[0]}")
. "$_shb_dir/h-manifest.conf"
mapfile -t _shb_out < <(python3 "$_shb_dir/hive_stats.py" /run/shbeeb \
    "${GPU_STATS_JSON:-/run/hive/gpu-stats.json}" "$CUSTOM_VERSION" 2>/dev/null)
khs=${_shb_out[0]:-0}
stats=${_shb_out[1]:-null}
unset _shb_out _shb_dir
