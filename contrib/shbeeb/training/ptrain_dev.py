#!/usr/bin/env python3
"""Transformer training steps that stay on the GPU, bit-identical to ptrain.py's integer reference.

ptrain.py runs every transformer step as integer numpy on one CPU core and sends only the matrix multiplies to the
GPU (and copies the operands both ways each time). This module does the whole step on the device with PyTorch:
weights (int32 masters) are uploaded once per training call, every elementwise operation is exact integer math
(int64 add/mul/shift/compare/where/gather/index_add, floor division), the deterministic stochastic rounding
(SplitMix64) is computed on the device with wrapping int64 arithmetic, and the matrix multiplies are the same
float32 products of int8 values over at most CHUNK = 1024 terms that ptrain already relies on (exact: every partial
sum stays below 2^24, so the order of summation can't matter). Nothing here may change a single bit of a result;
ptrain.py stays the reference and `selftest` compares the two.

Needs int64 and float64 on the device (frexp): CUDA and CPU do; Apple MPS doesn't, so Macs keep ptrain's path.

  python3 ptrain_dev.py selftest [device] [arch ...]     compare against ptrain.py (default device cuda, archs tok-t1)
  python3 ptrain_dev.py deep [device] [arch] [steps]      longer run from trained weights, fingerprints every step
  python3 ptrain_dev.py bench [device] [arch] [steps]     time steps: this module vs ptrain.py with the Torch backend
"""
import math
import sys
import time

import numpy as np
import torch

import ptrain as R
from ptrain import ARCHS, CHUNK, MASTER, SM_C, seed_from

I64 = torch.int64
_MIN4 = np.iinfo(np.int64).min // 4


def _s64(u):
    """A uint64 value as the int64 with the same bits."""
    u &= (1 << 64) - 1
    return u - (1 << 64) if u >= 1 << 63 else u


_GOLD, _M1, _M2 = _s64(0x9E3779B97F4A7C15), _s64(0xBF58476D1CE4E5B9), _s64(0x94D049BB133111EB)


class Dev:
    """A device to train on (cuda, cuda:1, cpu). float32 matmuls with TF32 off, as in ptrain.Torch."""
    def __init__(self, device="cuda"):
        torch.backends.cuda.matmul.allow_tf32 = False
        torch.backends.cudnn.allow_tf32 = False
        self.dev = torch.device(device)
        if self.dev.type == "mps":
            raise ValueError("Apple MPS has no int64/float64 kernels for this; use ptrain.Torch('mps')")
        self.EXP = torch.from_numpy(R.EXP).to(self.dev)
        self.name = f"GPU-resident ({device})"

    def t(self, a):
        return torch.from_numpy(np.ascontiguousarray(a)).to(self.dev)


# ---------------------------------------------------------------- exact integer helpers (mirror ptrain's)
def rshift(x, s):
    return (x + (1 << (s - 1))) >> s


def clamp8(x):
    return torch.clamp(x, -127, 127)


def sh(x, s):
    """ptrain.sh: x * 2^-s rounded half up; s a Python int or an int64 tensor broadcast against x."""
    if not torch.is_tensor(s):
        s = int(s)
        return rshift(x, s) if s > 0 else x if s == 0 else x << -s
    pos = torch.clamp(s, min=0)
    half = torch.where(pos > 0, torch.ones_like(pos) << torch.clamp(pos - 1, min=0), torch.zeros_like(pos))
    return torch.where(s >= 0, (x + half) >> pos, x << torch.clamp(-s, min=0))


def bitlen_t(m):
    """ptrain.bitlen on a tensor: exponent of float64(m) (exact for m < 2^53, and rounds like numpy above that)."""
    return torch.frexp(m.to(torch.float64))[1].to(I64)


def bitlen1(v):
    """ptrain.bitlen of one integer (np.frexp of its float64)."""
    return math.frexp(float(v))[1]


def amax_abs(x):
    return int(x.abs().max().item())


def nrm(r):
    s = bitlen_t(r.abs().amax(dim=-1, keepdim=True)) - 7
    return clamp8(sh(r, s)), s


def splitmix(dev, seed, n):
    """ptrain.splitmix as int64 bit patterns (multiplication wraps mod 2^64; >> made logical with a mask)."""
    i = torch.arange(1, n + 1, dtype=I64, device=dev.dev)
    z = _s64(seed) + i * _GOLD

    def lsr(x, k):
        return (x >> k) & ((1 << (64 - k)) - 1)
    z = (z ^ lsr(z, 30)) * _M1
    z = (z ^ lsr(z, 27)) * _M2
    return z ^ lsr(z, 31)


