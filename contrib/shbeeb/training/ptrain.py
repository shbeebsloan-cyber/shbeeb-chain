#!/usr/bin/env python3
"""Shbeeb proof-of-training core: exact, replayable integer training.

Every number in training is an integer. The big matrix multiplies run on any GPU in float32, which is exact here
because every partial sum stays below 2^24 (same trick as ShbeebHash); everything else is integer math. So the
same seed and data give bit-identical weights on NVIDIA, AMD, Apple or CPU, and anyone can check a trainer's
work by replaying a random slice of it and comparing fingerprints.

Models (ARCHS): next-byte prediction from the previous CTX bytes by an integer MLP.
  byte-v1  bytes -> E[256,64] -> x[512] -> h = relu(x W1 >> 8) [512] -> logits = h W2 [256]        ~410k weights
  byte-v2  bytes -> E[256,64] -> x[1024] -> relu(. W1) [1024] -> relu(. W2) [1024] -> logits W3   ~2.4M weights
  The model ladder (protocol.STAGES; each starts by itself once the one before stops improving):
  byte-v3  32-byte context, E[256,64], hidden 1536 x 2                                              ~5.9M weights
  byte-v4  64-byte context, E[256,48], hidden 2048 x 2                                             ~11.0M weights
  byte-v5  96-byte context, E[256,48], hidden 2560, 2560, 2048                                    ~24.1M weights
Weights live as int32 "master" values (scale 2^8); the int8 copy used in the math is clamp(master >> 8).
Every float matrix multiply sums at most CHUNK = 1024 products of two int8 values (1024*127*127 < 2^24), so
float32 is exact; longer sums (the ladder's wider layers) are split into 1024-long chunks added in int64.

  ptrain.py demo                       train, show loss falling, check CPU vs GPU give the same fingerprints
"""
import hashlib
import struct
import sys
import time

import numpy as np

VOCAB, BATCH = 256, 256
MASTER = 8                             # master weights carry 8 extra fraction bits
# Architectures. HID: hidden layer widths. SF: forward requantization shift per hidden layer; S2: logits shift;
# SB: backward shift of the hidden gradient per hidden layer; S4: input-gradient shift; LR: learning-rate shift
# per weight (E, then W1..W{n+1}). byte-v1's numbers are frozen (its history is on chain).
ARCHS = {
    "byte-v1": dict(CTX=8, EMB=64, HID=[512], SF=[8], S2=10, SB=[6], S4=8, LR={"E": 7, "W1": 8, "W2": 10}),
    "byte-v2": dict(CTX=16, EMB=64, HID=[1024, 1024], SF=[9, 10], S2=10, SB=[7, 6], S4=8,
                    LR={"E": 7, "W1": 8, "W2": 9, "W3": 9}),
    # the model ladder
    "byte-v3": dict(CTX=32, EMB=64, HID=[1536, 1536], SF=[10, 10], S2=10, SB=[7, 7], S4=9,
                    LR={"E": 7, "W1": 9, "W2": 9, "W3": 9}),
    "byte-v4": dict(CTX=64, EMB=48, HID=[2048, 2048], SF=[10, 10], S2=10, SB=[7, 7], S4=9,
                    LR={"E": 7, "W1": 9, "W2": 9, "W3": 9}),
    "byte-v5": dict(CTX=96, EMB=48, HID=[2560, 2560, 2048], SF=[10, 11, 9], S2=10, SB=[7, 7, 7], S4=9,
                    LR={"E": 7, "W1": 9, "W2": 9, "W3": 9, "W4": 9}),
}
CHUNK = 1024                           # longest float32 dot product (exact: 1024 * 127 * 127 < 2^24)
# old names, for byte-v1
CTX, EMB, HID = 8, 64, 512
IN = CTX * EMB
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


def shapes(arch):
    """[(name, shape)] of an architecture's weights, in layer order."""
    a = ARCHS[arch]
    dims = [a["CTX"] * a["EMB"]] + a["HID"] + [VOCAB]
    return [("E", (VOCAB, a["EMB"]))] + [(f"W{i + 1}", (dims[i], dims[i + 1])) for i in range(len(dims) - 1)]


