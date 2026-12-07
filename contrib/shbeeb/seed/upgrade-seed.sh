#!/bin/bash
# Upgrades the seed box from this Mac: node binaries (Linux build in ~/shbeeb-node/linux-out), the front
# (status page, explorer, model downloads from the node's shared files), the download packages in dist/, and turns on the transaction
# index for the main-network node (the explorer uses it). Usage: contrib/shbeeb/seed/upgrade-seed.sh [user@host]
set -euo pipefail
HOST=${1:-ubuntu@SEED_HOST}
ROOT=$(cd "$(dirname "$0")/../../.." && pwd)
scp -q ~/shbeeb-node/linux-out/shbeebd ~/shbeeb-node/linux-out/shbeeb-cli "$ROOT/contrib/shbeeb/seed/shbeeb-front.py" \
  "$ROOT"/contrib/shbeeb/training/corpus-v1.txt "$ROOT"/contrib/shbeeb/training/corpus-ft-v1.txt \
  "$ROOT"/dist/shbeeb-mainnet-*.zip "$HOST:/tmp/"
ssh "$HOST" 'set -e
C=~/.shbeeb/shbeeb.conf
grep -q "^txindex=1" $C || sed -i "s/^\[main\]$/[main]\ntxindex=1/" $C
sudo systemctl stop shbeebd shbeebd-main
cp /tmp/shbeebd /tmp/shbeeb-cli ~/shbeeb-node/bin/
sudo systemctl start shbeebd shbeebd-main
cp ~/shbeeb-node/front/shbeeb-front.py ~/shbeeb-node/front/shbeeb-front.py.bak
cp /tmp/shbeeb-front.py ~/shbeeb-node/front/
mv /tmp/shbeeb-mainnet-*.zip ~/shbeeb-downloads/
B="$HOME/shbeeb-node/bin/shbeeb-cli -datadir=$HOME/.shbeeb"
for i in $(seq 1 90); do $B getblockcount >/dev/null 2>&1 && $B -testnet4 getblockcount >/dev/null 2>&1 && break; sleep 2; done
for net in "" -testnet4; do for f in corpus-v1.txt corpus-ft-v1.txt; do   # this node also brings the training text
  $B $net importtrainingfile /tmp/$f >/dev/null; done; done
sudo systemctl restart shbeeb-front
echo "main $($B getblockcount) (rules v$($B gettraininginfo | grep -o "\"version\": [0-9]" | grep -o "[0-9]$")), testnet $($B -testnet4 getblockcount)"
$B getindexinfo'
