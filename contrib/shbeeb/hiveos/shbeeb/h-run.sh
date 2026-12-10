#!/usr/bin/env bash
# Starts one Shbeeb miner per graphics card. HiveOS restarts this script if it exits.
cd "$(dirname "$0")"
DIR=$PWD
. h-manifest.conf
[[ -f "$CUSTOM_CONFIG_FILENAME" ]] || { echo "No config: apply the flight sheet first"; exit 1; }
. "$CUSTOM_CONFIG_FILENAME"
mkdir -p "$(dirname "$CUSTOM_LOG_BASENAME")"
STATS_DIR=/run/shbeeb; rm -rf "$STATS_DIR"; mkdir -p "$STATS_DIR"
exec > >(tee -a "${CUSTOM_LOG_BASENAME}.log") 2>&1

# Python environment (first start only: downloads numpy and pyopencl, about 1 minute)
PY="$DIR/venv/bin/python"
if ! "$PY" -c "import numpy, pyopencl" 2>/dev/null; then
  echo "shbeeb: setting up Python (first start only)..."
  command -v python3 >/dev/null || apt-get install -y python3
  if ! python3 -m venv "$DIR/venv" 2>/dev/null; then
    apt-get update -q && apt-get install -y -q python3-venv && python3 -m venv "$DIR/venv" || exit 1
  fi
  "$DIR/venv/bin/pip" install -q --upgrade pip
  "$DIR/venv/bin/pip" install -q numpy pyopencl || { echo "shbeeb: pip install failed"; sleep 30; exit 1; }
  [[ "$SHB_EXTRA" == *"--device cuda"* ]] && { "$DIR/venv/bin/pip" install -q cupy-cuda12x || echo "shbeeb: cupy install failed; use OpenCL instead"; }
fi

# Which cards: --gpus 0,2 in the extra config, else every GPU OpenCL can see
EXTRA=$SHB_EXTRA; GPUS=""
if [[ "$EXTRA" =~ --gpus[=\ ]+([0-9,]+) ]]; then GPUS=${BASH_REMATCH[1]//,/ }; EXTRA=${EXTRA/${BASH_REMATCH[0]}/}; fi
if [[ -z "$GPUS" ]]; then
  if [[ "$EXTRA" == *"--device cuda"* ]]; then
    n=$("$PY" -c "import cupy; print(cupy.cuda.runtime.getDeviceCount())" 2>/dev/null)
  else
    n=$("$PY" -c "
import pyopencl as cl
print(sum(len(p.get_devices(device_type=cl.device_type.GPU)) for p in cl.get_platforms()))" 2>/dev/null)
  fi
  [[ -z "$n" || "$n" -lt 1 ]] && n=1
  GPUS=$(seq 0 $((n - 1)))
fi
[[ "$EXTRA" == *"--device"* ]] || EXTRA="--device opencl $EXTRA"   # never fall back to the slow PyTorch path
echo "shbeeb: mining to $SHB_ADDRESS via $SHB_POOL ($SHB_MODE mode) on GPUs: $GPUS"

pids=()
cleanup() { kill "${pids[@]}" 2>/dev/null; wait; }
trap 'cleanup; exit 0' TERM INT
for g in $GPUS; do
  # shellcheck disable=SC2086  (EXTRA holds several options on purpose)
  "$PY" -u "$DIR/gpu_miner.py" --address "$SHB_ADDRESS" --pool "$SHB_POOL" --mode "$SHB_MODE" \
      --worker "${SHB_WORKER}g$g" --gpu "$g" --stats-file "$STATS_DIR/gpu$g.json" --report-every 15 \
      $EXTRA 2>&1 | sed -u "s/^/[GPU$g] /" &
  pids+=($!)
done
wait -n   # if any card's miner stops, stop them all so HiveOS restarts cleanly
echo "shbeeb: a miner exited; restarting"
cleanup
exit 1
