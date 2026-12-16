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
import os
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
    # transformers (KIND "tf", see tf_forward): word tokens (TOK), CTX tokens of context, L layers of width D with
    # H heads and an F-wide MLP, B sequences per step (every position predicts its next token). Shifts: SZ attention
    # scores -> 1/8 bits, SO attention out, S1/S2 MLP, SL logits; LRB: log2 of the mean step in master units.
    "tok-t1": dict(KIND="tf", TOK="tok-v1", V=8192, CTX=128, D=384, H=6, F=1536, L=6, B=8,
                   SZ=11, SO=9, S1=8, S2=9, SL=10, LRB=5, SR=1),
    # tok-t2: ~126M weights (GPT-2 small size; the vocabulary is smaller, so it has 16 layers instead of 12). M16:
    # checkpoints store masters as int16 (they're clipped to +-127 << MASTER anyway), and are cut into pieces.
    "tok-t2": dict(KIND="tf", TOK="tok-v1", V=8192, CTX=256, D=768, H=12, F=3072, L=16, B=8,
                   SZ=11, SO=10, S1=9, S2=10, SL=11, LRB=5, SR=1, M16=1),
    # tok-t3: ~319M weights, the last model the network pretrains. GPT-2 medium's body (24 layers of width 1024, 16
    # heads of 64, MLP 4,096) with the 8,192-token vocabulary, and twice tok-t2's context. 4 sequences of 512 tokens
    # a step: the same 2,048 tokens per step as tok-t2.
    "tok-t3": dict(KIND="tf", TOK="tok-v1", V=8192, CTX=512, D=1024, H=16, F=4096, L=24, B=4,
                   SZ=11, SO=10, S1=9, S2=10, SL=11, LRB=5, SR=1, M16=1),
    # After tok-t3 (DESIGN.md "After tok-t3"): models for conversations, each better than the one before.
    # Shbeeb SLM: tok-t2's body (~126M) with 512 tokens of context, 4 sequences a step (2,048 tokens, like tok-t2).
    "slm-1": dict(KIND="tf", TOK="tok-v1", V=8192, CTX=512, D=768, H=12, F=3072, L=16, B=4,
                  SZ=11, SO=10, S1=9, S2=10, SL=11, LRB=5, SR=1, M16=1),
    # Shbeeb AI 2: tok-t3's body (~320M) with 1,024 tokens of context (attention sums stay <= CHUNK terms), 2 a step.
    "ai-2": dict(KIND="tf", TOK="tok-v1", V=8192, CTX=1024, D=1024, H=16, F=4096, L=24, B=2,
                 SZ=11, SO=10, S1=9, S2=10, SL=11, LRB=5, SR=1, M16=1),
    # Shbeeb AI 3 (~570M): 28 layers of width 1,280 (20 heads of 64, MLP 5,120), 1,024 tokens, 2 a step. Also the
    # model every subject phase and the never-ending phases keep training.
    "ai-3": dict(KIND="tf", TOK="tok-v1", V=8192, CTX=1024, D=1280, H=20, F=5120, L=28, B=2,
                 SZ=11, SO=10, S1=9, S2=10, SL=11, LRB=5, SR=1, M16=1),
}
# Models scored on the same held-out windows (SCORE_SHAPE tokens x sequences, from the same text) so the schedule
# can require each to beat the one before (protocol.BEAT_PREVIOUS).
SCORE_SHAPE = {"slm-1": (512, 4), "ai-2": (512, 4), "ai-3": (512, 4)}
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
    if a.get("KIND") == "tf":
        return tf_shapes(a)
    dims = [a["CTX"] * a["EMB"]] + a["HID"] + [VOCAB]
    return [("E", (VOCAB, a["EMB"]))] + [(f"W{i + 1}", (dims[i], dims[i + 1])) for i in range(len(dims) - 1)]


class Model:
    def __init__(self, seed, arch="byte-v1"):
        def init(name, shape, amp):
            r = splitmix(seed_from(seed, name), int(np.prod(shape)))
            return (((r % np.uint64(2 * amp + 1)).astype(np.int64) - amp).reshape(shape) << MASTER).astype(_mdt(arch))
        self.arch = arch
        self.m = {k: init(k, shape, init_amp(arch, k)) for k, shape in shapes(arch)}

    def w(self, name):
        return clamp8(rshift(self.m[name], MASTER))

    def fingerprint(self):
        if pieced(self.arch):
            return hashlib.sha256(index_bytes(to_bytes(self))).hexdigest()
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
    if k <= CHUNK or isinstance(backend, CPU):         # float64 on the CPU is exact for any length used here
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


def init_amp(arch, name):
    """Fresh weights are uniform in [-amp, amp] (int8 units). Byte models: frozen values (their history is on chain)."""
    if ARCHS[arch].get("KIND") == "tf":
        return 63 if name in ("E", "P") else 15 if name.endswith((".Wo", ".W2")) else 31
    return 63 if name == "E" else 31


def step(model, backend, data, seed, n, lr_extra=0):
    """One exact training step (learning rate divided by 2^lr_extra). Returns the (float, display-only) loss."""
    a = ARCHS[model.arch]
    if a.get("KIND") == "tf":
        return tf_step(model, backend, data, seed, n, lr_extra)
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
    if ARCHS[model.arch].get("KIND") == "tf":
        dev = _resident(model, backend)
        if dev is not None:
            import ptrain_dev
            try:
                return ptrain_dev.score(model, dev, data, seed, batches)
            except ptrain_dev.TooBig:
                _TOO_BIG.add(model.arch)
        return tf_score(model, backend, data, seed, batches)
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


PIECE = 64 << 20                       # pieced checkpoints travel as files of at most this many bytes
WHOLE_MAX = 100 << 20                  # checkpoints up to this size (all models through tok-t1) are one file


