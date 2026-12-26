#!/bin/bash
# Shbeeb GPU rental: rent out this computer's GPU (and CPU) on shbeebcoin.com/gpu-rental. Mac or Linux.
#   curl -fsSL https://shbeebcoin.com/rig/setup.sh | bash
# Installs the miner and the rig dashboard into ~/shbeeb-rig (a private Python environment; nothing system-wide
# except, on Linux, Python's venv package if it's missing), then starts the dashboard. Run it again to update.
set -euo pipefail
SITE=${SHBEEB_SITE:-https://shbeebcoin.com}
DIR="$HOME/shbeeb-rig"
ok_python() { "$1" -c 'import sys; sys.exit(sys.version_info < (3, 10))' >/dev/null 2>&1; }   # the add-ons need 3.10 or newer
PY=""
for p in python3 python3.13 python3.12 python3.11 python3.10 python3.14; do
  if command -v "$p" >/dev/null && ok_python "$(command -v "$p")"; then PY=$(command -v "$p"); break; fi
done
[ -n "$PY" ] || { echo "Python 3.10 or newer is needed: install it (python.org, or your package manager) and run this again."; exit 1; }
if [ -x "$DIR/venv/bin/python" ] && ! ok_python "$DIR/venv/bin/python"; then rm -rf "$DIR/venv"; fi   # made with an older one
mkdir -p "$DIR"
echo "==> Downloading the miner and the rig dashboard to $DIR"
for f in constraints.txt shbeeb_rig.py gpu_miner.py shbeebhash.py shbeebhash.cl; do
  curl -fsSL "$SITE/rig/$f" -o "$DIR/$f.new" && mv "$DIR/$f.new" "$DIR/$f"
done
if [ ! -x "$DIR/venv/bin/python" ]; then
  echo "==> Making a private Python environment"
  if ! "$PY" -m venv "$DIR/venv" >/dev/null 2>&1; then
    rm -rf "$DIR/venv"
    # Root (common on rented GPU boxes) has no sudo and needs none; everyone else goes through sudo.
    if [ "$(id -u)" -eq 0 ]; then SUDO=""; elif command -v sudo >/dev/null; then SUDO="sudo"; else SUDO="none"; fi
    PYV=$("$PY" -c 'import sys; print(f"{sys.version_info[0]}.{sys.version_info[1]}")')
    if command -v apt-get >/dev/null && [ "$SUDO" != none ]; then
      echo "   (installing Python's venv package)"
      export DEBIAN_FRONTEND=noninteractive
      $SUDO apt-get update -qq >/dev/null 2>&1 || true
      $SUDO apt-get install -y -qq "python$PYV-venv" >/dev/null 2>&1 \
        || $SUDO apt-get install -y -qq python3-venv >/dev/null 2>&1 || true
    fi
    "$PY" -m venv "$DIR/venv" >/dev/null 2>&1 || {
      rm -rf "$DIR/venv"
      echo "Python's venv module is missing; install python$PYV-venv (or python3-venv) and run this again."; exit 1; }
  fi
fi
V="$DIR/venv/bin/python"
echo "==> Installing the GPU libraries (a few minutes the first time)"
PINS="$DIR/constraints.txt"   # the add-on versions this miner is tested with
"$V" -m pip install -q -c "$PINS" --upgrade pip
"$V" -m pip install -q -c "$PINS" numpy
if command -v nvidia-smi >/dev/null && nvidia-smi -L >/dev/null 2>&1; then
  # [ctk] brings the CUDA headers and compiler as pip wheels: rented boxes often have the driver but no CUDA toolkit.
  "$V" -m pip install -q -c "$PINS" "cupy-cuda12x[ctk]" || "$V" -m pip install -q -c "$PINS" cupy-cuda12x || true
  if ! "$V" -c 'import cupy as cp; cp.RawModule(code="extern \"C\" __global__ void k(){}").get_function("k")' >/dev/null 2>&1; then
    echo "   (CUDA can't compile here; using OpenCL instead)"
    "$V" -m pip install -q -c "$PINS" pyopencl || true
  fi
elif [ "$(uname)" = Darwin ]; then
  "$V" -m pip install -q -c "$PINS" torch || true                     # Apple GPUs (Metal)
else
  "$V" -m pip install -q -c "$PINS" pyopencl || true                  # AMD / Intel GPUs
fi
echo "==> Checking the GPU (a short self-test)"
( cd "$DIR" && "$V" gpu_miner.py --bench 5 2>&1 | tail -2 ) || echo "   (no GPU found: the CPU can still be rented)"
cat > "$DIR/start.sh" <<S
#!/bin/bash
exec "$V" "$DIR/shbeeb_rig.py" "\$@"
S
chmod +x "$DIR/start.sh"
echo "==> Done. Start the dashboard any time with: $DIR/start.sh"
exec "$V" "$DIR/shbeeb_rig.py" < /dev/tty
