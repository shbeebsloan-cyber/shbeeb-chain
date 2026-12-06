#!/usr/bin/env python3
"""Merge-mining (auxpow) test for Shbeeb Chain on a two-node local test network.

Acts like a Bitcoin pool that also mines SHBC: asks node A for a Shbeeb block to merge-mine
(createauxblock), puts its hash in the coinbase of a fake Bitcoin parent block, solves the
parent block's proof of work on the CPU, and hands the proof back (submitauxblock).

Checks:
  1. a merge-mined block is accepted and node B downloads it (auxpow headers travel over P2P)
  2. a proof whose parent block is NOT solved is rejected
  3. a proof for the wrong block hash is rejected
  4. normal (non-merge-mined) mining still works on the same chain

Usage: contrib/shbeeb/merge_mining_test.py   (uses a temp folder, deleted afterwards)
Based on Namecoin's test_framework/auxpow.py (MIT, Daniel Kraft).
"""
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time

BIN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "build", "bin")
CHAIN = "-testnet4"  # Shbeeb testnet (real minimum difficulty, so the parent block must really be solved)
NODES = {"a": (19771, 19781), "b": (19772, 19782)}


def dsha(b: bytes) -> bytes:
    return hashlib.sha256(hashlib.sha256(b).digest()).digest()


def cli(node, *args, check=True):
    cmd = [os.path.join(BIN, "shbeeb-cli"), CHAIN, f"-rpcport={NODES[node][1]}",
           "-rpcuser=test", "-rpcpassword=test", *[str(a) for a in args]]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(map(str, args))}: {r.stderr.strip()}")
    return r.stdout.strip() if r.returncode == 0 else ("ERROR: " + r.stderr.strip())


def start(root, node, extra=()):
    p2p, rpc = NODES[node]
    os.makedirs(os.path.join(root, node))
    subprocess.run([os.path.join(BIN, "shbeebd"), CHAIN, f"-datadir={root}/{node}", f"-port={p2p}",
                    f"-rpcport={rpc}", "-rpcuser=test", "-rpcpassword=test", "-listen=1",
                    "-bind=127.0.0.1", "-discover=0", "-dnsseed=0", "-fixedseeds=0", "-daemonwait",
                    *extra], check=True, capture_output=True)


def build_auxpow(aux_hash_hex: str, target_hex: str, solve=True):
    """Fake Bitcoin parent block whose coinbase commits to the Shbeeb block hash."""
    # Merge-mining tag, Shbeeb block hash (big-endian as shown by RPC), merkle size 1, nonce 0.
    script = bytes.fromhex("fabe6d6d") + bytes.fromhex(aux_hash_hex) + struct.pack("<I", 1) + struct.pack("<I", 0)
    vin = b"\x01" + b"\x00" * 32 + b"\xff" * 4 + bytes([len(script)]) + script + b"\xff" * 4
    coinbase = struct.pack("<i", 1) + vin + b"\x00" + b"\x00" * 4  # no outputs, locktime 0
    merkle_root = dsha(coinbase)  # only transaction in the parent block
    target = int.from_bytes(bytes.fromhex(target_hex), "little")  # RPC gives the target bytes little-endian
    header_prefix = struct.pack("<i", 1) + b"\x00" * 32 + merkle_root + struct.pack("<II", int(time.time()), 0x1d00ffff)
    nonce = 0
    while True:
        header = header_prefix + struct.pack("<I", nonce)
        h = dsha(header)
        if not solve or int.from_bytes(h, "little") <= target:
            break
        nonce += 1
    auxpow = (coinbase + h  # CMerkleTx: tx, parent block hash (unused, kept for format)
              + b"\x00"            # coinbase merkle branch: empty (coinbase is the only tx)
              + b"\x00" * 4        # coinbase index
              + b"\x00"            # chain merkle branch: empty (only one merge-mined chain)
              + b"\x00" * 4        # chain index
              + header)            # parent block header
    return auxpow.hex(), nonce


def main():
    sys.stdout.reconfigure(line_buffering=True)
    root = tempfile.mkdtemp(prefix="shbeeb-mm-")
    ok = True
    try:
        start(root, "a")
        start(root, "b", [f"-connect=127.0.0.1:{NODES['a'][0]}"])
        for _ in range(30):
            if int(cli("a", "getconnectioncount")) >= 1:
                break
            time.sleep(1)
        cli("a", "createwallet", "pool")
        addr = cli("a", "-rpcwallet=pool", "getnewaddress")
        print("pool payout address:", addr)

        # 1. merge-mine 3 blocks
        for i in range(3):
            work = json.loads(cli("a", "createauxblock", addr))
            t = time.time()
            auxpow, nonce = build_auxpow(work["hash"], work["_target"])
            res = cli("a", "submitauxblock", work["hash"], auxpow)
            print(f"merge-mined block {work['height']}: chain id {work['chainid']}, parent nonce {nonce}, "
                  f"{time.time() - t:.1f}s, accepted={res}")
            ok &= res == "true"

        best = cli("a", "getbestblockhash")
        hdr = json.loads(cli("a", "getblockheader", best))
        print("tip has auxpow:", "auxpow" in hdr, "| version", hex(hdr["version"]))
        ok &= "auxpow" in hdr
        for _ in range(30):
            if cli("b", "getbestblockhash") == best:
                break
            time.sleep(1)
        synced = cli("b", "getbestblockhash") == best
        print("node B downloaded the merge-mined blocks:", synced, "| height", cli("b", "getblockcount"))
        ok &= synced

        # 2. unsolved parent block must be rejected
        work = json.loads(cli("a", "createauxblock", addr))
        bad, _ = build_auxpow(work["hash"], work["_target"], solve=False)
        res = cli("a", "submitauxblock", work["hash"], bad, check=False)
        print("unsolved parent block rejected:", res != "true", f"({res})")
        ok &= res != "true"

        # 3. proof committing to a different hash must be rejected
        wrong, _ = build_auxpow("11" * 32, work["_target"])
        res = cli("a", "submitauxblock", work["hash"], wrong, check=False)
        print("proof for wrong block rejected:", res != "true", f"({res})")
        ok &= res != "true"

        # 4. normal mining still works
        before = int(cli("a", "getblockcount"))
        cli("a", "generatetoaddress", 2, addr, 1000000000)
        after = int(cli("a", "getblockcount"))
        print(f"normal mining still works: {after - before} blocks")
        ok &= after == before + 2
        print("ALL PASSED" if ok else "SOME CHECKS FAILED")
    finally:
        for n in NODES:
            cli(n, "stop", check=False)
        time.sleep(2)
        shutil.rmtree(root, ignore_errors=True)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