def _mdt(arch):
    """In-memory master type: transformers clip masters to +-127 << MASTER, so int32 holds them (half the RAM);
    byte models keep int64. The values, and so every fingerprint, are the same either way."""
    return np.int32 if ARCHS[arch].get("KIND") == "tf" else np.int64


def _dtype(arch):
    return "<i2" if ARCHS[arch].get("M16") else "<i4"


def to_bytes(model):
    """Canonical checkpoint bytes. Small models: SHA256 of them is the model's fingerprint, so nodes can check any
    copy. Pieced models (bigger than PIECE): see index_bytes."""
    dt = _dtype(model.arch)
    return b"".join(k.encode() + model.m[k].astype(dt).tobytes() for k in sorted(model.m))


def checkpoint_size(arch):
    w = 2 if ARCHS[arch].get("M16") else 4
    return sum(len(k) + w * int(np.prod(shape)) for k, shape in shapes(arch))


def pieced(arch):
    return checkpoint_size(arch) > WHOLE_MAX


def pieces(data):
    """A pieced checkpoint's bytes cut into PIECE-sized files (the last one shorter); each is shared by its SHA256."""
    return [data[i:i + PIECE] for i in range(0, len(data), PIECE)]


def index_bytes(data):
    """The small file naming a pieced checkpoint: for each piece its SHA256 (32 bytes) and size (u32 LE). SHA256 of
    the index is the model's fingerprint; nodes fetch the index, then the pieces it lists."""
    return b"".join(hashlib.sha256(p).digest() + struct.pack("<I", len(p)) for p in pieces(data))


def parse_index(index):
    assert len(index) % 36 == 0 and index, "not a piece index"
    return [(index[i:i + 32].hex(), struct.unpack("<I", index[i + 32:i + 36])[0]) for i in range(0, len(index), 36)]


