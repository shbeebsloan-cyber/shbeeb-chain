#!/bin/bash
# Builds dist/shbeeb-mainnet-{macos-apple-silicon,linux-x86_64,windows}.zip and signs their checksums. Mac programs come from
# build/bin; Linux and Windows ones from $LINUX_BIN and $WIN_BIN (folders with the node and shbeeb-cli), if set.
#
# A release is refused unless
#   - the checkout has no changes and is exactly at an annotated tag signed with the release key ($RELEASE_KEY),
#   - every program was built from that tag (each one carries its "shbeeb-build:" mark, see clientversion.cpp),
#   - the tag is the version in clientversion.h, and
#   - the known good block and the minimum chain work are recent (release/chain-checkpoint.py --check).
# TEST_BUILD=1 packs anything, unsigned, under names that say so.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/../../.." && pwd); SH="$ROOT/contrib/shbeeb"; OUT="$ROOT/dist"
RELEASE_KEY=${RELEASE_KEY:-F2F40363A323D5E48B6DBBF3481945879C671900}
cd "$ROOT"
stop() { echo "Not a release: $1" >&2; exit 1; }
if [ -n "${TEST_BUILD:-}" ]; then
  VER=$(git describe --always --dirty); PREFIX="shbeeb-TEST-$VER"
  echo "TEST BUILD of $VER: don't publish it" >&2
else
  [ -z "$(git status --porcelain)" ] || stop "there are changes that are not committed: $(git status --porcelain | head -3 | tr '\n' ' ')"
  VER=$(git describe --exact-match 2>/dev/null) || stop "this commit has no annotated tag (git tag -s v...)"
  # VALIDSIG names the key that signed (field 3) and the main key it belongs to (the last field)
  git verify-tag --raw "$VER" 2>&1 | awk -v k="$RELEASE_KEY" '$2 == "VALIDSIG" && ($3 == k || $NF == k) {ok = 1} END {exit !ok}' \
    || stop "tag $VER is not signed with the release key $RELEASE_KEY"
  grep -q "SHBEEB_VERSION{\"${VER#v}\"}" src/clientversion.h || stop "tag $VER, but clientversion.h names another version"
  python3 "$SH/release/chain-checkpoint.py" --check ${CLI:+--cli "$CLI"} ${SECOND_CLI:+--second "$SECOND_CLI"} >&2 \
    || stop "the known good block and minimum chain work need refreshing"
  PREFIX="shbeeb-mainnet"
fi
built_from() { # program: what its "shbeeb-build:" mark says
  LC_ALL=C grep -aoE 'shbeeb-build:[A-Za-z0-9._-]+' "$1" | head -1 | cut -d: -f2 || true
}
STAGE="$OUT/stage"; rm -rf "$STAGE"; mkdir -p "$STAGE"; ZIPS=()
pack() { # name installer binaries...
  local name=$1 installer=$2 b; shift 2; local d="$STAGE/$PREFIX-$name"
  if [ -z "${TEST_BUILD:-}" ]; then
    for b in "$@"; do [ "$(built_from "$b")" = "$VER" ] || stop "$b was built from '$(built_from "$b")', not $VER: build it again from the tag"; done
  fi
  mkdir -p "$d/bin" "$d/miner" "$d/trainer"; cp "$@" "$d/bin/"
  cp "$SH/gpu_miner.py" "$SH/shbeebhash.py" "$SH/shbeebhash.cl" "$SH/install/constraints.txt" "$d/miner/"
  cp "$SH"/training/{shbeeb_trainer,participant,protocol,ptrain,ptrain_dev}.py "$d/trainer/"   # training text comes from peers
  cp "$SH/install/README.txt" "$SH/install/$installer" "$d/"
  printf '%s\ncommit %s\n' "$VER" "$(git rev-parse HEAD)" > "$d/VERSION.txt"
  (cd "$STAGE" && rm -f "../$PREFIX-$name.zip" && zip -qrX "../$PREFIX-$name.zip" "$PREFIX-$name")
  ZIPS+=("$PREFIX-$name.zip"); echo "$OUT/$PREFIX-$name.zip"
}
pack macos-apple-silicon install-mac.sh "$ROOT/build/bin/shbeebd" "$ROOT/build/bin/shbeeb-cli"
if [ -n "${LINUX_BIN:-}" ]; then pack linux-x86_64 install-linux.sh "$LINUX_BIN/shbeebd" "$LINUX_BIN/shbeeb-cli"; fi
if [ -n "${WIN_BIN:-}" ]; then pack windows install-windows.ps1 "$WIN_BIN/shbeebd.exe" "$WIN_BIN/shbeeb-cli.exe"; fi
rm -rf "$STAGE"
if [ -z "${TEST_BUILD:-}" ]; then
  cd "$OUT"; rm -f SHA256SUMS SHA256SUMS.asc
  shasum -a 256 "${ZIPS[@]}" > SHA256SUMS
  gpg --armor --local-user "$RELEASE_KEY" --output SHA256SUMS.asc --detach-sign SHA256SUMS
  gpg --verify SHA256SUMS.asc SHA256SUMS 2>/dev/null && shasum -a 256 -c SHA256SUMS
  echo "Signed: $OUT/SHA256SUMS.asc"
fi
