#!/bin/bash
# Mines a private regtest chain (-test=asert) with mocked times and checks every block's nBits
# against the Python ASERT reference (asert.py).
set -e
BIN=${BIN:-$(cd "$(dirname "$0")/../../build/bin" && pwd)}
DIR=$(mktemp -d)
HERE=$(cd "$(dirname "$0")" && pwd)
CLI="$BIN/shbeeb-cli -datadir=$DIR -regtest -rpcport=29742"
"$BIN/shbeebd" -datadir="$DIR" -regtest -test=asert -port=29743 -rpcport=29742 -listen=0 -connect=0 -daemon=1 -fallbackfee=0.0001 >/dev/null
trap '$CLI stop >/dev/null 2>&1; sleep 2; rm -rf "$DIR"' EXIT
for i in $(seq 1 30); do $CLI getblockcount >/dev/null 2>&1 && break; sleep 1; done
$CLI createwallet t >/dev/null
ADDR=$($CLI getnewaddress)
T=$($CLI getblockheader "$($CLI getblockhash 0)" | python3 -c 'import json,sys; print(json.load(sys.stdin)["time"])')
mine() { # mine one block $1 seconds after the tip
  T=$((T + $1)); $CLI setmocktime $T; $CLI generatetoaddress 1 "$ADDR" 1000000000 >/dev/null; }
for i in $(seq 1 10); do mine 120; done   # on schedule: stays at the limit
for i in $(seq 1 40); do mine 15; done    # fast blocks: difficulty must rise
for i in $(seq 1 10); do mine 230; done   # slow (but under the 4-minute min-diff rule): eases off
mine 600                                   # testnet escape hatch: min difficulty
for i in $(seq 1 5); do mine 15; done     # back on ASERT
N=$($CLI getblockcount)
for h in $(seq 0 $N); do $CLI getblockheader "$($CLI getblockhash $h)"; done | python3 -c '
import json, sys
sys.path.insert(0, sys.argv[1]); import asert
asert.POW_LIMIT = int("7f" + "f" * 62, 16)
dec = json.JSONDecoder(); s = sys.stdin.read().strip(); hdrs = []
while s:
    o, i = dec.raw_decode(s); hdrs.append(o); s = s[i:].strip()
chain = [(h["time"], int(h["bits"], 16)) for h in hdrs]
bad = 0
for h in range(1, len(chain)):
    if chain[h][0] > chain[h-1][0] + 2 * asert.SPACING:
        want = asert.target_to_bits(asert.POW_LIMIT)
    else:
        want = asert.next_bits(chain[:h])
    if want != chain[h][1]:
        bad += 1; print(f"height {h}: node {chain[h][1]:08x} reference {want:08x}")
hardest = min(asert.bits_to_target(b) for _, b in chain)
print(f"{len(chain)-1} blocks checked, {bad} mismatches; hardest target is 1/{asert.POW_LIMIT/hardest:.2f} of the limit; tip bits {chain[-1][1]:08x}")
sys.exit(1 if bad else 0)' "$HERE"
