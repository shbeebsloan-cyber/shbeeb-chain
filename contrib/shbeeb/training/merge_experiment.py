#!/usr/bin/env python3
"""Off-chain experiment: does merging trainers' work beat "best copy wins"?

Today a round's next shared model is the single best accepted commit; everyone else's training is discarded.
The alternative (DESIGN.md "Merging"): the next model is the exact integer average of every accepted commit's
master weights. This runs both rules on the real byte-v1 model and corpus with 1, 2, 4 and 8 honest trainers per
round and prints held-out bits/byte after each round (lower is better).

    python3 merge_experiment.py [--rounds 12] [--steps 600] [--trainers 1,2,4,8] [--jobs 6] [--out results.json]
"""
import argparse
import json
import os
import time
from multiprocessing import Pool

os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("VECLIB_MAXIMUM_THREADS", "1")

import numpy as np  # noqa: E402

import ptrain       # noqa: E402

PHASE = 0
_DATA = None


def data():
    global _DATA
    if _DATA is None:
        _DATA = ptrain.phase_data(PHASE)
    return _DATA


def bits_per_byte(m, batches=16):
    _, held, _ = data()
    ctx = ptrain.ARCHS[m.arch]["CTX"]
    total = 0.0
    for n in range(batches):
        c, t = ptrain.batch(held, "merge-experiment-eval", n, ctx)
        p = ptrain._softmax(ptrain._forward(m, ptrain.CPU(), c)[1])[np.arange(ptrain.BATCH), t]
        total += float(np.sum(-np.log2(np.maximum(p, 1) / (1 << 15))))
    return total / (batches * ptrain.BATCH)


def train_one(job):
    """One trainer's round: (weights, score) after `steps` steps from base with its own seed."""
    weights, arch, seed, steps = job
    m = ptrain.Model.__new__(ptrain.Model)
    m.arch, m.m = arch, {k: v.copy() for k, v in weights.items()}
    train, held, lr = data()
    ptrain.train(m, ptrain.CPU(), train, seed, 0, steps, lr_extra=lr)
    return m.m, ptrain.score(m, ptrain.CPU(), held, seed + ":score", 4)


def merge(models):
    """Exact, order-independent integer average of master weights (floor division)."""
    return {k: sum(w[k] for w in models) // len(models) for k in models[0]}


def outer_step(base, avg, outer):
    """base + outer * (avg - base) in exact integers (outer is a whole number), kept in the master-weight range."""
    lim = 127 << ptrain.MASTER
    return {k: np.clip(base[k] + outer * (avg[k] - base[k]), -lim, lim) for k in base}


def run(pool, n, rule, rounds, steps, outer=1):
    base = ptrain.Model("shbeeb-model-v1", "byte-v1")
    curve = [bits_per_byte(base)]
    for r in range(rounds):
        jobs = [(base.m, base.arch, f"round{r}:trainer{i}", steps) for i in range(n)]
        out = pool.map(train_one, jobs)
        if rule == "best":
            best = max(range(n), key=lambda i: out[i][1])     # same tie rule spirit: first wins
            base.m = out[best][0]
        else:
            base.m = outer_step(base.m, merge([w for w, _ in out]), outer)
        curve.append(bits_per_byte(base))
        print(f"  {rule:5s} n={n} round {r + 1:2d}: {curve[-1]:.3f} bits/byte", flush=True)
    return curve


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rounds", type=int, default=12)
    ap.add_argument("--steps", type=int, default=600)
    ap.add_argument("--trainers", default="1,2,4,8")
    ap.add_argument("--jobs", type=int, default=6)
    ap.add_argument("--out", default="merge_results.json")
    ap.add_argument("--outer", default="1", help="comma list of outer step sizes to try for merge (1 = plain average)")
    ap.add_argument("--skip-best", action="store_true")
    a = ap.parse_args()
    ns = [int(x) for x in a.trainers.split(",")]
    res, t0 = {}, time.time()
    with Pool(a.jobs) as pool:
        for n in ns:
            runs = [("best", 1)] if n == 1 else [("best", 1)] + [("merge", int(o)) for o in a.outer.split(",")]
            for rule, o in runs:
                if a.skip_best and rule == "best":
                    continue
                res[f"{rule}-{n}" + (f"-x{o}" if o != 1 else "")] = run(pool, n, rule, a.rounds, a.steps, o)
                json.dump({"steps": a.steps, "rounds": a.rounds, "curves": res}, open(a.out, "w"), indent=1)
    print(f"done in {time.time() - t0:.0f}s")
    print("final bits/byte:", {k: round(v[-1], 3) for k, v in res.items()})


if __name__ == "__main__":
    main()
