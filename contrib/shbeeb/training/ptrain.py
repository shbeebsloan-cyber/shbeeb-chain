#!/usr/bin/env python3
"""Shbeeb proof-of-training core: exact, replayable integer training.

Every number in training is an integer. The big matrix multiplies run on any GPU in float32, which is exact here
because every partial sum stays below 2^24 (same trick as ShbeebHash); everything else is integer math. So the
same seed and data give bit-identical weights on NVIDIA, AMD, Apple or CPU, and anyone can check a trainer's
work by replaying a random slice of it and comparing fingerprints.

Model (small, for the protocol; the real model swaps in): next-byte prediction from the previous 8 bytes.
  bytes -> embedding E[256,64] -> x[512] -> h = relu(x W1 >> S1) [512] -> logits = h W2 [256]
Weights live as int32 "master" values (scale 2^8); the int8 copy used in the math is clamp(master >> 8).

  ptrain.py demo                       train, show loss falling, check CPU vs GPU give the same fingerprints
"""
import hashlib
import struct
import sys
import time

import numpy as np

CTX, EMB, HID, VOCAB, BATCH = 8, 64, 512, 256, 256
IN = CTX * EMB
S1, S2, S3, S4 = 8, 10, 6, 8          # requantization shifts (forward hidden, logits, backward hidden, input grad)
MASTER = 8                             # master weights carry 8 extra fraction bits
LR_SHIFT = {"W1": 8, "W2": 10, "E": 7}
WD_SHIFT = 0                           # optional weight decay (master -= master >> WD_SHIFT); not needed
EXP_C = 984625593                      # 2^30 * 2^(-1/8), exact integer (see derive_exp_table)
MASK64 = (1 << 64) - 1


def derive_exp_table():
    """EXP[k] = 2^24 * 2^(-k/8) for k = 0..255, by repeated integer multiplication (no floating point)."""
    t = [1 << 24]
    for _ in range(255):
        t.append((t[-1] * EXP_C + (1 << 29)) >> 30)
    return np.array(t, dtype=np.int64)


EXP = derive_exp_table()


def splitmix(seed, n):
    """n pseudo-random uint64 from seed (SplitMix64, counter mode, same as ShbeebHash)."""
    i = np.arange(1, n + 1, dtype=np.uint64)
    with np.errstate(over="ignore"):
        z = np.uint64(seed & MASK64) + i * np.uint64(0x9E3779B97F4A7C15)
        z = (z ^ (z >> np.uint64(30))) * np.uint64(0xBF58476D1CE4E5B9)
        z = (z ^ (z >> np.uint64(27))) * np.uint64(0x94D049BB133111EB)
        return z ^ (z >> np.uint64(31))


def seed_from(*parts):
    return int.from_bytes(hashlib.sha256(b"|".join(str(p).encode() for p in parts)).digest()[:8], "little")


def rshift(x, s):
    """Round-half-up arithmetic shift, integers only."""
    return (x + (1 << (s - 1))) >> s


def clamp8(x):
    return np.clip(x, -127, 127)


class Model:
    def __init__(self, seed):
        def init(name, shape, amp):
            r = splitmix(seed_from(seed, name), int(np.prod(shape)))
            return ((r % np.uint64(2 * amp + 1)).astype(np.int64) - amp).reshape(shape) << MASTER
        self.m = {"E": init("E", (VOCAB, EMB), 63), "W1": init("W1", (IN, HID), 31), "W2": init("W2", (HID, VOCAB), 31)}

    def w(self, name):
        return clamp8(rshift(self.m[name], MASTER))

    def fingerprint(self):
        h = hashlib.sha256()
        for k in sorted(self.m):
            h.update(k.encode())
            h.update(self.m[k].astype("<i4").tobytes())
        return h.hexdigest()

    def copy(self):
        c = Model.__new__(Model)
        c.m = {k: v.copy() for k, v in self.m.items()}
        return c


class CPU:
    name = "CPU (numpy)"

    def mm(self, a, b):
        # float64 BLAS is exact for these sizes too (sums < 2^53); keeps the CPU path fast.
        return (a.astype(np.float64) @ b.astype(np.float64)).astype(np.int64)


class Torch:
    def __init__(self, device):
        import torch
        self.t = torch
        torch.backends.cuda.matmul.allow_tf32 = False      # TF32 would round
        torch.backends.cudnn.allow_tf32 = False
        if device == "dml":
            import torch_directml
            self.dev = torch_directml.device()
        else:
            self.dev = torch.device(device)
        self.name = f"GPU ({device})"

    def mm(self, a, b):
        t = self.t
        r = t.from_numpy(a.astype(np.float32)).to(self.dev) @ t.from_numpy(b.astype(np.float32)).to(self.dev)
        return r.cpu().numpy().astype(np.int64)


