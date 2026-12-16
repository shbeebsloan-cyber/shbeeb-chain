#!/usr/bin/env python3
"""Part B (DELTA-AND-EXPERTS.md) compressed finals on a private regtest chain, node rules vs the reference.

Regtest compresses from phase 0 (CPHASE 0), so the small byte model stands in for tok-t2. Four trainers; merging and
v4 from round FIRST, compressed finals from round C = FIRST + 1.
  round FIRST:  finals are the raw training result; their delta records are codec 1
  round C:      every final is base + Q(result - base) (ptrain.compress, 4 bits); its delta record is codec 2 (4-bit
                packed) and rebuilds the final exactly; checkers replay the last slice, apply Q, and pass it
  round C + 1:  olive runs an old trainer that commits the raw result: replaying her last slice under the rule FAILs,
                while the same check of an honest commit passes
Each round: gettraininginfo (models, accepted, merge) must equal the reference.

  compress_test.py [--bin build/bin]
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
sys.path.insert(0, os.path.join(HERE, ".."))
import e2e_test as E            # noqa: E402
import participant as part      # noqa: E402
import protocol as P            # noqa: E402
import ptrain                   # noqa: E402

NAMES = ("alice", "bob", "carol", "dave", "olive")
FIRST = 10                      # first round anyone trains (regtest L = 12: wallets need coins first)
C = FIRST + 1                   # first compressed round


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bin", default=os.path.join(HERE, "..", "..", "..", "build", "bin"))
    ap.add_argument("--keep", action="store_true")
    a = ap.parse_args()
    L = P.PARAMS["regtest"]["L"]
    P.PARAMS["regtest"]["MERGE"] = FIRST * L
    P.PARAMS["regtest"]["FALLBACK"] = FIRST * L
    P.PARAMS["regtest"]["COMPRESS"] = C * L
    d = tempfile.mkdtemp(prefix="shbeeb-compress-")
    rpc = E.rpc_for(d)
    node = subprocess.Popen([os.path.join(a.bin, "shbeebd"), f"-datadir={d}", "-regtest", f"-rpcport={E.RPCPORT}",
                             f"-port={E.P2PPORT}", "-listen=0", "-fallbackfee=0.0001", "-printtoconsole=0",
                             f"-testactivationheight=trainingmerge@{FIRST * L}",
                             f"-testactivationheight=trainingfallback@{FIRST * L}",
                             f"-testactivationheight=trainingcompress@{C * L}"])
    try:
        for _ in range(120):
            try:
                rpc("getblockcount")
                break
            except Exception:
                time.sleep(0.5)
        for w in ("miner",) + NAMES:
            rpc("createwallet", w)
        miner = E.rpc_for(d, "miner")
        miner_script = bytes.fromhex(miner("getaddressinfo", miner("getnewaddress"))["scriptPubKey"])
        ledger = P.Ledger(rpc)
        p = ledger.p
        mine_to = lambda h: E.mine(rpc, ledger, miner_script, h - rpc("getblockcount"), True)  # noqa: E731
        mine_to(108)
        for w in NAMES:
            miner("sendtoaddress", E.rpc_for(d, w)("getnewaddress"), 10)
        mine_to(FIRST * L - 1)
        for name in {"v1", "ft-v1"}:                     # phase 0 and, if the schedule moves on, phase 1
            rpc("importtrainingfile", os.path.join(HERE, ptrain.CORPORA[name][0]))
        people = {w: part.Participant(w, E.rpc_for(d, w), part.Store(os.path.join(d, "store-" + w), rpc, wait=30))
                  for w in NAMES}
        rule = rpc("gettraininginfo", FIRST - 1)["schedule_rule"]
        assert rule["compress_height"] == C * L and rule["compress_phase"] == 0, rule
        assert not P.compress_on(FIRST, p, 0) and P.compress_on(C, p, 0)
        alice = people["alice"]

        def final_record(info, t):
            """(codec, size) of commit t's final's delta record, after checking it rebuilds the final exactly."""
            fp = info["commits"][t]["fps"][-1]
            alice._learn_deltas()
            h, size, base_fp = alice._deltas[fp]
            rec = alice.store.get_pieced(h, size)
            assert ptrain.apply_delta(alice.model(base_fp), rec).fingerprint() == fp
            return rec[70], len(rec)

        def run_round(e, order, old=()):
            """Train in `order`; `old`: trainers running a build without part B (they commit the raw result)."""
            mine_to(e * L - 1)
            names = {}
            for w in order:
                if w in old:
                    real = ptrain.compress
                    ptrain.compress = lambda base, result, seed, bits=4: result
                try:
                    names[people[w].train_and_commit(e)] = w
                finally:
                    if w in old:
                        ptrain.compress = real
            mine_to(e * L + L // 2)
            for w in order:
                if w not in old:
                    people[w].check(e)
            mine_to((e + 1) * L - 1)
            info = ledger.round(e)
            nv = rpc("gettraininginfo", e)
            assert nv["base_model"] == info["base"] and nv["next_model"] == info["canonical"], (nv, info["canonical"])
            assert nv["accepted"] == info["accepted"], (nv["accepted"], info["accepted"])
            assert nv.get("next_merged_from", []) == info["merged"], (nv.get("next_merged_from"), info["merged"])
            mine_to((e + 1) * L)            # pays this round's accepted trainers: node template = reference
            print(f"round {e}: accepted {sorted(names[t] for t in info['accepted'])}")
            return info, names

        honest = ("alice", "bob", "carol", "dave")
        # ---- before part B: raw finals, codec 1 records
        info0, _ = run_round(FIRST, honest)
        assert len(info0["accepted"]) == 4
        raw = [final_record(info0, t) for t in info0["accepted"]]
        assert all(c == 1 for c, _ in raw), raw

        # ---- part B: compressed finals, codec 2 records, checked by replay + Q
        info1, names1 = run_round(C, honest)
        assert len(info1["accepted"]) == 4, "every compressed final replays and passes its checks"
        base = alice.model(info1["base"])
        for t in info1["accepted"]:
            final = alice.model(info1["commits"][t]["fps"][-1])
            again = ptrain.compress(base, final.copy(), "anything")
            assert again.fingerprint() == final.fingerprint(), "Q of a compressed final changes nothing"
        packed = [final_record(info1, t) for t in info1["accepted"]]
        assert all(c == 2 for c, _ in packed), packed
        print(f"  finals' delta records: raw ~{sum(n for _, n in raw) // 4:,} bytes, "
              f"compressed ~{sum(n for _, n in packed) // 4:,} bytes (4-bit packed, rebuilt exactly)")

        # ---- an old trainer (no part B) commits a raw final: its last slice fails the rule's replay
        e = C + 1
        info2, names2 = run_round(e, honest + ("olive",), old=("olive",))
        olive = next(t for t in info2["commits"] if names2[t] == "olive")
        good = next(t for t in info2["commits"] if names2[t] == "bob")
        last = len(info2["commits"][olive]["fps"]) - 1
        ok, _, _ = alice._check_one(e, info2, olive, last, True, score_it=False)
        assert not ok and alice.why[(olive, last)] == "replay did not match the committed result"
        ok, _, _ = alice._check_one(e, info2, good, last, True, score_it=False)
        assert ok, alice.why.get((good, last))
        ok, _, _ = alice._check_one(e, info2, olive, 0, True, score_it=False)
        assert ok, "her earlier slices are fine: only the final breaks the rule"
        print("  an old trainer's raw final fails the replay check; honest finals pass")
        print("PASS")
    finally:
        try:
            rpc("stop")
            node.wait(60)
        except Exception:
            node.kill()
        if a.keep:
            print("data in", d)
        else:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    main()