class Model:
    def __init__(self, seed, arch="byte-v1"):
        def init(name, shape, amp):
            r = splitmix(seed_from(seed, name), int(np.prod(shape)))
            return ((r % np.uint64(2 * amp + 1)).astype(np.int64) - amp).reshape(shape) << MASTER
        self.arch = arch
        self.m = {k: init(k, shape, 63 if k == "E" else 31) for k, shape in shapes(arch)}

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
        c.arch = self.arch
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


def mm(backend, a, b):
    """Exact integer matrix product a @ b: one backend call per 1024-long piece of the shared dimension."""
    k = a.shape[1]
    if k <= CHUNK:
        return backend.mm(a, b)
    out = backend.mm(a[:, :CHUNK], b[:CHUNK])
    for i in range(CHUNK, k, CHUNK):
        out += backend.mm(a[:, i:i + CHUNK], b[i:i + CHUNK])
    return out


def batch(data, seed, step, ctx_len=CTX):
    pos = splitmix(seed_from(seed, "batch", step), BATCH) % np.uint64(len(data) - ctx_len - 1)
    idx = pos.astype(np.int64)[:, None] + np.arange(ctx_len + 1)
    win = data[idx]
    return win[:, :ctx_len], win[:, ctx_len]


def _forward(model, backend, ctx):
    """(layer inputs [x, h1, ..], integer logits) for a batch of contexts."""
    a = ARCHS[model.arch]
    acts = [model.w("E")[ctx].reshape(BATCH, a["CTX"] * a["EMB"])]          # int8 range
    for i, sf in enumerate(a["SF"]):
        acts.append(np.clip(rshift(mm(backend, acts[-1], model.w(f"W{i + 1}")), sf), 0, 127))   # relu + requantize
    z = rshift(mm(backend, acts[-1], model.w(f"W{len(a['HID']) + 1}")), a["S2"])   # logits, units of 1/8 bit
    return acts, z


def _softmax(z):
    e = EXP[np.clip(z.max(axis=1, keepdims=True) - z, 0, 255)]                # 2^24 * 2^(-(max - z)/8)
    return (e << 15) // e.sum(axis=1, keepdims=True)                          # 2^15 scale


def step(model, backend, data, seed, n, lr_extra=0):
    """One exact training step (learning rate divided by 2^lr_extra). Returns the (float, display-only) loss."""
    a = ARCHS[model.arch]
    ctx, target = batch(data, seed, n, a["CTX"])
    acts, z = _forward(model, backend, ctx)
    p = _softmax(z)
    g = p.copy()
    g[np.arange(BATCH), target] -= 1 << 15                          # d loss / d logits
    d = clamp8(rshift(g, 8))
    nl = len(a["HID"])
    grads = {}
    for i in range(nl + 1, 0, -1):                                  # layer i: acts[i-1] @ W{i}
        W = model.w(f"W{i}")
        grads[f"W{i}"] = mm(backend, acts[i - 1].T, d)              # <= 256*127*127
        back = mm(backend, d, W.T)                                  # chunks of <= 1024*127*127
        if i > 1:
            h = acts[i - 1]
            d = clamp8(rshift(back * ((h > 0) & (h < 127)), a["SB"][i - 2]))   # no grad where clipped
        else:
            dx = clamp8(rshift(back, a["S4"])).reshape(BATCH * a["CTX"], a["EMB"])
    dE = np.zeros_like(model.m["E"])
    np.add.at(dE, ctx.reshape(-1), dx)
    grads["E"] = dE
    for name in ["W" + str(i) for i in range(1, nl + 2)] + ["E"]:
        mw = model.m[name] - rshift(grads[name], a["LR"][name] + lr_extra)
        model.m[name] = np.clip(mw, -(127 << MASTER), 127 << MASTER)
    # display only: cross-entropy in bits from the integer softmax
    pt = p[np.arange(BATCH), target]
    return float(np.mean(-np.log2(np.maximum(pt, 1) / (1 << 15))))


def score(model, backend, data, seed, batches):
    """Exact held-out score: sum of the model's integer probability (2^15 scale) on the right next byte."""
    total = 0
    for n in range(batches):
        ctx, target = batch(data, seed, n, ARCHS[model.arch]["CTX"])
        p = _softmax(_forward(model, backend, ctx)[1])
        total += int(p[np.arange(BATCH), target].sum())
    return total


