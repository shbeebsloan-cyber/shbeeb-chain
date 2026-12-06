#!/usr/bin/env python3
"""Shbeeb GPU miner (ShbeebHash v1) for a local Shbeeb node.

Runs the matrix-multiply part of ShbeebHash on the graphics card with PyTorch:
  - Mac (Apple GPU, "mps"), NVIDIA ("cuda"), Windows AMD/Intel/NVIDIA via DirectML ("dml",
    pip install torch-directml), or the CPU as a fallback.
Gets work from the node with getblocktemplate and sends solved blocks back with submitblock.

Usage:
  gpu_miner.py --address <shbeeb address> [--testnet4|--regtest] [--rpcport N]
               [--rpcuser U --rpcpassword P | --datadir D] [--device mps|cuda|cpu] [--batch 256] [--blocks N]

Needs: Python 3.9+, numpy, torch (or torch-directml on Windows).
"""
import argparse
import base64
import hashlib
import json
import os
import struct
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import torch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import shbeebhash as sh  # noqa: E402  (reference spec, used for the self-test)

N, K, M = sh.N, sh.K, sh.M
GOLDEN, C1, C2 = np.uint64(sh.GOLDEN), np.uint64(0xBF58476D1CE4E5B9), np.uint64(0x94D049BB133111EB)


# ---------------------------------------------------------------- node RPC
class Node:
    def __init__(self, url, auth):
        self.url, self.auth = url, auth

    def call(self, method, *params):
        body = json.dumps({"jsonrpc": "1.0", "id": "miner", "method": method, "params": list(params)}).encode()
        req = urllib.request.Request(self.url, body, {"Content-Type": "application/json", "Authorization": self.auth})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                out = json.load(r)
        except urllib.error.HTTPError as e:
            out = json.load(e)
        if out.get("error"):
            raise RuntimeError(f"{method}: {out['error'].get('message')}")
        return out["result"]


# ---------------------------------------------------------------- block building
def sha256d(b):
    return hashlib.sha256(hashlib.sha256(b).digest()).digest()


def varint(n):
    if n < 0xfd:
        return bytes([n])
    if n <= 0xffff:
        return b"\xfd" + struct.pack("<H", n)
    if n <= 0xffffffff:
        return b"\xfe" + struct.pack("<I", n)
    return b"\xff" + struct.pack("<Q", n)


def push(data):
    assert len(data) < 0x4c
    return bytes([len(data)]) + data


def script_height(h):
    """CScript() << height, exactly as Bitcoin Core writes it (BIP34)."""
    if 1 <= h <= 16:
        return bytes([0x50 + h])
    out = bytearray()
    while h:
        out.append(h & 0xff)
        h >>= 8
    if out[-1] & 0x80:
        out.append(0)
    return push(bytes(out))


def build_coinbase(tpl, payout_script, extranonce):
    script_sig = script_height(tpl["height"]) + push(struct.pack("<Q", extranonce)) + push(b"/shbeeb-gpu/")
    vin = varint(1) + b"\x00" * 32 + b"\xff" * 4 + varint(len(script_sig)) + script_sig + b"\xff" * 4
    outs = [struct.pack("<q", tpl["coinbasevalue"]) + varint(len(payout_script)) + payout_script]
    commitment = tpl.get("default_witness_commitment")
    if commitment:
        c = bytes.fromhex(commitment)
        outs.append(struct.pack("<q", 0) + varint(len(c)) + c)
    vout = varint(len(outs)) + b"".join(outs)
    version, locktime = struct.pack("<i", 2), struct.pack("<I", 0)
    no_witness = version + vin + vout + locktime
    with_witness = version + b"\x00\x01" + vin + vout + varint(1) + varint(32) + b"\x00" * 32 + locktime
    return no_witness, (with_witness if commitment else no_witness)


def merkle_root(txids):
    layer = list(txids)
    while len(layer) > 1:
        if len(layer) % 2:
            layer.append(layer[-1])
        layer = [sha256d(layer[i] + layer[i + 1]) for i in range(0, len(layer), 2)]
    return layer[0]


def target_from_bits(bits):
    exp, mant = bits >> 24, bits & 0x007FFFFF
    return mant << (8 * (exp - 3)) if exp > 3 else mant >> (8 * (3 - exp))


