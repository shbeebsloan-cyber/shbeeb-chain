#!/bin/bash
# Shbeeb Chain one-step installer for macOS (Apple Silicon or Intel builds).
# Installs the node as a login service and the GPU miner, creates a wallet, prints how to mine.
#   ./install-mac.sh                       join the Shbeeb main network
#   ./install-mac.sh --peer 1.2.3.4:9733   also connect to this node (repeatable)
#   ./install-mac.sh --testnet             the test network instead
#   ./install-mac.sh --uninstall           stop and remove the service (keeps your wallet and data)
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
HOME_DIR="$HOME/shbeeb-node"
DATA="$HOME/Library/Application Support/Shbeeb"
LABEL=com.shbeeb.chain-node
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
NET=main; PEERS=()
while [ $# -gt 0 ]; do
  case "$1" in
    --peer) PEERS+=("$2"); shift 2 ;;
    --mainnet) NET=main; shift ;;
    --testnet|--testnet4) NET=testnet4; shift ;;
    --uninstall) launchctl bootout "gui/$(id -u)" "$PLIST" 2>/dev/null || true; rm -f "$PLIST"
                 echo "Node service removed. Wallets and blocks are still in $DATA"; exit 0 ;;
    *) echo "unknown option $1"; exit 1 ;;
  esac
done
NETFLAG=$([ $NET = main ] && echo "" || echo "-testnet4")

echo "==> Installing to $HOME_DIR"
mkdir -p "$HOME_DIR/bin" "$HOME_DIR/miner" "$HOME_DIR/trainer" "$HOME_DIR/logs" "$DATA" "$HOME/Library/LaunchAgents"
launchctl bootout "gui/$(id -u)" "$PLIST" 2>/dev/null && sleep 3 || true
cp "$HERE/bin/shbeebd" "$HERE/bin/shbeeb-cli" "$HOME_DIR/bin/"
cp "$HERE"/miner/* "$HOME_DIR/miner/"
[ -d "$HERE/trainer" ] && cp "$HERE"/trainer/* "$HOME_DIR/trainer/"
xattr -dr com.apple.quarantine "$HOME_DIR" 2>/dev/null || true   # downloaded zips are quarantined

CONF="$DATA/shbeeb.conf"
if [ ! -f "$CONF" ]; then
  { [ $NET = testnet4 ] && echo "testnet4=1"; echo "server=1"; echo "[$NET]"; echo "listen=1"; } > "$CONF"
  echo "==> Wrote $CONF"
fi
for p in "${PEERS[@]+"${PEERS[@]}"}"; do
  grep -qx "addnode=$p" "$CONF" || echo "addnode=$p" >> "$CONF"
done

cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>$HOME_DIR/bin/shbeebd</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ProcessType</key><string>Background</string>
  <key>StandardOutPath</key><string>$HOME_DIR/logs/node.out</string>
  <key>StandardErrorPath</key><string>$HOME_DIR/logs/node.err</string>
</dict></plist>
PL
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "==> Node started (starts again at every login)"

CLI="$HOME_DIR/bin/shbeeb-cli $NETFLAG"
for i in $(seq 1 60); do $CLI getblockcount >/dev/null 2>&1 && break; sleep 1; done
# Use a loaded wallet, else load the first existing one, else create "main". Retry while the node finishes starting.
ADDR=""
for i in $(seq 1 30); do
  if ! $CLI listwallets 2>/dev/null | grep -q '"'; then
    W=$($CLI listwalletdir 2>/dev/null | python3 -c 'import json,sys; w=json.load(sys.stdin)["wallets"]; print(w[0]["name"] if w else "")' 2>/dev/null || true)
    # load_on_startup: the node reopens the wallet by itself after restarts
    if [ -n "$W" ]; then $CLI -named loadwallet filename="$W" load_on_startup=true >/dev/null 2>&1 || true
    else $CLI -named createwallet wallet_name=main load_on_startup=true >/dev/null 2>&1 || true; fi
  fi
  ADDR=$($CLI getnewaddress "mining" 2>/dev/null) && break
  sleep 1
done
PY=$(command -v python3 || true)
echo
echo "Node: $($CLI getblockcount) blocks, $($CLI getconnectioncount) peers"
echo "Your mining address: $ADDR"
echo
echo "To mine on this Mac's GPU:"
echo "  ${PY:-python3} -m pip install -c $HOME_DIR/miner/constraints.txt numpy pyopencl"
echo "  ${PY:-python3} $HOME_DIR/miner/gpu_miner.py ${NETFLAG:+--testnet4 }--address $ADDR"
echo
echo "To earn SHBC by training the network's AI model (needs about 11 SHBC: a 10 SHBC deposit you get back after good rounds, a 0.001 ticket and fees):"
echo "  ${PY:-python3} -m pip install -c $HOME_DIR/miner/constraints.txt numpy torch"
echo "  ${PY:-python3} $HOME_DIR/trainer/shbeeb_trainer.py ${NETFLAG:+--testnet4}"
echo "Check your balance:  $CLI getbalance"