def split_corpus(data):
    """First 90% for training, last 10% held out for scoring."""
    cut = len(data) * 9 // 10
    return data[:cut], data[cut:]


def to_bytes(model):
    """Canonical checkpoint bytes: SHA256 of them is the model's fingerprint, so nodes can check any copy."""
    return b"".join(k.encode() + model.m[k].astype("<i4").tobytes() for k in sorted(model.m))


def checkpoint_size(arch):
    return sum(len(k) + 4 * int(np.prod(shape)) for k, shape in shapes(arch))


def from_bytes(data):
    """Model from canonical checkpoint bytes; the architecture is the one whose checkpoint has this size."""
    arch = next((a for a in ARCHS if checkpoint_size(a) == len(data)), None)
    assert arch, "not a checkpoint"
    m = Model.__new__(Model)
    m.arch, m.m, off = arch, {}, 0
    for k, shape in sorted(shapes(arch)):
        assert data[off:off + len(k)] == k.encode(), "not a checkpoint"
        off += len(k)
        n = int(np.prod(shape)) * 4
        m.m[k] = np.frombuffer(data[off:off + n], dtype="<i4").astype(np.int64).reshape(shape)
        off += n
    assert off == len(data), "not a checkpoint"
    return m


def merge(models, n):
    """Exact average of n models' master weights (sum, then floor division; the order doesn't matter). `models` may
    be a generator, so only one model and the running sum are in memory at a time."""
    out = None
    for m in models:
        if out is None:
            out = Model.__new__(Model)
            out.arch, out.m = m.arch, {k: v.copy() for k, v in m.m.items()}
        else:
            assert m.arch == out.arch, "can't merge different models"
            for k in out.m:
                out.m[k] += m.m[k]
    for k in out.m:
        out.m[k] //= n
    return out


def save(model, path):
    np.savez(path, **{k: v.astype("<i4") for k, v in model.m.items()})


def load(path):
    with np.load(path) as z:
        names = set(z.files)
        arch = next(a for a in ARCHS if {k for k, _ in shapes(a)} == names)
        m = Model.__new__(Model)
        m.arch, m.m = arch, {k: z[k].astype(np.int64) for k in names}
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
    "v2": ("corpus-v2.txt", "cc66ce54eed83c2ebd02299d0de6b84c4b08b7813805eead179c213d89ffd188"),   # Bitcoin Core 32.1 C++ source (MIT); make_corpus_v2.py rebuilds it
    "v3": ("corpus-v3.txt", "437381d9c95a852542fb9c2f8146ec6574c54b68533cae1c07b79f16c41b25b5"),   # 40 public-domain books + Python 3.14 stdlib (PSF); make_corpus_v3.py
}
# The automatic schedule (protocol.STAGES): phase -> (corpus, extra learning-rate shift).
PHASES = [("v1", 0), ("ft-v1", 1),       # byte-v1: pretrain; then fine-tune at half the learning rate
          ("v2", 0), ("ft-v1", 1),       # byte-v2: the same, on the bigger text
          ("v3", 0), ("v3", 0), ("v3", 0)]   # the model ladder: byte-v3, byte-v4, byte-v5 on books + code
# After the ladder the last model trains forever (protocol.CONTINUAL): phase PHASES + k uses CONTINUAL[k % len].
CONTINUAL = [("v3", 1), ("v2", 1)]


def load_corpus(name="v1", path=None):
    """The frozen text, from `path` (e.g. where the node keeps it) or next to this file."""
    import os
    fname, sha = CORPORA[name]
    here = os.path.dirname(os.path.abspath(__file__))
    data = open(path or os.path.join(here, fname), "rb").read()
    if hashlib.sha256(data).hexdigest() != sha:
        raise SystemExit(f"{fname} is not the frozen {name} training text (wrong download?)")
    return np.frombuffer(data, dtype=np.uint8).astype(np.int64)


def phase_spec(phase):
    """(corpus name, extra learning-rate shift) a schedule phase trains with."""
    return PHASES[phase] if phase < len(PHASES) else CONTINUAL[(phase - len(PHASES)) % len(CONTINUAL)]


def phase_data(phase, path=None):
    """(train data, held-out data, extra learning-rate shift) for a schedule phase."""
    name, lr_extra = phase_spec(phase)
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
