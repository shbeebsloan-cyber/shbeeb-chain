#!/usr/bin/env bash
# Builds shbeeb-<version>.tar.gz for HiveOS (Flight sheet → Miner: Custom → Installation URL).
set -euo pipefail
cd "$(dirname "$0")"
export COPYFILE_DISABLE=1   # no macOS ._ files in the archive
. shbeeb/h-manifest.conf
out=$PWD/dist; rm -rf "$out/stage"; mkdir -p "$out/stage"
mkdir "$out/stage/shbeeb"
cp shbeeb/h-*.sh shbeeb/h-manifest.conf shbeeb/*.py shbeeb/turbo.cu shbeeb/TURBO-LICENSE ../../../COPYING "$out/stage/shbeeb/"
cp ../gpu_miner.py ../shbeebhash.py ../shbeebhash.cl "$out/stage/shbeeb/"
chmod +x "$out/stage/shbeeb/"*.sh "$out/stage/shbeeb/"*.py
if tar --version 2>/dev/null | grep -q bsdtar; then   # macOS: leave out Apple metadata
  tar -C "$out/stage" --no-mac-metadata --no-xattrs --uid 0 --gid 0 -czf "$out/shbeeb-$CUSTOM_VERSION.tar.gz" shbeeb
else
  tar -C "$out/stage" --owner=0 --group=0 -czf "$out/shbeeb-$CUSTOM_VERSION.tar.gz" shbeeb
fi
rm -rf "$out/stage"
cd "$out"
archive="shbeeb-$CUSTOM_VERSION.tar.gz"
if command -v shasum >/dev/null; then
  shasum -a 256 "$archive"
else
  sha256sum "$archive"
fi | tee "$archive.sha256"
