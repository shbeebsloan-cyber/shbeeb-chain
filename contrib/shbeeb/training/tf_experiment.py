#!/usr/bin/env python3
"""Does a transformer config learn? Trains on the tok-t1 phase's text and prints loss and held-out bits per byte.

  tf_experiment.py [--arch tok-t1] [--set D=256 L=4 LRB=3 ...] [--steps 1200] [--gpu]
"""
import argparse
import time

import numpy as np

import ptrain

ap = argparse.ArgumentParser()
ap.add_argument("--arch", default="tok-t1")
ap.add_argument("--set", nargs="*", default=[])
ap.add_argument("--steps", type=int, default=1200)
ap.add_argument("--every", type=int, default=200)
ap.add_argument("--gpu", action="store_true")
a = ap.parse_args()
arch = dict(ptrain.ARCHS[a.arch])
for kv in a.set:
    k, v = kv.split("=")
    arch[k] = int(v)
ptrain.ARCHS["exp"] = arch
backend = (ptrain.gpu_backend() if a.gpu else None) or ptrain.CPU()
train, held, _ = ptrain.phase_data(7)
bytes_per_tok = 42185609 / 15996023
m = ptrain.Model("tf-experiment", "exp")
print(f"{a.set} {sum(v.size for v in m.m.values()):,} weights on {backend.name}", flush=True)
t, losses = time.time(), []
for n in range(a.steps):
    losses.append(ptrain.step(m, backend, train, "tf-experiment", n))
    if (n + 1) % a.every == 0:
        sc = ptrain.score(m, backend, held, "tf-experiment:held", 4)
        npos = 4 * arch["B"] * arch["CTX"]
        print(f"step {n + 1:5d} loss {np.mean(losses[-a.every:]):.3f} bits/tok "
              f"({np.mean(losses[-a.every:]) / bytes_per_tok:.3f} bits/byte)  held score {sc} "
              f"(mean p {sc / npos / 32768:.4f})  {(n + 1) / (time.time() - t):.2f} steps/s", flush=True)
