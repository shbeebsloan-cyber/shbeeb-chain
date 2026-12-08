#!/bin/bash
# Upgrades the seed box from this Mac: node binaries (Linux build in ~/shbeeb-node/linux-out), the front
# (status page, explorer, model downloads from the node's shared files), the download packages in dist/, and turns on the
# transaction and address indexes for the main-network node (the explorer uses them) and its daily upload cap for
# training files (Lightsail includes 2 TB a month). Usage: contrib/shbeeb/seed/upgrade-seed.sh [user@host] (default: $SHBEEB_SEED_HOST)
set -euo pipefail
HOST=${1:-${SHBEEB_SEED_HOST:?usage: upgrade-seed.sh user@host, or set SHBEEB_SEED_HOST}}
ROOT=$(cd "$(dirname "$0")/../../.." && pwd)
scp -q ~/shbeeb-node/linux-out/shbeebd ~/shbeeb-node/linux-out/shbeeb-cli "$ROOT/contrib/shbeeb/seed/shbeeb-front.py" \
  "$ROOT"/contrib/shbeeb/training/corpus-v1.txt "$ROOT"/contrib/shbeeb/training/corpus-ft-v1.txt \
  "$ROOT"/contrib/shbeeb/training/corpus-v2.txt "$ROOT"/contrib/shbeeb/training/corpus-v3.txt \
  "$ROOT"/dist/shbeeb-mainnet-*.zip "$HOST:/tmp/"
ssh "$HOST" 'set -e
C=~/.shbeeb/shbeeb.conf
grep -q "^txindex=1" $C || sed -i "s/^\[main\]$/[main]\ntxindex=1/" $C
grep -q "^addressindex=1" $C || sed -i "s/^\[main\]$/[main]\naddressindex=1/" $C
grep -q "^trainingservemb=" $C || sed -i "s/^\[main\]$/[main]\ntrainingservemb=40000/" $C
sudo systemctl stop shbeebd-main      # the test network (shbeebd) is shut down
for f in shbeebd shbeeb-cli; do cp -p ~/shbeeb-node/bin/$f ~/shbeeb-node/bin/$f.prev-ladder; done
cp /tmp/shbeebd /tmp/shbeeb-cli ~/shbeeb-node/bin/
sudo systemctl start shbeebd-main
cp ~/shbeeb-node/front/shbeeb-front.py ~/shbeeb-node/front/shbeeb-front.py.bak
cp /tmp/shbeeb-front.py ~/shbeeb-node/front/
mv /tmp/shbeeb-mainnet-*.zip ~/shbeeb-downloads/
B="$HOME/shbeeb-node/bin/shbeeb-cli -datadir=$HOME/.shbeeb"
for i in $(seq 1 90); do $B getblockcount >/dev/null 2>&1 && break; sleep 2; done
for f in corpus-v1.txt corpus-ft-v1.txt corpus-v2.txt corpus-v3.txt; do   # this node also brings the training text
  $B importtrainingfile /tmp/$f >/dev/null; rm -f /tmp/$f; done
sudo systemctl restart shbeeb-front
echo "main $($B getblockcount) (rules v$($B gettraininginfo | grep -o "\"version\": [0-9]" | grep -o "[0-9]$"))"
$B getindexinfo'