def node_size(arch):
    """Size of the file a checkpoint's fingerprint names: the checkpoint, or for pieced models its index."""
    n = checkpoint_size(arch)
    return 36 * -(-n // PIECE) if n > WHOLE_MAX else n


# Delta records (DELTA-AND-EXPERTS.md part A): a checkpoint as its difference from a model the receiver already has.
# Lossless: weights minus the base's, per tensor in to_bytes order, zigzag-coded at the narrowest width that fits,
# split into byte planes (all low bytes, then the next byte...), zlib level 6. Header:
#   "SHBR" 01 | base_fp:32 | target_fp:32 | width:u8 | codec:u8 (1 = byte planes + zlib) | nweights:u64 | body
# Records travel like checkpoints (pieces + an index); the receiver rebuilds and checks target_fp.
DELTA_MAGIC = b"SHBR"


QBITS = 4                               # part B: bits per weight of a compressed final's change (protocol.compress_on)


def compress(base, result, seed, bits=QBITS):
    """Part B (DELTA-AND-EXPERTS.md): result becomes base + Q(result - base), in place. Per tensor (to_bytes order), Q
    rounds the change to a multiple of 2^k, k the smallest shift that fits the tensor's largest change in `bits` bits
    signed, by deterministic stochastic rounding (add u in [0, 2^k) from splitmix(sha256(seed:name)), floor-shift; the
    rounding error averages out across trainers' finals), clips to the bits' range and to the masters' range. Integer
    math only, so every machine gets the same bytes. Returns result."""
    lim = 127 << MASTER
    qmax = (1 << (bits - 1)) - 1
    for name in sorted(result.m):
        b = base.m[name].astype(np.int64)
        d = result.m[name].astype(np.int64) - b
        top = int(np.abs(d).max()) if d.size else 0
        k = 0
        while (top >> k) > qmax:
            k += 1
        if k:
            h = int.from_bytes(hashlib.sha256(f"{seed}:{name}".encode()).digest()[:8], "little")
            u = (splitmix(h, d.size) % np.uint64(1 << k)).astype(np.int64).reshape(d.shape)
            d = np.clip((d + u) >> k, -qmax - 1, qmax) << k
        result.m[name] = np.clip(b + d, -lim, lim).astype(result.m[name].dtype)
    return result


def _packed(base, target, bits=QBITS):
    """Codec 2 body (a compressed final's record), or None if some tensor's change isn't q << k with q in `bits` bits
    signed: per tensor its shift k (one byte each, sorted order), then every q + 2^(bits-1) as a nibble, two a byte
    (low nibble first; a zero nibble pads an odd count). Only for bits = 4."""
    if bits != 4:
        return None
    ks, qs = [], []
    for name in sorted(base.m):
        d = target.m[name].astype(np.int64).ravel() - base.m[name].astype(np.int64).ravel()
        nz = d[d != 0]
        k = int(np.log2(int((nz & -nz).min()))) if nz.size else 0
        q = d >> k
        if k > 255 or (q.size and (q.min() < -8 or q.max() > 7)):
            return None
        ks.append(k)
        qs.append(q + 8)
    q = np.concatenate(qs).astype(np.uint8)
    if q.size % 2:
        q = np.append(q, np.uint8(0))
    return bytes(ks) + (q[0::2] | (q[1::2] << np.uint8(4))).tobytes()


def delta_record(base, target):
    """Delta record that rebuilds `target` from `base` (both Models of the same architecture). Codec 2 (4-bit packed,
    about 6x smaller) when the change has a compressed final's shape (ptrain.compress), else codec 1."""
    import zlib
    assert base.arch == target.arch, "can't diff different models"
    body = _packed(base, target)
    nw = sum(v.size for v in base.m.values())
    if body is not None:
        return (DELTA_MAGIC + bytes([1]) + bytes.fromhex(base.fingerprint()) + bytes.fromhex(target.fingerprint())
                + struct.pack("<BBQ", 4, 2, nw) + zlib.compress(body, 6))
    d = np.concatenate([(target.m[k].astype(np.int64) - base.m[k].astype(np.int64)).ravel() for k in sorted(base.m)])
    z = ((d << 1) ^ (d >> 63)).astype(np.uint64)
    width = max(1, (int(z.max()).bit_length() + 7) // 8) if z.size else 1
    planes = b"".join(((z >> np.uint64(8 * i)) & np.uint64(0xFF)).astype(np.uint8).tobytes() for i in range(width))
    return (DELTA_MAGIC + bytes([1]) + bytes.fromhex(base.fingerprint()) + bytes.fromhex(target.fingerprint())
            + struct.pack("<BBQ", width, 1, d.size) + zlib.compress(planes, 6))


def delta_header(rec):
    """(base_fp, target_fp) of a delta record."""
    assert rec[:5] == DELTA_MAGIC + bytes([1]), "not a delta record"
    return rec[5:37].hex(), rec[37:69].hex()


def apply_delta(base, rec):
    """The model a delta record rebuilds from `base`, checked against the record's target fingerprint."""
    import zlib
    base_fp, target_fp = delta_header(rec)
    assert base.fingerprint() == base_fp, "delta is for another base"
    width, codec, n = struct.unpack("<BBQ", rec[69:79])
    if codec == 2:                                      # 4-bit packed (a compressed final, see _packed)
        assert width == 4, "unknown delta codec"
        body, nt = zlib.decompress(rec[79:]), len(base.m)
        assert len(body) == nt + (n + 1) // 2, "delta has the wrong length"
        nib = np.frombuffer(body, np.uint8, offset=nt)
        q = np.empty(nib.size * 2, np.int64)
        q[0::2], q[1::2] = nib & 0xF, nib >> 4
        out = Model.__new__(Model)
        out.arch, out.m, off = base.arch, {}, 0
        for i, k in enumerate(sorted(base.m)):
            v = base.m[k]
            out.m[k] = (v.astype(np.int64) + ((q[off:off + v.size] - 8) << body[i]).reshape(v.shape)).astype(v.dtype)
            off += v.size
        assert off == n and out.fingerprint() == target_fp, "delta doesn't rebuild its target"
        return out
    assert codec == 1 and 1 <= width <= 8, "unknown delta codec"
    planes = zlib.decompress(rec[79:])
    assert len(planes) == n * width, "delta has the wrong length"
    z = np.zeros(n, np.uint64)
    for i in range(width):
        z |= np.frombuffer(planes, np.uint8, n, i * n).astype(np.uint64) << np.uint64(8 * i)
    d = (z >> np.uint64(1)).astype(np.int64) ^ -(z & np.uint64(1)).astype(np.int64)
    out = Model.__new__(Model)
    out.arch, out.m, off = base.arch, {}, 0
    for k in sorted(base.m):
        v = base.m[k]
        out.m[k] = (v.astype(np.int64) + d[off:off + v.size].reshape(v.shape)).astype(v.dtype)
        off += v.size
    assert off == n and out.fingerprint() == target_fp, "delta doesn't rebuild its target"
    return out


def from_bytes(data):
    """Model from canonical checkpoint bytes; the architecture is the one whose checkpoint has this size."""
    arch = next((a for a in ARCHS if checkpoint_size(a) == len(data)), None)
    assert arch, "not a checkpoint"
    m = Model.__new__(Model)
    m.arch, m.m, off = arch, {}, 0
    dt = _dtype(arch)
    for k, shape in sorted(shapes(arch)):
        assert data[off:off + len(k)] == k.encode(), "not a checkpoint"
        off += len(k)
        n = int(np.prod(shape)) * int(dt[-1])
        m.m[k] = np.frombuffer(data[off:off + n], dtype=dt).astype(_mdt(arch)).reshape(shape)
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
        m.arch, m.m = arch, {k: z[k].astype(_mdt(arch)) for k in names}
    return m


_DEV = {}
_TOO_BIG = set()                        # models this card hasn't the memory to keep resident


def _resident(model, backend):
    """Whole transformer steps on the GPU (ptrain_dev.py: same bits, far faster) when the backend is CUDA, unless
    SHBEEB_GPU_STEPS=0. On by default since a full end-to-end run used it (2x A100, 2026-12-14: PASS, no fallbacks);
    this file stays the reference."""
    if (os.environ.get("SHBEEB_GPU_STEPS") == "0" or not isinstance(backend, Torch)
            or getattr(backend.dev, "type", None) != "cuda" or ARCHS[model.arch].get("KIND") != "tf"
            or model.arch in _TOO_BIG):
        return None
    import ptrain_dev
    key = str(backend.dev)
    if key not in _DEV:
        _DEV[key] = ptrain_dev.Dev(key)
    return _DEV[key]


def train(model, backend, data, seed, start, steps, every=0, log=None, lr_extra=0):
    """Runs steps [start, start+steps). Returns fingerprints after every `every` steps (for commitments)."""
    dev = _resident(model, backend)
    if dev is not None:
        import ptrain_dev
        try:
            return ptrain_dev.train(model, dev, data, seed, start, steps, every, log, lr_extra)
        except ptrain_dev.TooBig:
            _TOO_BIG.add(model.arch)          # same result the slow way (the model is back at its start)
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


# ---------------------------------------------------------------------------------------------------------------
# Transformer models (ARCHS with KIND "tf"): word tokens in, next-token prediction at every position.
#
# Still all integers and still exact on float32 GPUs: every matrix multiply sums int8 products over at most 1,024
# terms (longer weight-gradient sums go through `mm`'s 1,024-long pieces). What's new:
#  - normalization by powers of two: a row r becomes clamp8(r * 2^-s) with s = bitlen(max|r|) - 7, so its largest
#    entry lands in [64, 127] (an integer RMSNorm-like step; also used on each head's q, k and v);
#  - attention: scores q.k shifted into 1/8-bit units, causal integer softmax with the same EXP table as the
#    output, probabilities requantized to 0..127 to weight v;
#  - backward in block floating point: a gradient is (int64 array, exponent); before each multiply it's cut to int8
#    with a per-tensor shift and deterministic stochastic rounding (SR; without it the tiny probabilities of the
#    8,191 wrong tokens round to zero and a 6-layer model stalls above the unigram level), and the two paths into
#    the residual stream are added at a common exponent;
#  - updates normalized per tensor: a weight's step is its gradient shifted so the mean step is 2^LRB master units
#    (clipped at 8x that), so the absolute gradient scale never matters.
# ---------------------------------------------------------------------------------------------------------------
SM_C = 89                              # ln(2)/8 ~ 89/1024: d softmax / d logit for logits in 1/8-bit units


def tf_shapes(a):
    D, F, V = a["D"], a["F"], a["V"]
    out = [("E", (V, D)), ("P", (a["CTX"], D))]
    for i in range(a["L"]):
        out += [(f"L{i}.Wq", (D, D)), (f"L{i}.Wk", (D, D)), (f"L{i}.Wv", (D, D)), (f"L{i}.Wo", (D, D)),
                (f"L{i}.W1", (D, F)), (f"L{i}.W2", (F, D))]
    return out + [("Wout", (D, V))]


def sh(x, s):
    """x * 2^-s, rounded half up; s an integer or an integer array broadcast against x (negative = shift left)."""
    s = np.asarray(s, dtype=np.int64)
    if s.ndim == 0:
        s = int(s)
        return rshift(x, s) if s > 0 else x if s == 0 else x << -s
    pos = np.maximum(s, 0)
    half = np.where(pos > 0, np.left_shift(np.int64(1), np.maximum(pos - 1, 0)), 0)
    return np.where(s >= 0, (x + half) >> pos, x << np.maximum(-s, 0))


def bitlen(m):
    """Bit length of non-negative integers below 2^53 (exact via frexp)."""
    return np.frexp(np.asarray(m, dtype=np.float64))[1].astype(np.int64)


def nrm(r):
    """Row-wise power-of-two normalization over the last axis: (clamp8(r * 2^-s), s), max |result| in [64, 127]."""
    s = bitlen(np.abs(r).max(axis=-1, keepdims=True)) - 7
    return clamp8(sh(r, s)), s


def q8(g, key=None):
    """Gradient to int8 with one shift for the whole tensor: g ~ g8 * 2^s. With a key, rounding is stochastic but
    deterministic (floor((g + r) / 2^s), r uniform in [0, 2^s) from SplitMix64 seeded by key): small gradients
    survive on average instead of rounding to zero (e.g. the 8,191 wrong tokens' probabilities next to the right
    token's -1), and every machine draws the same r."""
    s = int(bitlen(int(np.abs(g).max()))) - 7
    if key is None or s <= 0:
        return clamp8(sh(g, s)), s
    return clamp8((g + rbits(key, g.size, s).reshape(g.shape)) >> s), s


def rbits(key, n, s):
    """n deterministic random integers in [0, 2^s): SplitMix64 words cut into 8-, 16- or 64-bit pieces."""
    width = 8 if s <= 8 else 16 if s <= 16 else 64
    per = 64 // width
    words = splitmix(key, (n + per - 1) // per).astype("<u8")
    r = words.view(f"<u{width // 8}")[:n] if width < 64 else words
    return (r & ((1 << s) - 1)).astype(np.int64)


def rows_back(g, s):
    """Gradient through y = x * 2^-s (s per row): returns (G, e) with dx ~ G * 2^e, where g is in units 2^0."""
    lo = int(s.min())
    return sh(g, s - lo), -lo


def addg(a, b):
    """Sum of two block-float gradients (G, e)."""
    if a is None:
        return b
    e = max(a[1], b[1])
    return sh(a[0], e - a[1]) + sh(b[0], e - b[1]), e


def fit(g, bits=30):
    """Keep a block-float gradient's integers below 2^bits."""
    G, e = g
    s = int(bitlen(int(np.abs(G).max()))) - bits
    return (sh(G, s), e + s) if s > 0 else g


class _BMM:
    """Batched exact products over a short shared axis (<= 1024 terms, so float32 is exact)."""
    @staticmethod
    def run(backend, a, b):
        assert a.shape[-1] <= CHUNK
        if hasattr(backend, "bmm"):
            return backend.bmm(a, b)
        return np.matmul(a.astype(np.float64), b.astype(np.float64)).astype(np.int64)


def _torch_bmm(self, a, b):
    t = self.t
    r = t.matmul(t.from_numpy(a.astype(np.float32)).to(self.dev), t.from_numpy(b.astype(np.float32)).to(self.dev))
    return r.cpu().numpy().astype(np.int64)


Torch.bmm = _torch_bmm


def tf_batch(data, seed, step, a):
    """B windows of CTX + 1 tokens: inputs and the next token at every position."""
    T = a["CTX"]
    pos = splitmix(seed_from(seed, "batch", step), a["B"]) % np.uint64(len(data) - T - 1)
    win = data[pos.astype(np.int64)[:, None] + np.arange(T + 1)]
    return win[:, :T], win[:, 1:]


def _masked_softmax(z, causal):
    """Integer softmax over the last axis (z in 1/8-bit units), 2^15 scale; masked entries get exactly 0."""
    if causal is not None:
        z = np.where(causal, z, np.iinfo(np.int64).min // 4)
    e = EXP[np.clip(z.max(axis=-1, keepdims=True) - z, 0, 255)]
    if causal is not None:
        e = np.where(causal, e, 0)
    return (e << 15) // e.sum(axis=-1, keepdims=True)


class _W:
    """The int8 view of a model's weights, computed once per step."""
    def __init__(self, model):
        self.model, self.c = model, {}

    def __call__(self, name):
        if name not in self.c:
            self.c[name] = self.model.w(name).astype(np.int8)     # int8 keeps a big model's view small
        return self.c[name]


def tf_forward(model, backend, tok, keep=False, W=None):
    """Logits (1/8-bit units) for every position of tok [B, T]; with keep, also what the backward pass needs."""
    a = ARCHS[model.arch]
    W = W or _W(model)
    B, T = tok.shape
    D, H = a["D"], a["H"]
    dh = D // H
    causal = np.tril(np.ones((T, T), dtype=bool))
    r = W("E")[tok].astype(np.int64) + W("P")[:T][None]                   # residual stream [B, T, D], int
    saved = []
    for i in range(a["L"]):
        x, sx = nrm(r)
        x2 = x.reshape(B * T, D)
        heads = []
        for w in ("Wq", "Wk", "Wv"):
            f = mm(backend, x2, W(f"L{i}.{w}")).reshape(B, T, H, dh).transpose(0, 2, 1, 3)
            heads.append(nrm(f))                                       # per (row, head)
        (q, sq), (k, sk), (v, sv) = heads
        z = sh(_BMM.run(backend, q, k.transpose(0, 1, 3, 2)), a["SZ"])  # [B, H, T, T]
        p = _masked_softmax(z, causal)
        p8 = np.minimum(sh(p, 8), 127)
        o = sh(_BMM.run(backend, p8, v), 7)                            # [B, H, T, dh]
        o8 = clamp8(o).transpose(0, 2, 1, 3).reshape(B * T, D)
        r = r + sh(mm(backend, o8, W(f"L{i}.Wo")), a["SO"]).reshape(B, T, D)
        y, sy = nrm(r)
        y2 = y.reshape(B * T, D)
        h = np.clip(sh(mm(backend, y2, W(f"L{i}.W1")), a["S1"]), 0, 127)
        r = r + sh(mm(backend, h, W(f"L{i}.W2")), a["S2"]).reshape(B, T, D)
        if keep:
            i8 = np.int8                                     # compact copies: same values, less memory
            saved.append(dict(x2=x2.astype(i8), sx=sx, q=q.astype(i8), sq=sq, k=k.astype(i8), sk=sk,
                              v=v.astype(i8), sv=sv, p=p.astype(np.uint16), p8=p8.astype(i8),
                              olive=np.abs(o) < 127, o8=o8.astype(i8), y2=y2.astype(i8), sy=sy, h=h.astype(i8)))
    f, sf = nrm(r)
    f2 = f.reshape(B * T, D)
    z = sh(mm(backend, f2, W("Wout")), a["SL"])                 # [B*T, V]
    return (z, saved, f2, sf) if keep else z


def _update(model, name, G, lrb):
    """Normalized step: mean |step| ~ 2^lrb master units, each step at most 8x that."""
    if not G.any():
        return
    G = sh(G, int(bitlen(int(np.abs(G).max()))) - 30)
    mean = int(np.abs(G).sum()) // G.size
    U = np.clip(sh(G, int(mean).bit_length() - lrb), -(8 << lrb), 8 << lrb)
    model.m[name] = np.clip(model.m[name] - U, -(127 << MASTER), 127 << MASTER).astype(_mdt(model.arch))


class _Apply:
    """grads[name] = G updates weight name right away (updates are independent of each other, and the backward pass
    only reads the int8 view taken before any update, so this equals updating them all at the end)."""
    def __init__(self, model, lrb):
        self.model, self.lrb = model, lrb

    def __setitem__(self, name, G):
        _update(self.model, name, G, self.lrb)


def tf_step(model, backend, data, seed, n, lr_extra=0):
    a = ARCHS[model.arch]
    tok, target = tf_batch(data, seed, n, a)
    B, T = tok.shape
    D, H = a["D"], a["H"]
    dh = D // H
    W = _W(model)
    sr = a.get("SR", 0)
    keys = iter(range(1 << 20))

    def k():
        return seed_from(seed, "sr", n, next(keys)) if sr else None
    z, saved, f2, sf = tf_forward(model, backend, tok, keep=True, W=W)
    p = _masked_softmax(z, None)
    g = p.copy()
    rows = np.arange(B * T)
    tgt = target.reshape(-1)
    g[rows, tgt] -= 1 << 15                                            # d loss / d logits (any common scale)
    grads = _Apply(model, a["LRB"] - lr_extra)       # each weight is updated as soon as its gradient is known
    d8, s = q8(g, k())
    grads["Wout"] = mm(backend, f2.T, d8)
    df = mm(backend, d8, W("Wout").T)                            # exponent s - SL
    G, e = rows_back(df.reshape(B, T, D), sf)
    dr = fit((G, e + s - a["SL"]))
    for i in reversed(range(a["L"])):
        c = saved.pop()                                                # layer i; freed once done
        # MLP: r += (relu(y W1 >> S1) W2) >> S2
        d8, s = q8(dr[0], k())
        d8 = d8.reshape(B * T, D)
        es = dr[1] + s - a["S2"]                                       # exponent of d8 as the gradient of h W2
        grads[f"L{i}.W2"] = mm(backend, c["h"].T, d8)
        dh_ = mm(backend, d8, W(f"L{i}.W2").T) * ((c["h"] > 0) & (c["h"] < 127))
        d8b, sb = q8(dh_, k())
        grads[f"L{i}.W1"] = mm(backend, c["y2"].T, d8b)
        dy = mm(backend, d8b, W(f"L{i}.W1").T)                   # exponent es + sb - S1
        G, e = rows_back(dy.reshape(B, T, D), c["sy"])
        dr = fit(addg(dr, (G, e + es + sb - a["S1"])))
        # attention: r += (concat_h(softmax(q k) v) Wo) >> SO
        d8, s = q8(dr[0], k())
        d8 = d8.reshape(B * T, D)
        es = dr[1] + s - a["SO"]
        grads[f"L{i}.Wo"] = mm(backend, c["o8"].T, d8)
        do = mm(backend, d8, W(f"L{i}.Wo").T).reshape(B, T, H, dh).transpose(0, 2, 1, 3)
        do = do * c["olive"]
        do8, so = q8(do, k())
        eo = es + so - 7                                               # exponent of do8 as d(p8 v)
        dp8 = _BMM.run(backend, do8, c["v"].transpose(0, 1, 3, 2))    # [B, H, T, T]
        dv = _BMM.run(backend, c["p8"].transpose(0, 1, 3, 2), do8)     # [B, H, T, dh], exponent eo
        # softmax backward: dz_j = p_j (t_j - sum_i p_i t_i) * ln2/8, p in 2^15 units, t = d p (exponent eo - 8)
        t, st = q8(dp8 * (c["p8"] < 127), k())
        t = t.astype(np.int64)
        S = (c["p"] * t).sum(axis=-1, keepdims=True)                   # <= 2^15 * 127
        dz = (c["p"] * ((t << 15) - S) * SM_C) >> 10                   # exponent eo - 8 + st - 30 ... (common, dropped)
        ds8, sd = q8(dz, k())
        # dz's exponent: eo - 8 + st - 30 + 15 (dL/dP = dL/dp * 2^15); then scores = z * 2^SZ
        ez = eo - 8 + st - 15 + sd - a["SZ"]
        dq = _BMM.run(backend, ds8, c["k"])                            # exponent ez (units of q's int8)
        dk = _BMM.run(backend, ds8.transpose(0, 1, 3, 2), c["q"])
        dx = None
        for name, dv_, sv_, ev in (("Wq", dq, c["sq"], ez), ("Wk", dk, c["sk"], ez), ("Wv", dv, c["sv"], eo)):
            G, e = rows_back(dv_, sv_)                                 # back through the per-head normalization
            G = G.transpose(0, 2, 1, 3).reshape(B * T, D)
            g8, sg = q8(G, k())
            grads[f"L{i}.{name}"] = mm(backend, c["x2"].T, g8)
            dx = addg(dx, (mm(backend, g8, W(f"L{i}.{name}").T), e + ev + sg))
        G, e = rows_back(dx[0].reshape(B, T, D), c["sx"])
        dr = fit(addg(dr, (G, e + dx[1])))
    # embeddings: r0 = E[tok] + P[pos]
    G = dr[0].reshape(B * T, D)
    dE = np.zeros(model.m["E"].shape, dtype=np.int64)
    np.add.at(dE, tok.reshape(-1), G)
    grads["E"] = dE
    dP = np.zeros(model.m["P"].shape, dtype=np.int64)
    dP[:T] = dr[0].sum(axis=0)
    grads["P"] = dP
    pt = p[rows, tgt]
    return float(np.mean(-np.log2(np.maximum(pt, 1) / (1 << 15))))


def tf_score(model, backend, data, seed, batches):
    """Exact held-out score: sum of the integer probability (2^15 scale) of the right next token at every position."""
    a = ARCHS[model.arch]
    if model.arch in SCORE_SHAPE:   # the same windows for every model that must beat the one before
        a = dict(a, CTX=SCORE_SHAPE[model.arch][0], B=SCORE_SHAPE[model.arch][1])
    total = 0
    for n in range(batches):
        tok, target = tf_batch(data, seed, n, a)
        p = _masked_softmax(tf_forward(model, backend, tok), None)
        total += int(p[np.arange(p.shape[0]), target.reshape(-1)].sum())
    return total


def tf_next(model, backend, tok):
    """Integer probabilities (2^15 scale) of the next token after a 1-D token list (the last CTX used)."""
    a = ARCHS[model.arch]
    t = np.asarray(tok[-a["CTX"]:], dtype=np.int64)[None]
    return _masked_softmax(tf_forward(model, backend, t)[-1:], None)[0]


# ---------------------------------------------------------------------------------------------------------------
# Word tokens (tok-v1): ids 0-255 are raw bytes; ids 256..8191 are the 7,936 most frequent multi-byte pieces of
# corpus-v3 (a piece: an optional space plus a run of letters, of digits or of other symbols, or a whitespace run).
# Any text encodes (unknown pieces fall back to " " + piece, then to bytes) and decodes back exactly. The vocabulary
# is rebuilt from the frozen text by every trainer (a few seconds) and checked against TOKENIZERS' SHA256.
# ---------------------------------------------------------------------------------------------------------------
import re  # noqa: E402

_PIECE = re.compile(rb" ?[A-Za-z]+| ?[0-9]+| ?[^\sA-Za-z0-9]+|\s+")
TOKENIZERS = {"tok-v1": dict(V=8192, SOURCE="v3", SHA256="361b1ca2ece87bcd9609f0d9cd82a8cee3b5ed9b3a638b48a332f6dc94a056b8")}
_VOCAB = {}


def _chunks(raw, size=1 << 20):
    """Split text at piece boundaries (a newline followed by a letter) so chunked counting equals whole counting."""
    out, i = [], 0
    while i < len(raw):
        j = i + size
        while j < len(raw) and not (raw[j - 1:j] == b"\n" and raw[j:j + 1].isalpha()):
            j += 1
        out.append(raw[i:j])
        i = j
    return out


def tokenizer(name="tok-v1", path=None):
    """(pieces list by id, piece -> id) for a frozen tokenizer, built from its frozen text and checked."""
    if name in _VOCAB:
        return _VOCAB[name]
    from collections import Counter
    spec = TOKENIZERS[name]
    raw = load_corpus(spec["SOURCE"], path).astype(np.uint8).tobytes()
    counts = Counter()
    for c in _chunks(raw):
        counts.update(_PIECE.findall(c))
    top = sorted((p for p in counts if len(p) >= 2), key=lambda p: (-counts[p], p))[:spec["V"] - 256]
    pieces = [bytes([b]) for b in range(256)] + top
    sha = hashlib.sha256(b"".join(struct.pack("<H", len(p)) + p for p in pieces)).hexdigest()
    if spec["SHA256"] and sha != spec["SHA256"]:
        raise SystemExit(f"{name}: vocabulary {sha[:16]} isn't the frozen one")
    _VOCAB[name] = (pieces, {p: i for i, p in enumerate(pieces)}, sha)
    return _VOCAB[name]


def encode(raw, name="tok-v1", path=None):
    pieces, ids, _ = tokenizer(name, path)
    out = []
    for c in _chunks(raw):
        for p in _PIECE.findall(c):
            i = ids.get(p)
            if i is not None:
                out.append(i)
            elif p[:1] == b" " and p[1:] in ids:
                out += (32, ids[p[1:]])
            else:
                out += p
    return np.array(out, dtype=np.int64)


def decode(toks, name="tok-v1"):
    pieces = tokenizer(name)[0]
    return b"".join(pieces[int(t)] for t in toks)


def load_tokens(corpus, name="tok-v1", path=None, tok_path=None):
    """corpus (by CORPORA name) as tokens; cached next to the text (or in ~/.cache/shbeeb) after the first time."""
    import os
    data = load_corpus(corpus, path)
    _, _, vsha = tokenizer(name, tok_path)
    key = f"{CORPORA[corpus][1][:16]}-{vsha[:16]}.npy"
    cache = os.path.join(os.path.expanduser("~"), ".cache", "shbeeb")
    f = os.path.join(cache, key)
    if os.path.exists(f):
        return np.load(f).astype(np.int64)
    t = encode(data.astype(np.uint8).tobytes(), name, tok_path)
    os.makedirs(cache, exist_ok=True)
    # a temp name of our own: two trainers on one computer may build the same cache at the same time
    import threading
    tmp = f"{f}.{os.getpid()}-{threading.get_ident()}.tmp.npy"
    np.save(tmp, t.astype(np.int32))
    os.replace(tmp, f)
    return t


CORPUS_FILE = "corpus-v1.txt"   # frozen training text (Bitcoin Core docs, MIT); every trainer must have the same bytes
CORPUS_SHA256 = "b425163d74edae663dd0282b42414d552ee04522cc73d82a38b5edeb30307a98"
CORPORA = {   # name -> (file, sha256); frozen: every trainer must have exactly these bytes
    "v1": (CORPUS_FILE, CORPUS_SHA256),
    "ft-v1": ("corpus-ft-v1.txt", "14a159713d8c76d059a1c52b66f963da183cdfea19164b36c55765092143733d"),   # fine-tune text: Shbeeb Chain's own docs (MIT)
    "v2": ("corpus-v2.txt", "cc66ce54eed83c2ebd02299d0de6b84c4b08b7813805eead179c213d89ffd188"),   # Bitcoin Core 32.1 C++ source (MIT); make_corpus_v2.py rebuilds it
    "v3": ("corpus-v3.txt", "437381d9c95a852542fb9c2f8146ec6574c54b68533cae1c07b79f16c41b25b5"),   # 40 public-domain books + Python 3.14 stdlib (PSF); make_corpus_v3.py
    # After tok-t3 (make_corpus_v4.py builds these from pinned downloads; only corpus-shbeeb-v1.txt is in git, the
    # rest come from peers like checkpoints)
    "shbeeb-v1": ("corpus-shbeeb-v1.txt", "b8ba7c20ab4e823fbc58710862914e7a38214a47a031de3de665fe177c47631c"),   # Shbeeb docs + Q&A (MIT)
    "talk-v1": ("corpus-talk-v1.txt", "1445f4310320fb92ed3e9948fdec41b5c293afc22aaac4a91fd1957a3936cc9c"),   # oasst2 (Apache-2.0) + Dolly 15k (CC BY-SA 3.0)
    "wiki-v1": ("corpus-wiki-v1.txt", "9a521f1505d8ce716bd35220c6be37880def948569fe661657c8830471448c4a"),   # Simple English Wikipedia (CC BY-SA 3.0)
    "ai-v1": ("corpus-ai-v1.txt", "fa17f5a5a5b467bc311c3b4d2adb5d3146dcdf97152cc872f4ea1d5d0647309b"),   # arXiv AI/ML/NLP abstracts (CC0)
    "crypto-v1": ("corpus-crypto-v1.txt", "54d01e1615e3aa3258875092d9de6ca94b5bc902bf963871b7b9c1ac35d6cedc"),   # Ethereum EIPs/ERCs (CC0) + Wikipedia
    "retail-v1": ("corpus-retail-v1.txt", "27efa07ecbdc3781e8305498aece75c0f9c1ac34b1caeba9a3af3f35872bf9bf"),   # Wikipedia (CC BY-SA 3.0)
    "science-v1": ("corpus-science-v1.txt", "0067eea79b1c24ea722ee7b1b042f953e7ef77eacc1228293762d97b773b41fd"),
    "math-v1": ("corpus-math-v1.txt", "469e01f71b9438a4d5a45d763be62d31bc9861b32a986fdd0041017301f6ae48"),
    "finance-v1": ("corpus-finance-v1.txt", "409ddcd191479433c33d8815122c251d1c850eacfde5663a82e672256297223e"),
    "history-v1": ("corpus-history-v1.txt", "5f9e779d7dceb6cab107c404873d17b1e92c83094bb969fc16fbda9321ba4c0c"),
}
# Mixed texts (phase data "mix:<name>"): (corpus, times) in order, as word tokens. Training windows come from the
# training parts laid end to end (a text listed n times is n times as likely); the held-out text is each corpus's
# held-out part once. Shbeeb SLM, AI 2 and AI 3 all train on MIXES["talk"], so they are scored on the same held-out
# text, in the same windows (SCORE_SHAPE): that is what lets AI 2 and AI 3 be required to beat the model before.
_SUBJ = [("talk-v1", 1), ("shbeeb-v1", 20)]   # what each subject is mixed with: about half conversations
MIXES = {
    "talk": [("talk-v1", 2), ("shbeeb-v1", 100), ("wiki-v1", 1), ("v3", 1)],
    "AI": [("ai-v1", 1)] + _SUBJ, "Crypto": [("crypto-v1", 3), ("shbeeb-v1", 30)] + _SUBJ,
    "Retail": [("retail-v1", 30)] + _SUBJ, "Code": [("v2", 7), ("v3", 1)] + _SUBJ,
    "Science": [("science-v1", 10)] + _SUBJ, "Math": [("math-v1", 24)] + _SUBJ,
    "Finance": [("finance-v1", 34)] + _SUBJ, "History": [("history-v1", 3)] + _SUBJ,
    # from block 20,000,000 (protocol.forever): every text, conversations twice
    "forever": [("talk-v1", 2), ("shbeeb-v1", 50), ("wiki-v1", 1), ("v3", 1), ("v2", 1), ("ai-v1", 1),
                ("crypto-v1", 1), ("retail-v1", 1), ("science-v1", 1), ("math-v1", 1), ("finance-v1", 1),
                ("history-v1", 1)],
}
# The automatic schedule (protocol.STAGES): phase -> (corpus, extra learning-rate shift).
# An entry's optional third item is a tokenizer: the text is trained on as word tokens (transformer models).
PHASES = [("v1", 0), ("ft-v1", 1),       # byte-v1: pretrain; then fine-tune at half the learning rate
          ("v2", 0), ("ft-v1", 1),       # byte-v2: the same, on the bigger text
          ("v3", 0), ("v3", 0), ("v3", 0),   # the model ladder: byte-v3, byte-v4, byte-v5 on books + code
          ("v3", 0, "tok-v1"),           # tok-t1: the first transformer, on the same text as word tokens
          ("v3", 0, "tok-v1"),           # tok-t2: ~126M weights, the same text and tokens
          ("v3", 0, "tok-v1"),           # tok-t3: ~319M weights, the last pretrained model
          ("mix:talk", 0, "tok-v1"),     # Shbeeb SLM
          ("mix:talk", 0, "tok-v1"),     # Shbeeb AI 2
          ("mix:talk", 0, "tok-v1")]     # Shbeeb AI 3
# Phases PHASES + k (protocol.CONTINUAL): Shbeeb AI <subject>, protocol.SUBJECTS[k % len], at half the learning
# rate; from protocol.forever on, MIXES["forever"].


def load_corpus(name="v1", path=None):
    """The frozen text, from `path` (e.g. where the node keeps it) or next to this file."""
    import os
    fname, sha = CORPORA[name]
    here = os.path.dirname(os.path.abspath(__file__))
    data = open(path or os.path.join(here, fname), "rb").read()
    if hashlib.sha256(data).hexdigest() != sha:
        raise SystemExit(f"{fname} is not the frozen {name} training text (wrong download?)")
    return np.frombuffer(data, dtype=np.uint8).astype(np.int64)


def phase_spec(phase, forever=False):
    """(data name, extra learning-rate shift) a schedule phase trains with. The data name is a CORPORA name,
    "corpus+tokenizer" for word-token phases, or "mix:<MIXES name>+tokenizer" (texts_of gives the texts).
    forever: the round is at or past protocol.forever's height."""
    import protocol
    if forever:
        e = ("mix:forever", 1, "tok-v1")
    elif phase < len(PHASES):
        e = PHASES[phase]
    else:
        e = ("mix:" + protocol.SUBJECTS[(phase - len(PHASES)) % len(protocol.SUBJECTS)], 1, "tok-v1")
    return (e[0] + "+" + e[2] if len(e) > 2 else e[0]), e[1]


BYTE_LANES = ["ft-v1", "v2", "v3", "v1"]   # regtest only (XPHASE 0): expert lanes on a byte model use these texts


def lane_spec(phase, lane):
    """Part C (protocol.experts_on): (data name, extra learning-rate shift) of expert lane `lane` in a schedule phase.
    Lane 0 keeps training the general model on the last pretraining/talk phase's data (at half the learning rate
    once past it); lane k trains on protocol.SUBJECTS[k-1]'s mix at half the learning rate. On main and testnet
    experts begin at phase 13 (ai-3, word tokens); regtest begins them at phase 0, where the byte model trains lane k
    on the frozen texts BYTE_LANES instead."""
    import protocol
    if lane == 0:
        e = PHASES[min(phase, len(PHASES) - 1)]
        return (e[0] + "+" + e[2] if len(e) > 2 else e[0]), e[1] + (1 if phase >= len(PHASES) else 0)
    if ARCHS.get(protocol.model_of(phase), {}).get("TOK"):
        return "mix:" + protocol.SUBJECTS[lane - 1] + "+tok-v1", 1
    return BYTE_LANES[(lane - 1) % len(BYTE_LANES)], 0


def texts_of(name):
    """The CORPORA texts behind a phase_spec data name."""
    c = name.partition("+")[0]
    return list(dict.fromkeys(x for x, _ in MIXES[c[4:]])) if c.startswith("mix:") else [c]


def corpus_of(name):
    """The CORPORA text behind a single-text phase_spec data name."""
    return name.partition("+")[0]


def phase_data(phase, path=None, tok_path=None, forever=False, lane=None):
    """(train data, held-out data, extra learning-rate shift) for a schedule phase. path: where its text is (or a
    function corpus -> path, for mixes); tok_path: where the tokenizer's source text is (word-token phases).
    lane: part C expert lane (lane_spec), None before experts."""
    name, lr_extra = phase_spec(phase, forever) if lane is None else lane_spec(phase, lane)
    corpus, _, tok = name.partition("+")
    if corpus.startswith("mix:"):
        where = path if callable(path) else (lambda c: None)
        train, held = [], []
        for c, times in MIXES[corpus[4:]]:
            tr, he = split_corpus(load_tokens(c, tok, where(c), tok_path).astype(np.int32))
            train += [tr] * times
            held.append(he)
        return np.concatenate(train), np.concatenate(held), lr_extra
    path = path(corpus) if callable(path) else path
    data = load_tokens(corpus, tok, path, tok_path) if tok else load_corpus(corpus, path)
    train, held = split_corpus(data)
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
