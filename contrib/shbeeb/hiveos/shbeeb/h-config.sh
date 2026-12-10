#!/usr/bin/env bash
# Called by HiveOS with the flight sheet values. Writes config.env for h-run.sh.
#   Wallet and worker template (CUSTOM_TEMPLATE): your SHBC address, e.g. %WAL%  (or %WAL%.%WORKER_NAME%)
#   Pool URL (CUSTOM_URL):  https://shbeebpool.com/coin   (the default)
#   Pass (CUSTOM_PASS):     public (share every block, the default) or solo (keep the blocks you find)
#   Extra config (CUSTOM_USER_CONFIG): extra miner options, e.g. --device cuda  or  --gpus 0,2
cd "$(dirname "$0")"
. h-manifest.conf

tpl="${CUSTOM_TEMPLATE:-}"
address="${tpl%%.*}"
worker="${tpl#*.}"; [[ "$worker" == "$tpl" || -z "$worker" ]] && worker="${WORKER_NAME:-$(hostname)}"
mode="${CUSTOM_PASS:-public}"; [[ "$mode" != solo ]] && mode=public
url="${CUSTOM_URL:-https://shbeebpool.com/coin}"
url="${url%% *}"   # HiveOS allows several URLs separated by spaces; the miner uses the first

if [[ ! "$address" =~ ^shb1[02-9ac-hj-np-z]{20,90}$ && ! "$address" =~ ^[Ss][1-9A-HJ-NP-Za-km-z]{25,40}$ ]]; then
  echo "shbeeb: '$address' doesn't look like an SHBC address (shb1...). Put your address in the flight sheet wallet." >&2
fi

{
  printf 'SHB_ADDRESS=%q\n' "$address"
  printf 'SHB_WORKER=%q\n' "${worker//[^A-Za-z0-9_-]/}"
  printf 'SHB_POOL=%q\n' "$url"
  printf 'SHB_MODE=%q\n' "$mode"
  printf 'SHB_EXTRA=%q\n' "${CUSTOM_USER_CONFIG:-}"
} > "$CUSTOM_CONFIG_FILENAME"
