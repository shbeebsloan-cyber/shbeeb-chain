#!/bin/bash
# Builds dist/shbeeb-<version>-{macos,windows}.zip. Mac binaries come from build/bin; Windows binaries from
# $WIN_BIN (a folder with shbeebd.exe and shbeeb-cli.exe) and $LINUX_BIN, if set.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/../../.." && pwd); SH="$ROOT/contrib/shbeeb"
VER=${VER:-$(cd "$ROOT" && git describe --always --dirty)}
OUT="$ROOT/dist"; STAGE="$OUT/stage"; rm -rf "$STAGE"; mkdir -p "$STAGE"
pack() { # name installer binaries...
  local name=$1 installer=$2; shift 2; local d="$STAGE/shbeeb-$VER-$name"
  mkdir -p "$d/bin" "$d/miner" "$d/trainer"; cp "$@" "$d/bin/"
  cp "$SH/gpu_miner.py" "$SH/shbeebhash.py" "$SH/shbeebhash.cl" "$d/miner/"
  cp "$SH"/training/{shbeeb_trainer,participant,protocol,ptrain,ptrain_dev}.py "$d/trainer/"   # training text comes from peers
  cp "$SH/install/README.txt" "$SH/install/$installer" "$d/"
  (cd "$STAGE" && rm -f "../shbeeb-$VER-$name.zip" && zip -qr "../shbeeb-$VER-$name.zip" "shbeeb-$VER-$name")
  echo "$OUT/shbeeb-$VER-$name.zip"
}
pack macos-apple-silicon install-mac.sh "$ROOT/build/bin/shbeebd" "$ROOT/build/bin/shbeeb-cli"
[ -n "${LINUX_BIN:-}" ] && pack linux-x86_64 install-linux.sh "$LINUX_BIN/shbeebd" "$LINUX_BIN/shbeeb-cli"
[ -n "${WIN_BIN:-}" ] && pack windows install-windows.ps1 "$WIN_BIN/shbeebd.exe" "$WIN_BIN/shbeeb-cli.exe"
rm -rf "$STAGE"