def batch(data, seed, step):
    pos = splitmix(seed_from(seed, "batch", step), BATCH) % np.uint64(len(data) - CTX - 1)
    idx = pos.astype(np.int64)[:, None] + np.arange(CTX + 1)
    win = data[idx]
    return win[:, :CTX], win[:, CTX]


def step(model, backend, data, seed, n, lr_extra=0):
    """One exact training step (learning rate divided by 2^lr_extra). Returns the (float, display-only) loss."""
    ctx, target = batch(data, seed, n)
    E, W1, W2 = model.w("E"), model.w("W1"), model.w("W2")
    x = E[ctx].reshape(BATCH, IN)                                   # int8 range
    a1 = backend.mm(x, W1)                                          # |sum| <= 512*127*127 < 2^24
    h = np.clip(rshift(a1, S1), 0, 127)                             # relu + requantize
    z = rshift(backend.mm(h, W2), S2)                               # logits, units of 1/8 bit
    k = np.clip(z.max(axis=1, keepdims=True) - z, 0, 255)
    e = EXP[k]                                                      # 2^24 * 2^(-(max - z)/8)
    p = (e << 15) // e.sum(axis=1, keepdims=True)                   # softmax, 2^15 scale
    g = p.copy()
    g[np.arange(BATCH), target] -= 1 << 15                          # d loss / d logits
    d = clamp8(rshift(g, 8))
    dW2 = backend.mm(h.T, d)                                        # <= 256*127*127
    dh = backend.mm(d, W2.T) * ((h > 0) & (h < 127))               # <= 256*127*127; no grad where clipped
    dhq = clamp8(rshift(dh, S3))
    dW1 = backend.mm(x.T, dhq)
    dx = clamp8(rshift(backend.mm(dhq, W1.T), S4)).reshape(BATCH * CTX, EMB)
    dE = np.zeros_like(model.m["E"])
    np.add.at(dE, ctx.reshape(-1), dx)
    for name, grad in (("W1", dW1), ("W2", dW2), ("E", dE)):
        mw = model.m[name]
        mw = mw - rshift(grad, LR_SHIFT[name] + lr_extra) - (rshift(mw, WD_SHIFT) if WD_SHIFT else 0)
        model.m[name] = np.clip(mw, -(127 << MASTER), 127 << MASTER)
    # display only: cross-entropy in bits from the integer softmax
    pt = p[np.arange(BATCH), target]
    return float(np.mean(-np.log2(np.maximum(pt, 1) / (1 << 15))))


def score(model, backend, data, seed, batches):
    """Exact held-out score: sum of the model's integer probability (2^15 scale) on the right next byte."""
    E, W1, W2 = model.w("E"), model.w("W1"), model.w("W2")
    total = 0
    for n in range(batches):
        ctx, target = batch(data, seed, n)
        h = np.clip(rshift(backend.mm(E[ctx].reshape(BATCH, IN), W1), S1), 0, 127)
        z = rshift(backend.mm(h, W2), S2)
        e = EXP[np.clip(z.max(axis=1, keepdims=True) - z, 0, 255)]
        p = (e << 15) // e.sum(axis=1, keepdims=True)
        total += int(p[np.arange(BATCH), target].sum())
    return total


def split_corpus(data):
    """First 90% for training, last 10% held out for scoring."""
    cut = len(data) * 9 // 10
    return data[:cut], data[cut:]


def to_bytes(model):
    """Canonical checkpoint bytes: SHA256 of them is the model's fingerprint, so nodes can check any copy."""
    return b"".join(k.encode() + model.m[k].astype("<i4").tobytes() for k in sorted(model.m))


def from_bytes(data):
    m = Model.__new__(Model)
    m.m, off = {}, 0
    for k, shape in (("E", (VOCAB, EMB)), ("W1", (IN, HID)), ("W2", (HID, VOCAB))):
        assert data[off:off + len(k)] == k.encode(), "not a checkpoint"
        off += len(k)
        n = int(np.prod(shape)) * 4
        m.m[k] = np.frombuffer(data[off:off + n], dtype="<i4").astype(np.int64).reshape(shape)
        off += n
    assert off == len(data), "not a checkpoint"
    return m


def save(model, path):
    np.savez(path, **{k: v.astype("<i4") for k, v in model.m.items()})


def load(path):
    m = Model.__new__(Model)
    with np.load(path) as z:
        m.m = {k: z[k].astype(np.int64) for k in ("E", "W1", "W2")}
    return m


