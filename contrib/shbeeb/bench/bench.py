#!/usr/bin/env python3
"""ShbeebHash speed test with the standard miner's CUDA engine: self-test, then 60 s of hashing.
Prints one JSON line: card, guesses/s, average board power (nvidia-smi). Usage: python3 bench.py [seconds] [batch]"""
import json, os, subprocess, sys, threading, time
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import gpu_miner as g

secs = float(sys.argv[1]) if len(sys.argv) > 1 else 60
batch = int(sys.argv[2]) if len(sys.argv) > 2 else 16384
h = g.CudaHasher(batch, 0)
g.opencl_self_test(h)
watts, stop = [], threading.Event()
def power():
    while not stop.is_set():
        try:
            out = subprocess.run(["nvidia-smi", "--query-gpu=power.draw", "--format=csv,noheader,nounits", "-i", "0"],
                                 capture_output=True, text=True, timeout=5).stdout.strip()
            watts.append(float(out.splitlines()[0]))
        except Exception:
            pass
        stop.wait(1)
prefix = os.urandom(76)
h.set_template(prefix)
for s in range(0, batch * 3, batch):            # warm-up
    h.search(prefix, s, batch, 0)
threading.Thread(target=power, daemon=True).start()
n, start, t0 = 0, batch * 3, time.time()
while time.time() - t0 < secs:
    h.search(prefix, start, batch, 0)
    n += batch; start += batch
dt = time.time() - t0
stop.set()
w = watts[len(watts) // 4:] or watts          # skip ramp-up
print(json.dumps({"card": h.name, "guesses_per_s": round(n / dt), "watts": round(sum(w) / len(w), 1) if w else None,
                  "batch": batch, "seconds": round(dt, 1)}), flush=True)
