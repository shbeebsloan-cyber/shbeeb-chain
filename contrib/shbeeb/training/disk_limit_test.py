#!/usr/bin/env python3
"""Training files never fill the disk (-trainingmaxmb, -trainingminfreemb): two regtest nodes, A has the training
text, B fetches it.

  1. B with -trainingmaxmb=1 fetches the small texts (v1, ft-v1: 0.4 MB), not v2 (8 MB), and says why it waits.
  2. B restarted with a free-space floor it can never meet: it fetches nothing more, says why, and deletes a file it
     doesn't need (even a new one) while keeping the ones checking needs.
  3. B restarted with the defaults fetches v2 as well.

  disk_limit_test.py [--bin build/bin]
"""
import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import ptrain          # noqa: E402
from e2e_test import rpc_for_port  # noqa: E402

BASE = 29900


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bin", default=os.path.join(HERE, "..", "..", "..", "build", "bin"))
    a = ap.parse_args()
    root = tempfile.mkdtemp(prefix="shbeeb-disk-")
    procs = {}

    def start(n, i, extra):
        d = os.path.join(root, n)
        os.makedirs(d, exist_ok=True)
        args = [os.path.join(a.bin, "shbeebd"), f"-datadir={d}", "-regtest", f"-rpcport={BASE + 10 * i}",
                f"-port={BASE + 10 * i + 1}", "-printtoconsole=0", "-debug=net", "-natpmp=0", "-listenonion=0",
                "-dnsseed=0"] + extra
        procs[n] = subprocess.Popen(args)
        r = rpc_for_port(d, BASE + 10 * i)
        for _ in range(120):
            try:
                r("getblockcount")
                return r
            except Exception:
                time.sleep(0.5)
        raise AssertionError(f"{n} did not start")

    def stop(n, r):
        r("stop")
        procs.pop(n).wait(timeout=60)

    def wait(cond, what, t=90):
        t0 = time.time()
        while not cond():
            if time.time() - t0 > t:
                raise AssertionError(f"timed out: {what}")
            time.sleep(1)

    try:
        A = start("A", 0, ["-listen=1"])
        for n in ("v1", "ft-v1", "v2"):
            assert A("importtrainingfile", os.path.join(HERE, ptrain.CORPORA[n][0]))["hash"] == ptrain.CORPORA[n][1]
        small = [ptrain.CORPORA[n][1] for n in ("v1", "ft-v1")]
        big = ptrain.CORPORA["v2"][1]
        peer = [f"-connect=127.0.0.1:{BASE + 1}"]

        # 1. a 1 MiB cap
        B = start("B", 1, peer + ["-trainingmaxmb=1"])
        wait(lambda: all(B("gettrainingfile", h)["have"] for h in small), "B fetches the small texts")
        wait(lambda: "-trainingmaxmb" in B("listtrainingfiles")["disk"]["paused"], "B says the cap holds it back")
        time.sleep(10)
        disk = B("listtrainingfiles")["disk"]
        assert not B("gettrainingfile", big)["have"], "v2 (8 MB) is past the 1 MiB cap"
        assert disk["bytes"] <= 1024 * 1024 and disk["max_bytes"] == 1024 * 1024, disk
        print(f"1. -trainingmaxmb=1: fetched {disk['bytes']:,} bytes of text, not the 8 MB file; "
              f"listtrainingfiles says: {disk['paused']}")
        stop("B", B)

        # 2. a free-space floor no disk meets, and a file B doesn't need
        store = os.path.join(root, "B", "regtest", "trainingfiles")
        junk = os.urandom(200_000)
        jh = hashlib.sha256(junk).hexdigest()
        open(os.path.join(store, jh), "wb").write(junk)
        B = start("B", 1, peer + ["-trainingminfreemb=999999999"])
        wait(lambda: not os.path.exists(os.path.join(store, jh)), "B deletes the file nobody needs")
        wait(lambda: "-trainingminfreemb" in B("listtrainingfiles")["disk"]["paused"], "B says the floor holds it back")
        time.sleep(10)
        assert all(B("gettrainingfile", h)["have"] for h in small), "files checking needs stay"
        assert not B("gettrainingfile", big)["have"]
        print(f"2. -trainingminfreemb past the free space: the new, unneeded file was deleted, the needed texts kept, "
              f"nothing fetched; listtrainingfiles says: {B('listtrainingfiles')['disk']['paused']}")
        stop("B", B)

        # 3. defaults
        B = start("B", 1, peer)
        wait(lambda: B("gettrainingfile", big)["have"], "B fetches v2 with the defaults")
        disk = B("listtrainingfiles")["disk"]
        assert disk["max_bytes"] == 100 * 1024 * 1024 * 1024 and disk["min_free_bytes"] == 10 * 1024 * 1024 * 1024 and disk["paused"] == "", disk
        got = hashlib.sha256(open(B("gettrainingfile", big)["path"], "rb").read()).hexdigest()
        assert got == big
        print(f"3. defaults (no cap, keep 10 GiB free): fetched the 8 MB file too ({disk['bytes']:,} bytes on disk)")
        print("PASS")
    finally:
        for p in procs.values():
            p.terminate()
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