# ---------------------------------------------------------------- ShbeebHash on the GPU
def expand_batch(seeds_u64, count):
    """Rows of `count` int8 values in [-64, 63], one row per 64-bit seed (same as shbeebhash.expand)."""
    i = np.arange(1, (count + 7) // 8 + 1, dtype=np.uint64)[None, :]
    with np.errstate(over="ignore"):
        z = seeds_u64[:, None] + i * GOLDEN
        z = (z ^ (z >> np.uint64(30))) * C1
        z = (z ^ (z >> np.uint64(27))) * C2
        z = z ^ (z >> np.uint64(31))
    b = np.ascontiguousarray(z.astype("<u8")).view(np.uint8)[:, :count]
    return (b & 0x7F).astype(np.float32) - 64.0


def expand_batch_int8(seeds_u64, count):
    """Like expand_batch, as int8 (1 byte per value, so uploads to the GPU are 4x smaller)."""
    i = np.arange(1, (count + 7) // 8 + 1, dtype=np.uint64)[None, :]
    with np.errstate(over="ignore"):
        z = seeds_u64[:, None] + i * GOLDEN
        z = (z ^ (z >> np.uint64(30))) * C1
        z = (z ^ (z >> np.uint64(27))) * C2
        z = z ^ (z >> np.uint64(31))
    b = np.ascontiguousarray(z.astype("<u8")).view(np.uint8)[:, :count]
    return (b & 0x7F).astype(np.int8) - np.int8(64)


def seed64(d):
    a, b, c, e = struct.unpack("<4Q", d)
    return a ^ b ^ c ^ e


def _s64(x):
    return x - (1 << 64) if x >= 1 << 63 else x


T_GOLDEN, T_C1, T_C2 = _s64(sh.GOLDEN), _s64(0xBF58476D1CE4E5B9), _s64(0x94D049BB133111EB)


def _lsr(z, s):
    """Logical right shift on int64 tensors (torch only has arithmetic shift)."""
    return (z >> s) & ((1 << (64 - s)) - 1)


def expand_torch(seeds, count):
    """Same as expand_batch, computed on the device. seeds: int64 tensor (bit pattern of the uint64 seeds)."""
    i = torch.arange(1, (count + 7) // 8 + 1, dtype=torch.int64, device=seeds.device)[None, :]
    z = seeds[:, None] + i * T_GOLDEN  # int64 math wraps like uint64
    z = (z ^ _lsr(z, 30)) * T_C1
    z = (z ^ _lsr(z, 27)) * T_C2
    z = z ^ _lsr(z, 31)
    b = z.contiguous().view(torch.uint8)[:, :count]  # little-endian bytes
    return (b & 0x7F).to(torch.float32) - 64.0


def make_device(name):
    if name == "dml":  # AMD/Intel/NVIDIA on Windows through DirectML (pip install torch-directml)
        import torch_directml
        return torch_directml.device()
    return torch.device(name)


class Hasher:
    def __init__(self, device, gpu_expand=True, threads=None):
        self.device = make_device(device)
        # numpy and hashlib release the GIL on big arrays, so CPU-side work spreads over threads
        self.threads = threads or os.cpu_count() or 4
        self.pool = ThreadPoolExecutor(self.threads)
        self.gpu_expand = gpu_expand  # make A on the device; falls back to numpy if the device can't
        if device == "cuda":
            torch.backends.cuda.matmul.allow_tf32 = False  # TF32 would round; ShbeebHash needs exact float32
        torch.set_float32_matmul_precision("highest")

    def set_template(self, prefix76):
        B = expand_batch(np.array([seed64(sha256d(prefix76))], dtype=np.uint64), K * M).reshape(K, M)
        self.B = torch.from_numpy(B).to(self.device)

    def low_bytes(self, headers):
        """For a list of 80-byte headers sharing the same first 76 bytes: low byte of every C value."""
        seeds = np.array([seed64(sha256d(h)) for h in headers], dtype=np.uint64)
        if self.gpu_expand:
            A = expand_torch(torch.from_numpy(seeds.view(np.int64)).to(self.device), N * K)
        else:
            parts = np.array_split(seeds, min(self.threads, len(seeds)))
            A8 = np.concatenate(list(self.pool.map(lambda p: expand_batch_int8(p, N * K), parts)))
            A = torch.from_numpy(A8).to(self.device).to(torch.float32)
        C = torch.matmul(A.reshape(len(headers), N, K), self.B)  # exact: every value is an integer below 2^22
        low = C - 256.0 * torch.floor(C / 256.0)  # low byte (two's complement), exact in float32
        return low.to(torch.uint8).cpu().numpy()

    def find(self, headers, target):
        """Returns the first header whose ShbeebHash meets the target, or None."""
        lows = self.low_bytes(headers)

        def scan(rng):
            for i in rng:
                pw = sha256d(headers[i] + hashlib.sha256(lows[i].tobytes()).digest())
                if int.from_bytes(pw, "little") <= target:
                    return i
            return None

        step = (len(headers) + self.threads - 1) // self.threads
        for hit in self.pool.map(scan, [range(i, min(i + step, len(headers))) for i in range(0, len(headers), step)]):
            if hit is not None:
                return headers[hit]
        return None


def passes_self_test(hasher):
    """Checks a batch of headers against the reference."""
    prefix = bytes(range(76))
    headers = [prefix + struct.pack("<I", n) for n in (0, 1, 77, 2**32 - 1)]
    try:
        hasher.set_template(prefix)
        lows = hasher.low_bytes(headers)
    except Exception as e:  # e.g. a device without 64-bit integer ops
        print(f"  ({type(e).__name__}: {str(e)[:120]})", flush=True)
        return False
    return all(sha256d(h + hashlib.sha256(low.tobytes()).digest()) == sh.pow_hash(h) for h, low in zip(headers, lows))


def self_test(hasher):
    if passes_self_test(hasher):
        return
    print("  making tables on the device failed the self-test; making them on the CPU instead", flush=True)
    hasher.gpu_expand = False
    if not passes_self_test(hasher):
        sys.exit("self-test FAILED: this device does not compute ShbeebHash exactly")


# ---------------------------------------------------------------- main loop
def default_datadir():
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/Shbeeb")
    if sys.platform == "win32":
        return os.path.join(os.environ["LOCALAPPDATA"], "Shbeeb")
    return os.path.expanduser("~/.shbeeb")


def default_device():
    if torch.backends.mps.is_available():
        return "mps"
    if torch.cuda.is_available():
        return "cuda"
    try:
        import torch_directml  # noqa: F401
        return "dml"
    except ImportError:
        return "cpu"



def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--address", required=True)
    net = ap.add_mutually_exclusive_group()
    net.add_argument("--testnet4", action="store_true")
    net.add_argument("--regtest", action="store_true")
    ap.add_argument("--rpchost", default="127.0.0.1")
    ap.add_argument("--rpcport", type=int)
    ap.add_argument("--rpcuser")
    ap.add_argument("--rpcpassword")
    ap.add_argument("--datadir", help="read the .cookie file from here instead of --rpcuser/--rpcpassword")
    ap.add_argument("--device", default=default_device(), help="mps (Mac), cuda (NVIDIA), dml (Windows AMD/Intel/NVIDIA), cpu")
    ap.add_argument("--batch", type=int, default=1024)
    ap.add_argument("--blocks", type=int, default=0, help="stop after this many blocks (0 = forever)")
    a = ap.parse_args()

    port = a.rpcport or (19743 if a.regtest else 19732 if a.testnet4 else 9732)
    if a.rpcuser:
        creds = f"{a.rpcuser}:{a.rpcpassword}"
    else:
        sub = "regtest" if a.regtest else "testnet4" if a.testnet4 else ""
        datadir = a.datadir or default_datadir()
        creds = open(os.path.join(datadir, sub, ".cookie")).read().strip()
    node = Node(f"http://{a.rpchost}:{port}/", "Basic " + base64.b64encode(creds.encode()).decode())
    payout = bytes.fromhex(node.call("validateaddress", a.address)["scriptPubKey"])

    hasher = Hasher(a.device)
    self_test(hasher)
    where = "on the device" if hasher.gpu_expand else "on the CPU"
    print(f"device {a.device}: self-test passed (matches the ShbeebHash reference; tables made {where})", flush=True)

    found, extranonce, hashes, t0 = 0, 0, 0, time.time()
    while not a.blocks or found < a.blocks:
        tpl = node.call("getblocktemplate", {"rules": ["segwit"]})
        extranonce += 1
        cb_txid_bytes, cb_full = build_coinbase(tpl, payout, extranonce)
        txids = [sha256d(cb_txid_bytes)] + [bytes.fromhex(t["txid"])[::-1] for t in tpl["transactions"]]
        bits, ntime = int(tpl["bits"], 16), max(tpl["curtime"], tpl["mintime"])
        target = target_from_bits(bits)
        prefix = (struct.pack("<i", tpl["version"]) + bytes.fromhex(tpl["previousblockhash"])[::-1]
                  + merkle_root(txids) + struct.pack("<II", ntime, bits))
        hasher.set_template(prefix)
        started, solved = time.time(), None
        for start in range(0, 2**32, a.batch):
            headers = [prefix + struct.pack("<I", n) for n in range(start, min(start + a.batch, 2**32))]
            solved = hasher.find(headers, target)
            hashes += len(headers)
            if solved or time.time() - started > 15:  # refresh work so new transactions and blocks get picked up
                break
        if solved:
            block = solved + varint(1 + len(tpl["transactions"])) + cb_full + b"".join(bytes.fromhex(t["data"]) for t in tpl["transactions"])
            res = node.call("submitblock", block.hex())
            rate = hashes / (time.time() - t0)
            if res is None:
                found += 1
                print(f"block {tpl['height']} accepted  id {sha256d(solved)[::-1].hex()[:16]}…  "
                      f"{rate:,.0f} hashes/s on {a.device}", flush=True)
            else:
                print(f"block {tpl['height']} rejected: {res}", flush=True)


if __name__ == "__main__":
    main()
