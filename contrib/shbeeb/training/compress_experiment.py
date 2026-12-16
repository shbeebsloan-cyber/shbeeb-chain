#!/usr/bin/env python3
"""Off-chain experiment for part B of DELTA-AND-EXPERTS.md: do compressed updates still learn as well?

Part B would make each commit's final model base + Q(result - base), where Q rounds every tensor's change to a
multiple of a power of two 2^k (k the smallest that fits the tensor's largest change in BITS bits, signed), with
deterministic stochastic rounding (so it stays unbiased and checkable by replay). That makes a final's delta about
BITS bits a weight before compression instead of ~16-32.

This runs the real training rules side by side from the same fresh model with the same trainer seeds: exact (today's
rule: the next model is the average of the trainers' finals) and compressed at each BITS in --bits, for --rounds
rounds of --trainers trainers, and prints the held-out score after every round (higher is better) plus the size of
one final's delta (lossless part A record for exact, the packed rounded delta for compressed).

The gate (DELTA-AND-EXPERTS.md): ship part B only if the compressed run's held-out score stays within 2% of the
exact run's. Reported two ways: the final score, and the score gained since the fresh model (stricter).

    python3 compress_experiment.py [--arch tok-t2] [--phase 8] [--rounds 20] [--trainers 4] [--bits 4,8]
                                   [--steps N] [--device auto] [--out compress_results.json]
"""
import argparse
import hashlib
import json
import time
import zlib

import numpy as np

import protocol as P
import ptrain


def backend(name):
    if name == "cpu":
        return ptrain.CPU()
    if name != "auto":
        return ptrain.Torch(name)
    return ptrain.gpu_backend() or ptrain.CPU()


def quantize(base, result, bits, seed):
    """base + Q(result - base), per tensor (in place on result.m). Returns the packed size of the rounded delta."""
    lim = 127 << ptrain.MASTER
    qmax = (1 << (bits - 1)) - 1
    packed = 0
    for name in sorted(result.m):
        d = result.m[name].astype(np.int64) - base.m[name].astype(np.int64)
        top = int(np.abs(d).max())
        k = 0
        while (top >> k) > qmax:
            k += 1
        if k:
            # deterministic stochastic rounding: add u in [0, 2^k) then floor-shift (unbiased on average)
            h = int.from_bytes(hashlib.sha256(f"{seed}:{name}".encode()).digest()[:8], "little")
            u = ptrain.splitmix(h, d.size).reshape(d.shape) % np.uint64(1 << k)
            q = (d + u.astype(np.int64)) >> k
            q = np.clip(q, -qmax - 1, qmax)
        else:
            q = d
        result.m[name] = np.clip(base.m[name].astype(np.int64) + (q << k), -lim, lim).astype(result.m[name].dtype)
        packed += len(zlib.compress((q + (1 << (bits - 1))).astype(np.uint8 if bits <= 8 else np.uint16).tobytes(), 6))
    return packed


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--arch", default="tok-t2")
    ap.add_argument("--phase", type=int, default=8, help="schedule phase whose data to train on (8: tok-t2)")
    ap.add_argument("--rounds", type=int, default=20)
    ap.add_argument("--trainers", type=int, default=4)
    ap.add_argument("--bits", default="4,8")
    ap.add_argument("--steps", type=int, help="steps per commit (default: the chain's, e.g. 60 for tok-t2)")
    ap.add_argument("--batches", type=int, default=16, help="held-out batches per score")
    ap.add_argument("--device", default="auto")
    ap.add_argument("--out", default="compress_results.json")
    a = ap.parse_args()
    p = P.PARAMS["main"]
    steps = a.steps or P.slice_len(a.phase, p) * (p["STEPS"] // p["SLICE"])
    be = backend(a.device)
    train, held, lr = ptrain.phase_data(a.phase)
    fresh = ptrain.Model(P.MODEL_SEEDS[a.arch], a.arch)
    nweights = sum(v.size for v in fresh.m.values())
    print(f"{a.arch}: {nweights:,} weights, {steps} steps a commit, {a.trainers} trainers, {a.rounds} rounds, on {be.name}",
          flush=True)
    start = ptrain.score(fresh, be, held, "compress-experiment:heldout", a.batches)
    variants = ["exact"] + [f"q{b}" for b in a.bits.split(",") if b]
    res = {"arch": a.arch, "steps": steps, "trainers": a.trainers, "start": start, "curves": {}, "delta_bytes": {}}
    t0 = time.time()
    for v in variants:
        bits = None if v == "exact" else int(v[1:])
        base, curve, sizes = fresh.copy(), [start], []
        for r in range(a.rounds):
            finals = []
            for i in range(a.trainers):
                m = base.copy()
                seed = f"compress-experiment:r{r}:t{i}"
                ptrain.train(m, be, train, seed, 0, steps, lr_extra=lr)
                if bits is None:
                    if i == 0:
                        sizes.append(len(ptrain.delta_record(base, m)))
                else:
                    n = quantize(base, m, bits, seed + ":q")
                    if i == 0:
                        sizes.append(n)
                finals.append(m)
            base = ptrain.merge(iter(finals), len(finals))
            curve.append(ptrain.score(base, be, held, "compress-experiment:heldout", a.batches))
            print(f"  {v:5s} round {r + 1:2d}: score {curve[-1]:,}  (one final's delta {sizes[-1] / 1e6:.1f} MB)  "
                  f"[{time.time() - t0:.0f}s]", flush=True)
        res["curves"][v], res["delta_bytes"][v] = curve, sizes
        json.dump(res, open(a.out, "w"), indent=1)
    ex = res["curves"]["exact"]
    full = ptrain.checkpoint_size(a.arch)
    print(f"\ncheckpoint {full / 1e6:.0f} MB; start score {start:,}; exact final {ex[-1]:,}")
    for v in variants[1:]:
        c = res["curves"][v]
        final_pct = 100 * (c[-1] - ex[-1]) / ex[-1]
        gain_pct = 100 * (c[-1] - start) / max(ex[-1] - start, 1) - 100
        size = np.median(res["delta_bytes"][v]) / 1e6
        ok = abs(final_pct) <= 2 or c[-1] >= ex[-1]
        print(f"{v}: final {c[-1]:,} ({final_pct:+.2f}% vs exact), gain vs exact {gain_pct:+.1f}%, delta ~{size:.1f} MB "
              f"(exact lossless ~{np.median(res['delta_bytes']['exact']) / 1e6:.1f} MB) -> {'PASSES' if ok else 'FAILS'} the 2% gate")


if __name__ == "__main__":
    main()
