#!/bin/bash
# Runs a two-node Shbeeb Chain test network on this machine and checks the basics:
# peers connect, mining pays 10 SHBC, coins move between wallets, both nodes agree on the chain.
# Usage: contrib/shbeeb/local-testnet.sh [data folder]   (default: a temp folder, deleted afterwards)
set -euo pipefail
BIN="$(cd "$(dirname "$0")/../.." && pwd)/build/bin"
ROOT="${1:-$(mktemp -d -t shbeeb-testnet)}"
CLEAN=$([ -z "${1:-}" ] && echo yes || echo no)
CHAIN=-testnet4      # Shbeeb testnet (Bitcoin Core's testnet4 slot)
mkdir -p "$ROOT/a" "$ROOT/b"

start() { # name p2p-port rpc-port [extra args]
  "$BIN/shbeebd" $CHAIN -datadir="$ROOT/$1" -port="$2" -rpcport="$3" -rpcuser=test -rpcpassword=test \
    -listen=1 -bind=127.0.0.1 -discover=0 -dnsseed=0 -fixedseeds=0 -fallbackfee=0.0001 -daemonwait "${@:4}"
}
cli() { local n=$1; shift; local p; [ "$n" = a ] && p=19761 || p=19762
  "$BIN/shbeeb-cli" $CHAIN -rpcport=$p -rpcuser=test -rpcpassword=test "$@"; }
stop() { cli a stop >/dev/null 2>&1 || true; cli b stop >/dev/null 2>&1 || true; sleep 2; [ "$CLEAN" = yes ] && rm -rf "${ROOT:?}"; }
trap stop EXIT

start a 19751 19761
start b 19752 19762 -connect=127.0.0.1:19751
for i in $(seq 1 30); do [ "$(cli a getconnectioncount)" -ge 1 ] && break; sleep 1; done
echo "peers on node A: $(cli a getconnectioncount)"
echo "genesis: $(cli a getblockhash 0)"

cli a createwallet miner >/dev/null
cli b createwallet friend >/dev/null
MINER=$(cli a -rpcwallet=miner getnewaddress)
FRIEND=$(cli b -rpcwallet=friend getnewaddress)
echo "miner address:  $MINER"
echo "friend address: $FRIEND"

echo "mining 110 blocks on node A (CPU, Shbeeb testnet difficulty)..."
time cli a generatetoaddress 110 "$MINER" 1000000000 >/dev/null
REWARD=$(cli a getblock "$(cli a getblockhash 1)" 2 | python3 -c 'import json,sys; print(json.load(sys.stdin)["tx"][0]["vout"][0]["value"])')
echo "block 1 reward: $REWARD SHBC"
echo "miner balance (only 10 blocks matured): $(cli a -rpcwallet=miner getbalance) SHBC"

TXID=$(cli a -rpcwallet=miner sendtoaddress "$FRIEND" 5)
echo "sent 5 SHBC to friend: $TXID"
cli a generatetoaddress 1 "$MINER" 1000000000 >/dev/null
for i in $(seq 1 30); do [ "$(cli b getblockcount)" = "$(cli a getblockcount)" ] && break; sleep 1; done
echo "heights: A=$(cli a getblockcount) B=$(cli b getblockcount)"
echo "tips match: $([ "$(cli a getbestblockhash)" = "$(cli b getbestblockhash)" ] && echo yes || echo NO)"
echo "friend balance: $(cli b -rpcwallet=friend getbalance) SHBC"
cli a getmininginfo | python3 -c 'import json,sys; d=json.load(sys.stdin); print("difficulty:", d["difficulty"], "| chain:", d["chain"])'
