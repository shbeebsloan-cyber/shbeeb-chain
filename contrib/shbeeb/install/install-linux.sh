#!/bin/bash
# Shbeeb Chain one-step installer for Linux x86_64 (systemd). Runs the node as a system service under your user.
#   ./install-linux.sh                       join the Shbeeb main network
#   ./install-linux.sh --peer HOST:9733      also connect to this node (repeatable)
#   ./install-linux.sh --testnet             the test network instead
#   ./install-linux.sh --low-memory          small caches for 1 GB servers (e.g. a seed node)
#   ./install-linux.sh --uninstall           stop and remove the service (keeps your wallet and data)
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
ME=$(id -un); HOME_DIR="$HOME/shbeeb-node"; DATA="$HOME/.shbeeb"
UNIT=/etc/systemd/system/shbeebd.service
NET=main; PEERS=(); LOWMEM=0
while [ $# -gt 0 ]; do
  case "$1" in
    --peer) PEERS+=("$2"); shift 2 ;;
    --mainnet) NET=main; shift ;;
    --testnet|--testnet4) NET=testnet4; shift ;;
    --low-memory) LOWMEM=1; shift ;;
    --uninstall) sudo systemctl disable --now shbeebd 2>/dev/null || true; sudo rm -f "$UNIT"; sudo systemctl daemon-reload
                 echo "Node service removed. Wallets and blocks are still in $DATA"; exit 0 ;;
    *) echo "unknown option $1"; exit 1 ;;
  esac
done
NETFLAG=$([ $NET = main ] && echo "" || echo "-testnet4")

if command -v apt-get >/dev/null && ! ldconfig -p | grep -q libevent_pthreads; then
  echo "==> Installing runtime libraries (libevent, sqlite)"
  sudo apt-get install -y -qq libevent-2.1-7t64 libevent-pthreads-2.1-7t64 libsqlite3-0 >/dev/null 2>&1 \
    || sudo apt-get install -y -qq libevent-2.1-7 libevent-pthreads-2.1-7 libsqlite3-0 >/dev/null
fi

echo "==> Installing to $HOME_DIR"
mkdir -p "$HOME_DIR/bin" "$HOME_DIR/miner" "$HOME_DIR/trainer" "$DATA"
sudo systemctl stop shbeebd 2>/dev/null || true
cp "$HERE/bin/shbeebd" "$HERE/bin/shbeeb-cli" "$HOME_DIR/bin/"; chmod +x "$HOME_DIR"/bin/*
cp "$HERE"/miner/* "$HOME_DIR/miner/"
[ -d "$HERE/trainer" ] && cp "$HERE"/trainer/* "$HOME_DIR/trainer/"

CONF="$DATA/shbeeb.conf"
if [ ! -f "$CONF" ]; then
  { [ $NET = testnet4 ] && echo "testnet4=1"; echo "server=1"
    [ $LOWMEM = 1 ] && printf 'dbcache=32\nmaxmempool=50\nmaxconnections=60\npar=1\nrpcthreads=2\n'
    echo "[$NET]"; echo "listen=1"; } > "$CONF"
  echo "==> Wrote $CONF"
fi
for p in "${PEERS[@]+"${PEERS[@]}"}"; do grep -qx "addnode=$p" "$CONF" || echo "addnode=$p" >> "$CONF"; done

sudo tee "$UNIT" >/dev/null <<U
[Unit]
Description=Shbeeb Chain node
After=network-online.target
Wants=network-online.target

[Service]
User=$ME
ExecStart=$HOME_DIR/bin/shbeebd -datadir=$DATA
ExecStop=$HOME_DIR/bin/shbeeb-cli -datadir=$DATA $NETFLAG stop
Restart=on-failure
RestartSec=15
TimeoutStopSec=120
Nice=10
$([ $LOWMEM = 1 ] && echo "MemoryHigh=350M")

[Install]
WantedBy=multi-user.target
U
sudo systemctl daemon-reload && sudo systemctl enable --now shbeebd >/dev/null 2>&1
echo "==> Node started (starts again at boot)"

CLI="$HOME_DIR/bin/shbeeb-cli -datadir=$DATA $NETFLAG"
for i in $(seq 1 60); do $CLI getblockcount >/dev/null 2>&1 && break; sleep 1; done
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
echo
echo "Node: $($CLI getblockcount) blocks, $($CLI getconnectioncount) peers"
echo "Your mining address: $ADDR"
echo
echo "To mine on your GPU:"
echo "  NVIDIA:     python3 -m pip install -c $HOME_DIR/miner/constraints.txt numpy cupy-cuda12x"
echo "  AMD/Intel:  python3 -m pip install -c $HOME_DIR/miner/constraints.txt numpy pyopencl"
echo "  python3 $HOME_DIR/miner/gpu_miner.py ${NETFLAG:+--testnet4 }--datadir $DATA --address $ADDR"
echo
echo "To earn SHBC by training the network's AI model (needs about 11 SHBC: a 10 SHBC deposit you get back after good rounds, a 0.001 ticket and fees):"
echo "  python3 -m pip install -c $HOME_DIR/miner/constraints.txt numpy        (plus torch for NVIDIA)"
echo "  python3 $HOME_DIR/trainer/shbeeb_trainer.py ${NETFLAG:+--testnet4 }--datadir $DATA"
echo "Check your balance:  $CLI getbalance"
