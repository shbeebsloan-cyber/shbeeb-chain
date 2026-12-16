#!/usr/bin/env python3
"""Delta transport (DELTA-AND-EXPERTS.md part A) on three regtest nodes, A - S - B (A and B only reach S).

  0. Unit: delta records rebuild their target exactly for every model size, a record applied to the wrong base is
     refused, and a participant whose delta is bad or missing falls back to the full file.
  1. A posts a commit whose url names a delta manifest ("p2p delta:<hash>:<size>"); its checkpoints and their
     delta records exist only on A.
  2. S and B fetch the manifest and the delta of each checkpoint they need, and hold off on the full checkpoints
     (BLOB_LATER_DELAY): after a minute neither has downloaded the full final checkpoint.
  3. B rebuilds the final checkpoint from the starting model and its delta, exactly (fingerprint), and shares it
     whole from its own node.

  delta_test.py [--bin build/bin]
"""
import argparse
import hashlib
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import participant as part  # noqa: E402
import protocol as P   # noqa: E402
import ptrain          # noqa: E402
from e2e_test import rpc_for_port  # noqa: E402

BASE = 29900


def unit():
    rng = np.random.default_rng(7)
    for arch in ("byte-v1", "byte-v2", "tok-t1"):
        a = ptrain.Model("delta-test", arch)
        b = a.copy()
        for k in b.m:
            b.m[k] = (b.m[k].astype(np.int64) + rng.integers(-4000, 4000, b.m[k].shape)).astype(b.m[k].dtype)
        rec = ptrain.delta_record(a, b)
        assert ptrain.delta_header(rec) == (a.fingerprint(), b.fingerprint())
        assert ptrain.to_bytes(ptrain.apply_delta(a, rec)) == ptrain.to_bytes(b)
        for wrong in (b, ptrain.Model("other", arch)):
            try:
                ptrain.apply_delta(wrong, rec)
                raise SystemExit("a delta applied to the wrong base was accepted")
            except AssertionError:
                pass
        bad = rec[:-20] + bytes(20)
        try:
            ptrain.apply_delta(a, bad)
            raise SystemExit("a corrupt delta was accepted")
        except Exception:
            pass
        print(f"0. {arch}: delta {len(rec) / 1e6:.2f} MB vs checkpoint {ptrain.checkpoint_size(arch) / 1e6:.2f} MB "
              "rebuilds it exactly; wrong base and corrupt deltas refused")
    url = "p2p delta:" + "ab" * 32 + ":360"
    assert P.delta_manifest(url, 10) == ("ab" * 32, 360) and P.delta_manifest(url, 9) is None
    assert P.delta_manifest("p2p", 10) is None and P.delta_manifest("p2p delta:" + "AB" * 32 + ":360", 10) is None

    # a participant falls back to the full file when the delta is bad
    base, target = ptrain.Model("u0", "byte-v1"), ptrain.Model("u1", "byte-v1")
    fake = ptrain.delta_record(base, ptrain.Model("u2", "byte-v1"))   # rebuilds the wrong model

    class Store:
        def get_pieced(self, fp, size, wait=None):
            return fake

        def get(self, fp, urls=(), wait=None):
            assert fp == target.fingerprint()
            return target

        def put(self, m):
            raise AssertionError("a bad rebuild must not be shared")

    p = part.Participant.__new__(part.Participant)
    p.rpc = lambda *a: {"have": False}
    p.store, p._bases, p.rebuilt = Store(), {base.fingerprint(): base}, 0
    p._deltas = {target.fingerprint(): ("cd" * 32, 36, base.fingerprint())}
    assert p._get(target.fingerprint(), 1).fingerprint() == target.fingerprint() and p.rebuilt == 0
    print("0. a delta that doesn't rebuild its checkpoint is ignored; the full file is used instead")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bin", default=os.path.join(HERE, "..", "..", "..", "build", "bin"))
    a = ap.parse_args()
    unit()
    root = tempfile.mkdtemp(prefix="shbeeb-delta-")
    procs, rpcs = [], {}
    try:
        for i, n in enumerate(("A", "S", "B")):
            d = os.path.join(root, n)
            os.makedirs(d)
            args = [os.path.join(a.bin, "shbeebd"), f"-datadir={d}", "-regtest", f"-rpcport={BASE + 10 * i}",
                    f"-port={BASE + 10 * i + 1}", "-fallbackfee=0.0001", "-printtoconsole=0", "-natpmp=0",
                    "-listenonion=0", "-dnsseed=0"]
            args += ["-listen=1"] if n == "S" else [f"-connect=127.0.0.1:{BASE + 11}"]
            procs.append(subprocess.Popen(args))
            rpcs[n] = rpc_for_port(d, BASE + 10 * i)
        for r in rpcs.values():
            for _ in range(120):
                try:
                    r("getblockcount")
                    break
                except Exception:
                    time.sleep(0.5)
        A, S, B = rpcs["A"], rpcs["S"], rpcs["B"]

        def wait(cond, what, t=120):
            t0 = time.time()
            while not cond():
                if time.time() - t0 > t:
                    raise AssertionError(f"timed out: {what}")
                time.sleep(1)

        wait(lambda: S("getconnectioncount") == 2, "A and B connect to S")
        for n in ("v1", "ft-v1"):
            A("importtrainingfile", os.path.join(HERE, ptrain.CORPORA[n][0]))
        A("createwallet", "w")
        aw = rpc_for_port(os.path.join(root, "A"), BASE, "w")
        A("generatetoaddress", 110, aw("getnewaddress"), 1000000)
        L = P.PARAMS["regtest"]["L"]
        h = A("getblockcount")
        if h % L >= L // 2 - 2:
            A("generatetoaddress", L - h % L, aw("getnewaddress"), 1000000)
        e = (A("getblockcount") + 1) // L

        # 1. A's commit: checkpoints and their deltas from the starting model, via the participant's own Store
        store = part.Store(os.path.join(root, "store-A"), A, wait=5)
        start = ptrain.Model(P.GENESIS_MODEL_SEED)
        base = start.fingerprint()
        store.put(start)
        model, fps, records = start.copy(), [], []
        rng = np.random.default_rng(1)
        for s in range(P.PARAMS["regtest"]["STEPS"] // P.PARAMS["regtest"]["SLICE"]):
            for k in model.m:   # stand-in training: small changes to every weight
                model.m[k] = (model.m[k] + rng.integers(-300, 300, model.m[k].shape)).astype(model.m[k].dtype)
            fps.append(store.put(model))
            records.append(store.put_pieced(ptrain.delta_record(start, model)))
        manifest = b"".join(bytes.fromhex(x) + struct.pack("<I", n) for x, n in records)
        mfp = hashlib.sha256(manifest).hexdigest()
        assert store._import(manifest, mfp) == mfp
        url = f"p2p delta:{mfp}:{len(manifest)}"
        assert P.delta_manifest(url, len(fps)) == (mfp, len(manifest))
        payload = P.encode_commit(e, base, fps, url, ["00" * 32] * len(fps))
        raw = aw("createrawtransaction", [], [{"data": payload.hex()}, {aw("getnewaddress"): P.MIN_TICKET / P.COIN}])
        funded = aw("fundrawtransaction", raw, {"changePosition": 2})
        txid = aw("sendrawtransaction", aw("signrawtransactionwithwallet", funded["hex"])["hex"])
        A("generatetoaddress", 1, aw("getnewaddress"), 1000000)
        wait(lambda: B("getblockcount") == A("getblockcount"), "B syncs")
        assert [c["txid"] for c in B("gettraininginfo", e)["commits"]] == [txid]
        full, final_rec = ptrain.checkpoint_size(start.arch), records[-1]
        rec_bytes = sum(len(open(A("gettrainingfile", x)["path"], "rb").read())
                        for x, _ in ptrain.parse_index(open(A("gettrainingfile", final_rec[0])["path"], "rb").read()))
        print(f"1. A committed {len(fps)} checkpoints with a delta manifest in the url; the final checkpoint's delta is "
              f"{rec_bytes / 1e6:.2f} MB against {full / 1e6:.2f} MB whole")

        # 2. S and B fetch the manifest and the final's delta, and hold off on the full final checkpoint
        t0 = time.time()

        def has_delta(r):
            if not r("gettrainingfile", mfp)["have"] or not r("gettrainingfile", final_rec[0])["have"]:
                return False
            idx = ptrain.parse_index(open(r("gettrainingfile", final_rec[0])["path"], "rb").read())
            return all(r("gettrainingfile", x)["have"] for x, _ in idx)
        A("generatetoaddress", 1, aw("getnewaddress"), 1000000)   # a new tip makes nodes update what they want
        try:
            wait(lambda: has_delta(S) and has_delta(B), "S and B fetch the manifest and the final checkpoint delta", 120)
        except AssertionError:
            print("manifest", mfp[:12], "final", fps[-1][:12], "rec", final_rec[0][:12])
            for x in S("listtrainingfiles")["files"]: print("  S", x["hash"][:12], x["size"], x["have"], x.get("received"))
            raise
        print(f"2. S and B fetched the manifest and the final checkpoint's delta in {time.time() - t0:.1f}s")
        time.sleep(max(0, 60 - (time.time() - t0)))
        A("generatetoaddress", 1, aw("getnewaddress"), 1000000)
        time.sleep(10)
        assert not S("gettrainingfile", fps[-1])["have"] and not B("gettrainingfile", fps[-1])["have"]
        listed = {x["hash"]: x for x in B("listtrainingfiles")["files"]}
        assert fps[-1] in listed and listed[fps[-1]]["received"] == 0
        print("   a minute later neither has downloaded the full final checkpoint (held back while a delta exists)")

        # 3. B's trainer rebuilds it from the delta and shares it whole
        pb = part.Participant.__new__(part.Participant)
        pb.rpc, pb.ledger = B, P.Ledger(B)
        pb.store = part.Store(os.path.join(root, "store-B"), B, wait=30)
        pb._deltas, pb._manifests, pb._bases, pb.rebuilt = {}, set(), {}, 0
        t0 = time.time()
        got = pb._get(fps[-1], wait=30)
        assert got.fingerprint() == fps[-1] and pb.rebuilt == 1, pb.rebuilt
        assert B("gettrainingfile", fps[-1])["have"]
        print(f"3. B rebuilt the final checkpoint from the starting model and its delta in {time.time() - t0:.1f}s "
              "(fingerprint matches) and its node now shares it whole")
        print("PASS")
    finally:
        for r in rpcs.values():
            try:
                r("stop")
            except Exception:
                pass
        for p in procs:
            try:
                p.wait(timeout=60)
            except Exception:
                p.kill()
        if os.environ.get("KEEP"):
            print("kept", root)
        else:
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
