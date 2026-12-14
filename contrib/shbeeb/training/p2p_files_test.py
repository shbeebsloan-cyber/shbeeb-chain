#!/usr/bin/env python3
"""Peer-to-peer training files, no server: three regtest nodes, A - S - B (A and B never connect to each other,
like two home computers that can only reach a public node).

  1. A brings the training text (importtrainingfile); S and B fetch it automatically.
  2. A posts a training commit whose checkpoints only A has; once it is in a block, S and B fetch every checkpoint
     it points to (B through S), checked against the fingerprints on chain.
  3. A file nobody needs is not fetched.
  4. A big checkpoint (tok-t2) travels as pieces: asked for its fingerprint (the piece index), a node fetches the
     index and then every piece it lists.

  p2p_files_test.py [--bin build/bin]
"""
import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import protocol as P   # noqa: E402
import ptrain          # noqa: E402
from e2e_test import rpc_for_port  # noqa: E402

BASE = 29800


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bin", default=os.path.join(HERE, "..", "..", "..", "build", "bin"))
    a = ap.parse_args()
    root = tempfile.mkdtemp(prefix="shbeeb-p2p-")
    procs, rpcs = [], {}
    names = ("A", "S", "B")
    try:
        for i, n in enumerate(names):
            d = os.path.join(root, n)
            os.makedirs(d)
            args = [os.path.join(a.bin, "shbeebd"), f"-datadir={d}", "-regtest", f"-rpcport={BASE + 10 * i}",
                    f"-port={BASE + 10 * i + 1}", "-fallbackfee=0.0001", "-printtoconsole=0", "-debug=net", "-natpmp=0", "-listenonion=0", "-dnsseed=0"]
            if n != "S":
                args += [f"-connect=127.0.0.1:{BASE + 11}"]        # only to S
            else:
                args += ["-listen=1"]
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
        assert A("getconnectioncount") == 1 and B("getconnectioncount") == 1
        texts = [ptrain.CORPORA[n][1] for n in ("v1", "ft-v1")]
        for n in ("v1", "ft-v1"):
            assert A("importtrainingfile", os.path.join(HERE, ptrain.CORPORA[n][0]))["hash"] == ptrain.CORPORA[n][1]
        t0 = time.time()
        wait(lambda: all(B("gettrainingfile", h)["have"] for h in texts), "B fetches the training text through S")
        print(f"1. training text: A had it, B fetched it through S in {time.time() - t0:.1f}s (A and B not connected)")
        for h in texts:   # the copy is exact
            assert ptrain.hashlib.sha256(open(B("gettrainingfile", h)["path"], "rb").read()).hexdigest() == h

        # 2. a commit pointing to checkpoints only A has
        A("createwallet", "w")
        aw = rpc_for_port(os.path.join(root, "A"), BASE, "w")
        A("generatetoaddress", 110, aw("getnewaddress"), 1000000)
        L = P.PARAMS["regtest"]["L"]
        h = A("getblockcount")
        if h % L >= L // 2 - 2:                                   # get to the start of a round's commit window
            A("generatetoaddress", L - h % L, aw("getnewaddress"), 1000000)
        e = (A("getblockcount") + 1) // L
        model = ptrain.Model(P.GENESIS_MODEL_SEED)
        base = model.fingerprint()
        store = os.path.join(root, "ckpt")
        os.makedirs(store)

        def put(m):
            path = os.path.join(store, m.fingerprint())
            open(path, "wb").write(ptrain.to_bytes(m))
            assert A("importtrainingfile", path)["hash"] == m.fingerprint()

        put(model)
        fps = []
        for s in range(P.PARAMS["regtest"]["STEPS"] // P.PARAMS["regtest"]["SLICE"]):
            model.m["W2"][0, s] += 1 << 8                         # stand-in checkpoints (only fingerprints matter here)
            put(model)
            fps.append(model.fingerprint())
        payload = P.encode_commit(e, base, fps, "p2p", ["00" * 32] * len(fps))
        raw = aw("createrawtransaction", [], [{"data": payload.hex()}, {aw("getnewaddress"): P.MIN_TICKET / P.COIN}])
        funded = aw("fundrawtransaction", raw, {"changePosition": 2})
        txid = aw("sendrawtransaction", aw("signrawtransactionwithwallet", funded["hex"])["hex"])
        # Files nobody has (withheld, or not spread yet) must not hold up the ones a peer does have: S and B are
        # asked for 60 of them first (on main, round 105 and 106's starting checkpoints took 1-2 hours behind such).
        for r in (S, B):
            for i in range(60):
                r("fetchtrainingfile", os.urandom(32).hex(), len(ptrain.to_bytes(model)))
        A("generatetoaddress", 1, aw("getnewaddress"), 1000000)
        wait(lambda: B("getblockcount") == A("getblockcount"), "B syncs")
        info = B("gettraininginfo", e)
        assert [c["txid"] for c in info["commits"]] == [txid], info
        t0 = time.time()
        # Nodes fetch what checking uses (the starting model and each commit's final checkpoint, plus checked slices'
        # starts once checkers are assigned); the other slice checkpoints stay with the trainer's node unless asked for.
        need = [base, fps[-1]]
        wait(lambda: all(B("gettrainingfile", f)["have"] and S("gettrainingfile", f)["have"] for f in need),
             "S and B fetch the starting model and the commit's final checkpoint", 90)
        print(f"2. a commit pointing to {len(fps)} checkpoints that only A had: S and B fetched the starting model and "
              f"the final checkpoint ({len(need) * len(ptrain.to_bytes(model)) / 1e6:.1f} MB) in {time.time() - t0:.1f}s")
        for f in need:
            m = ptrain.from_bytes(open(B("gettrainingfile", f)["path"], "rb").read())
            assert m.fingerprint() == f
        print("   every copy matches its on-chain fingerprint")
        time.sleep(10)
        skipped = [f for f in fps[:-1] if not B("gettrainingfile", f)["have"] and not S("gettrainingfile", f)["have"]]
        assert len(skipped) == len(fps) - 1, (len(skipped), len(fps))
        print(f"   the other {len(skipped)} slice checkpoints were not downloaded (only checked slices are)")
        listed = {x["hash"]: x for x in B("listtrainingfiles")["files"]}
        assert all(listed[f]["have"] for f in need + texts)
        alist = {x["hash"]: x for x in A("listtrainingfiles")["files"]}
        assert all(alist[f]["have"] for f in fps), "the trainer's node keeps all its checkpoints"
        print("   A, the trainer's node, keeps all of them to serve checkers and auditors")
        assert all(alist[f]["own"] for f in fps) and not any(listed[f]["own"] for f in need), "own = imported here"
        # S and B are on 127.0.0.1, which never counts as an outside network
        assert all(alist[f]["requested_groups"] == 0 and alist[f]["served_bytes"] == 0 for f in fps)
        print("   A marks them as its own; local peers don't count toward its upload report")

        # 3. a file nobody points to stays where it is
        extra = os.path.join(store, "extra")
        open(extra, "wb").write(b"not part of training")
        hx = A("importtrainingfile", extra)["hash"]
        time.sleep(10)
        assert not B("gettrainingfile", hx)["have"] and hx not in listed
        print("3. a file no commit points to is not copied around")

        # 4. a big checkpoint (tok-t2, ~252 MB) travels as pieces named by a small index (its fingerprint)
        big = ptrain.Model(P.MODEL_SEEDS["tok-t2"], "tok-t2")
        fp = big.fingerprint()
        assert fp == P.init_fp("tok-t2")
        data = ptrain.to_bytes(big)
        parts = ptrain.pieces(data)
        for i, piece in enumerate(parts + [ptrain.index_bytes(data)]):
            path = os.path.join(store, f"big{i}")
            open(path, "wb").write(piece)
            A("importtrainingfile", path)
            os.remove(path)
        del data, big
        assert A("gettrainingfile", fp)["size"] == ptrain.node_size("tok-t2") == 36 * len(parts)
        t0 = time.time()
        for r in (S, B):
            r("fetchtrainingfile", fp, ptrain.node_size("tok-t2"), True)
        index = None

        def got_all():
            nonlocal index
            if not B("gettrainingfile", fp)["have"]:
                return False
            index = ptrain.parse_index(open(B("gettrainingfile", fp)["path"], "rb").read())
            return all(B("gettrainingfile", h)["have"] for h, _ in index)
        wait(got_all, "B fetches the index, then every piece, through S", 1200)
        joined = b"".join(open(B("gettrainingfile", h)["path"], "rb").read() for h, _ in index)
        assert ptrain.from_bytes(joined).fingerprint() == fp
        print(f"4. a {len(joined) / 1e6:.0f} MB tok-t2 checkpoint that only A had: B fetched its index and "
              f"{len(index)} pieces through S in {time.time() - t0:.0f}s; joined, they match the fingerprint")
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