def train(model, backend, data, seed, start, steps, every=0, log=None, lr_extra=0):
    """Runs steps [start, start+steps). Returns fingerprints after every `every` steps (for commitments)."""
    marks = []
    for n in range(start, start + steps):
        loss = step(model, backend, data, seed, n, lr_extra)
        if log and (n + 1) % log == 0:
            print(f"  step {n + 1:5d}  loss {loss:.3f} bits/byte", flush=True)
        if every and (n + 1) % every == 0:
            marks.append(model.fingerprint())
    return marks


def merkle(leaves):
    level = [bytes.fromhex(x) for x in leaves]
    while len(level) > 1:
        if len(level) % 2:
            level.append(level[-1])
        level = [hashlib.sha256(level[i] + level[i + 1]).digest() for i in range(0, len(level), 2)]
    return level[0].hex()


CORPUS_FILE = "corpus-v1.txt"   # frozen training text (Bitcoin Core docs, MIT); every trainer must have the same bytes
CORPUS_SHA256 = "b425163d74edae663dd0282b42414d552ee04522cc73d82a38b5edeb30307a98"
CORPORA = {   # name -> (file, sha256); frozen: every trainer must have exactly these bytes
    "v1": (CORPUS_FILE, CORPUS_SHA256),
    "ft-v1": ("corpus-ft-v1.txt", "14a159713d8c76d059a1c52b66f963da183cdfea19164b36c55765092143733d"),   # fine-tune text: Shbeeb Chain's own docs (MIT)
}
# The automatic schedule (protocol.STAGES): phase -> (corpus, extra learning-rate shift).
PHASES = [("v1", 0), ("ft-v1", 1)]       # pretrain; then fine-tune at half the learning rate


def load_corpus(name="v1", path=None):
    """The frozen text, from `path` (e.g. where the node keeps it) or next to this file."""
    import os
    fname, sha = CORPORA[name]
    here = os.path.dirname(os.path.abspath(__file__))
    data = open(path or os.path.join(here, fname), "rb").read()
    if hashlib.sha256(data).hexdigest() != sha:
        raise SystemExit(f"{fname} is not the frozen {name} training text (wrong download?)")
    return np.frombuffer(data, dtype=np.uint8).astype(np.int64)


def phase_data(phase, path=None):
    """(train data, held-out data, extra learning-rate shift) for a schedule phase."""
    name, lr_extra = PHASES[phase]
    train, held = split_corpus(load_corpus(name, path))
    return train, held, lr_extra


def gpu_backend():
    try:
        import torch
    except ImportError:
        return None
    if torch.cuda.is_available():
        return Torch("cuda")
    if torch.backends.mps.is_available():
        return Torch("mps")
    try:
        import torch_directml  # noqa: F401  (Windows: AMD/Intel/NVIDIA through DirectML)
        return Torch("dml")
    except ImportError:
        return None


def demo():
    data = load_corpus()
    seed, steps, every = "shbeeb-demo-epoch-0", 1000, 50
    print(f"corpus {len(data):,} bytes; model {sum(v.size for v in Model(seed).m.values()):,} weights")
    cpu = CPU()
    m = Model(seed)
    t = time.time()
    print(f"training {steps} steps on {cpu.name}:")
    marks = train(m, cpu, data, seed, 0, steps, every, log=200)
    print(f"  {steps / (time.time() - t):.1f} steps/s; final fingerprint {marks[-1][:16]}...; "
          f"checkpoint Merkle root {merkle(marks)[:16]}...")
    gpu = gpu_backend()
    if gpu:
        g = Model(seed)
        t = time.time()
        gmarks = train(g, gpu, data, seed, 0, steps, every)
        same = gmarks == marks
        print(f"same run on {gpu.name}: {steps / (time.time() - t):.1f} steps/s; "
              f"all {len(marks)} fingerprints {'IDENTICAL' if same else 'DIFFERENT'} to CPU")
        if not same:
            sys.exit(1)
    # A checker replays one random slice from the committed checkpoint before it and compares.
    k = 7
    start = Model(seed)
    train(start, cpu, data, seed, 0, k * every)
    assert start.fingerprint() == marks[k - 1]
    train(start, gpu or cpu, data, seed, k * every, every)
    print(f"checker replayed steps {k * every}-{(k + 1) * every}: "
          f"{'MATCHES' if start.fingerprint() == marks[k] else 'MISMATCH'} the trainer's fingerprint")
    # A cheater who skips half the work in that slice is caught.
    cheat = Model(seed)
    train(cheat, cpu, data, seed, 0, k * every)
    train(cheat, cpu, data, seed, k * every, every // 2)
    print(f"cheater who did half the slice: {'caught' if cheat.fingerprint() != marks[k] else 'NOT caught'}")


if __name__ == "__main__":
    if sys.argv[1:2] == ["demo"]:
        demo()
    else:
        print(__doc__)