def rbits(dev, key, n, s):
    width = 8 if s <= 8 else 16 if s <= 16 else 64
    per = 64 // width
    words = splitmix(dev, key, (n + per - 1) // per)
    if width == 8:
        r = words.view(torch.uint8)[:n].to(I64)
    elif width == 16:
        r = words.view(torch.int16)[:n].to(I64) & 0xFFFF
    else:
        r = words
    return r & ((1 << s) - 1)


def q8(dev, g, key=None):
    s = bitlen1(amax_abs(g)) - 7
    if key is None or s <= 0:
        return clamp8(sh(g, s)), s
    return clamp8((g + rbits(dev, key, g.numel(), s).reshape(g.shape)) >> s), s


def rows_back(g, s):
    lo = int(s.min().item())
    return sh(g, s - lo), -lo


def addg(a, b):
    if a is None:
        return b
    e = max(a[1], b[1])
    return sh(a[0], e - a[1]) + sh(b[0], e - b[1]), e


def fit(g, bits=30):
    G, e = g
    s = bitlen1(amax_abs(G)) - bits
    return (sh(G, s), e + s) if s > 0 else g


def mm(a, b):
    """Exact integer a @ b for int8-range operands: float32 products over <= CHUNK terms, summed in int64."""
    k = a.shape[1]
    if k <= CHUNK:
        return (a.float() @ b.float()).to(I64)
    out = (a[:, :CHUNK].float() @ b[:CHUNK].float()).to(I64)
    for i in range(CHUNK, k, CHUNK):
        out += (a[:, i:i + CHUNK].float() @ b[i:i + CHUNK].float()).to(I64)
    return out


def bmm(a, b):
    assert a.shape[-1] <= CHUNK
    return torch.matmul(a.float(), b.float()).to(I64)


def masked_softmax(dev, z, causal):
    if causal is not None:
        z = torch.where(causal, z, torch.full_like(z, _MIN4))
    e = dev.EXP[torch.clamp(z.amax(dim=-1, keepdim=True) - z, 0, 255)]
    if causal is not None:
        e = torch.where(causal, e, torch.zeros_like(e))
    return torch.div(e << 15, e.sum(dim=-1, keepdim=True), rounding_mode="floor")


# ---------------------------------------------------------------- model on the device
class DevModel:
    """A ptrain.Model's masters on the device (int32). `pull` writes them back into the host model."""
    def __init__(self, dev, model):
        assert ARCHS[model.arch].get("KIND") == "tf", "only transformer models run here"
        self.dev, self.model, self.arch = dev, model, model.arch
        self.m = {k: dev.t(v.astype(np.int32)) for k, v in model.m.items()}

    def w8(self, name):
        return clamp8(rshift(self.m[name], MASTER)).to(torch.int8)

    def pull(self):
        dt = R._mdt(self.arch)
        for k, v in self.m.items():
            self.model.m[k] = v.cpu().numpy().astype(dt)
        return self.model


class _W:
    def __init__(self, dm):
        self.dm, self.c = dm, {}

    def __call__(self, name):
        if name not in self.c:
            self.c[name] = self.dm.w8(name)
        return self.c[name]


def tf_forward(dm, tok, keep=False, W=None):
    dev, a = dm.dev, ARCHS[dm.arch]
    W = W or _W(dm)
    B, T = tok.shape
    D, H = a["D"], a["H"]
    dh = D // H
    causal = torch.tril(torch.ones((T, T), dtype=torch.bool, device=dev.dev))
    r = W("E")[tok].to(I64) + W("P")[:T][None].to(I64)
    saved = []
    for i in range(a["L"]):
        x, sx = nrm(r)
        x2 = x.reshape(B * T, D)
        heads = []
        for w in ("Wq", "Wk", "Wv"):
            f = mm(x2, W(f"L{i}.{w}")).reshape(B, T, H, dh).permute(0, 2, 1, 3)
            heads.append(nrm(f))
        (q, sq), (k, sk), (v, sv) = heads
        z = sh(bmm(q, k.transpose(-1, -2)), a["SZ"])
        p = masked_softmax(dev, z, causal)
        del z
        p8 = torch.clamp(sh(p, 8), max=127)
        o = sh(bmm(p8, v), 7)
        o8 = clamp8(o).permute(0, 2, 1, 3).reshape(B * T, D)
        r = r + sh(mm(o8, W(f"L{i}.Wo")), a["SO"]).reshape(B, T, D)
        y, sy = nrm(r)
        y2 = y.reshape(B * T, D)
        h = torch.clamp(sh(mm(y2, W(f"L{i}.W1")), a["S1"]), 0, 127)
        r = r + sh(mm(h, W(f"L{i}.W2")), a["S2"]).reshape(B, T, D)
        if keep:
            i8 = torch.int8
            saved.append(dict(x2=x2.to(i8), sx=sx, q=q.to(i8), sq=sq, k=k.to(i8), sk=sk, v=v.to(i8), sv=sv,
                              p=p.to(torch.int32), p8=p8.to(i8), olive=o.abs() < 127, o8=o8.to(i8),
                              y2=y2.to(i8), sy=sy, h=h.to(i8)))
        del p, p8, o
    f, sf = nrm(r)
    f2 = f.reshape(B * T, D)
    z = sh(mm(f2, W("Wout")), a["SL"])
    return (z, saved, f2, sf) if keep else z


def _update(dm, name, G, lrb):
    if not bool((G != 0).any()):
        return
    G = sh(G, bitlen1(amax_abs(G)) - 30)
    mean = int(G.abs().sum().item()) // G.numel()
    U = torch.clamp(sh(G, int(mean).bit_length() - lrb), -(8 << lrb), 8 << lrb)
    dm.m[name] = torch.clamp(dm.m[name].to(I64) - U, -(127 << MASTER), 127 << MASTER).to(torch.int32)


class _Apply:
    def __init__(self, dm, lrb):
        self.dm, self.lrb = dm, lrb

    def __setitem__(self, name, G):
        _update(self.dm, name, G, self.lrb)


def tf_step(dm, data, seed, n, lr_extra=0):
    dev, a = dm.dev, ARCHS[dm.arch]
    tok_np, target_np = R.tf_batch(data, seed, n, a)
    tok, target = dev.t(tok_np.astype(np.int64)), dev.t(target_np.astype(np.int64))
    B, T = tok.shape
    D, H = a["D"], a["H"]
    dh = D // H
    W = _W(dm)
    sr = a.get("SR", 0)
    keys = iter(range(1 << 20))

    def k():
        return seed_from(seed, "sr", n, next(keys)) if sr else None
    z, saved, f2, sf = tf_forward(dm, tok, keep=True, W=W)
    p = masked_softmax(dev, z, None)
    del z
    g = p.clone()
    rows = torch.arange(B * T, device=dev.dev)
    tgt = target.reshape(-1)
    g[rows, tgt] -= 1 << 15
    grads = _Apply(dm, a["LRB"] - lr_extra)
    d8, s = q8(dev, g, k())
    del g
    grads["Wout"] = mm(f2.T, d8)
    df = mm(d8, W("Wout").T)
    G, e = rows_back(df.reshape(B, T, D), sf)
    dr = fit((G, e + s - a["SL"]))
    for i in reversed(range(a["L"])):
        c = saved.pop()
        d8, s = q8(dev, dr[0], k())
        d8 = d8.reshape(B * T, D)
        es = dr[1] + s - a["S2"]
        hh = c["h"].to(I64)
        grads[f"L{i}.W2"] = mm(c["h"].T, d8)
        dh_ = mm(d8, W(f"L{i}.W2").T) * ((hh > 0) & (hh < 127))
        d8b, sb = q8(dev, dh_, k())
        grads[f"L{i}.W1"] = mm(c["y2"].T, d8b)
        dy = mm(d8b, W(f"L{i}.W1").T)
        G, e = rows_back(dy.reshape(B, T, D), c["sy"])
        dr = fit(addg(dr, (G, e + es + sb - a["S1"])))
        d8, s = q8(dev, dr[0], k())
        d8 = d8.reshape(B * T, D)
        es = dr[1] + s - a["SO"]
        grads[f"L{i}.Wo"] = mm(c["o8"].T, d8)
        do = mm(d8, W(f"L{i}.Wo").T).reshape(B, T, H, dh).permute(0, 2, 1, 3)
        do = do * c["olive"]
        do8, so = q8(dev, do, k())
        eo = es + so - 7
        dp8 = bmm(do8, c["v"].transpose(-1, -2))
        dv = bmm(c["p8"].transpose(-1, -2), do8)
        t, st = q8(dev, dp8 * (c["p8"] < 127), k())
        del dp8
        P = c["p"].to(I64)
        S = (P * t).sum(dim=-1, keepdim=True)
        dz = (P * ((t << 15) - S) * SM_C) >> 10
        del t, S, P
        ds8, sd = q8(dev, dz, k())
        del dz
        ez = eo - 8 + st - 15 + sd - a["SZ"]
        dq = bmm(ds8, c["k"])
        dk = bmm(ds8.transpose(-1, -2), c["q"])
        dx = None
        for name, dv_, sv_, ev in (("Wq", dq, c["sq"], ez), ("Wk", dk, c["sk"], ez), ("Wv", dv, c["sv"], eo)):
            G, e = rows_back(dv_, sv_)
            G = G.permute(0, 2, 1, 3).reshape(B * T, D)
            g8, sg = q8(dev, G, k())
            grads[f"L{i}.{name}"] = mm(c["x2"].T, g8)
            dx = addg(dx, (mm(g8, W(f"L{i}.{name}").T), e + ev + sg))
        G, e = rows_back(dx[0].reshape(B, T, D), c["sx"])
        dr = fit(addg(dr, (G, e + dx[1])))
        del c
    Gr = dr[0].reshape(B * T, D)
    dE = torch.zeros(tuple(dm.m["E"].shape), dtype=I64, device=dev.dev)
    dE.index_add_(0, tok.reshape(-1), Gr)
    grads["E"] = dE
    dP = torch.zeros(tuple(dm.m["P"].shape), dtype=I64, device=dev.dev)
    dP[:T] = dr[0].sum(dim=0)
    grads["P"] = dP
    pt = p[rows, tgt].cpu().numpy()
    return float(np.mean(-np.log2(np.maximum(pt, 1) / (1 << 15))))


def tf_score(dm, data, seed, batches):
    dev, a = dm.dev, ARCHS[dm.arch]
    if dm.arch in R.SCORE_SHAPE:
        a = dict(a, CTX=R.SCORE_SHAPE[dm.arch][0], B=R.SCORE_SHAPE[dm.arch][1])
    total = 0
    for n in range(batches):
        tok_np, target_np = R.tf_batch(data, seed, n, a)
        tok = dev.t(tok_np.astype(np.int64))
        p = masked_softmax(dev, tf_forward(dm, tok), None)
        tgt = dev.t(target_np.reshape(-1).astype(np.int64))
        total += int(p[torch.arange(p.shape[0], device=dev.dev), tgt].sum().item())
    return total


def train(model, dev, data, seed, start, steps, every=0, log=None, lr_extra=0):
    """ptrain.train for a transformer, on the device. Same marks (fingerprints), same final weights in `model`."""
    orig = dict(model.m)                  # pull() replaces arrays, never edits them: this is the untouched start
    try:
        dm = DevModel(dev, model)
        marks = []
        for n in range(start, start + steps):
            loss = tf_step(dm, data, seed, n, lr_extra)
            if log and (n + 1) % log == 0:
                print(f"  step {n + 1:5d}  loss {loss:.3f} bits/token", flush=True)
            if every and (n + 1) % every == 0:
                marks.append(dm.pull().fingerprint())
        dm.pull()
        return marks
    except torch.cuda.OutOfMemoryError:
        dm = None
        model.m.clear()
        model.m.update(orig)                  # back to the start; the caller redoes it the slow way
        torch.cuda.empty_cache()
        raise TooBig(model.arch) from None


def score(model, dev, data, seed, batches):
    try:
        return tf_score(DevModel(dev, model), data, seed, batches)
    except torch.cuda.OutOfMemoryError:
        torch.cuda.empty_cache()
        raise TooBig(model.arch) from None


class TooBig(Exception):
    """The card ran out of memory for this model (Shbeeb AI 3 needs ~11.3 GiB); ptrain falls back to its own path."""


# ---------------------------------------------------------------- checks
def _tokens(arch, n=200_000, seed=7):
    return np.random.default_rng(seed).integers(0, ARCHS[arch]["V"], n, dtype=np.int64)


def selftest(device="cuda", archs=("tok-t1",), steps=2):
    """Same weights after `steps` steps and the same held-out score as ptrain.py, plus helper spot checks."""
    dev = Dev(device)
    # SplitMix64 and the random rounding bits, every width
    for key, n in ((1, 17), (seed_from("x", 3), 1000), ((1 << 64) - 5, 333)):
        assert np.array_equal(R.splitmix(key, n).view(np.int64), splitmix(dev, key, n).cpu().numpy()), "splitmix"
        for s in (3, 8, 9, 16, 17, 40):
            assert np.array_equal(R.rbits(key, n, s), rbits(dev, key, n, s).cpu().numpy()), f"rbits s={s}"
    ref = R.Torch(device) if device != "cpu" else R.CPU()
    for arch in archs:
        data = _tokens(arch)
        m0 = R.Model(11, arch)
        a, b = m0.copy(), m0.copy()
        t0 = time.time()
        R.train(a, ref, data, 5, 0, steps)
        t1 = time.time()
        train(b, dev, data, 5, 0, steps)
        t2 = time.time()
        same = all(np.array_equal(a.m[k], b.m[k]) for k in a.m)
        bad = [k for k in a.m if not np.array_equal(a.m[k], b.m[k])][:5]
        print(f"{arch}: {steps} steps  reference {t1 - t0:.1f}s  on-device {t2 - t1:.1f}s  weights "
              f"{'IDENTICAL' if same else 'DIFFER ' + str(bad)}  fp {a.fingerprint()[:12]} / {b.fingerprint()[:12]}",
              flush=True)
        assert same
        sa, sb = R.score(a, ref, data, 9, 1), score(b, dev, data, 9, 1)
        print(f"{arch}: held-out score reference {sa:,}  on-device {sb:,}  {'IDENTICAL' if sa == sb else 'DIFFER'}")
        assert sa == sb
    print("selftest passed")


def deep(device="cuda", arch="slm-1", steps=8):
    """Longer run from already-trained weights: marks after every step, a smaller learning rate, another seed."""
    dev = Dev(device)
    ref = R.Torch(device) if device != "cpu" else R.CPU()
    data = _tokens(arch, seed=3)
    m0 = R.Model(29, arch)
    train(m0, dev, data, 1, 0, 2)                     # move off the fresh weights first
    a, b = m0.copy(), m0.copy()
    ma = R.train(a, ref, data, 77, 40, steps, every=1, lr_extra=1)
    mb = train(b, dev, data, 77, 40, steps, every=1, lr_extra=1)
    same = ma == mb and all(np.array_equal(a.m[k], b.m[k]) for k in a.m)
    print(f"{arch}: {steps} steps from trained weights, lr/2, fingerprint after every step: "
          f"{'IDENTICAL' if same else 'DIFFER'} ({sum(x == y for x, y in zip(ma, mb))}/{len(ma)} marks match)", flush=True)
    assert same
    sa, sb = R.score(a, ref, data, 4, 2), score(b, dev, data, 4, 2)
    print(f"{arch}: 2-batch held-out score {sa:,} / {sb:,} {'IDENTICAL' if sa == sb else 'DIFFER'}")
    assert sa == sb


def bench(device="cuda", arch="ai-3", steps=2):
    dev = Dev(device)
    data = _tokens(arch)
    m = R.Model(11, arch)
    if device != "cpu":
        torch.cuda.synchronize()
    t = time.time()
    train(m, dev, data, 5, 0, steps)
    if device != "cpu":
        torch.cuda.synchronize()
    print(f"{arch}: {steps} on-device steps {(time.time() - t) / steps:.1f} s/step"
          + (f", peak GPU memory {torch.cuda.max_memory_allocated() / 2**30:.1f} GiB" if device != "cpu" else ""))


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "selftest"
    if cmd == "selftest":
        selftest(sys.argv[2] if len(sys.argv) > 2 else "cuda", tuple(sys.argv[3:]) or ("tok-t1",))
    elif cmd == "deep":
        deep(sys.argv[2] if len(sys.argv) > 2 else "cuda", sys.argv[3] if len(sys.argv) > 3 else "slm-1",
             int(sys.argv[4]) if len(sys.argv) > 4 else 8)
    elif cmd == "bench":
        bench(sys.argv[2] if len(sys.argv) > 2 else "cuda", sys.argv[3] if len(sys.argv) > 3 else "ai-3",
              int(sys.argv[4]) if len(sys.argv) > 4 else 2)
