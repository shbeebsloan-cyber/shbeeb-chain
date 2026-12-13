#!/usr/bin/env python3
"""Merging test (DESIGN.md "Merging trainers' work") on a private regtest chain, node rules vs the reference.

Four trainers (alice, bob, carol, dave), v2 rules, merging from round M = FIRST + 1.
  round FIRST:   before merging: the best accepted commit becomes the next model (as today)
  round M:       carol skips half her training and is caught; the next model is the exact average of the three
                 accepted commits, named by its merge id; the round's schedule score is their average score
  round M + 1:   everyone trains from the merged model (each builds it from the three checkpoints) and the node
                 takes commits naming the merge id as their base; only alice trains honestly, and her first slice
                 replays from an independent average; a single accepted commit is the next model itself
Each round: the node's gettraininginfo (next model, merged_from, accepted, schedule) and its block template's
trainer payouts must equal the reference; after a node restart the saved results are the same.

  merge_test.py [--bin build/bin]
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

NAMES = ("alice", "bob", "carol", "dave")
FIRST = 10                      # first round anyone trains (regtest L = 12: wallets need coins first)
M = FIRST + 1                   # first merging round


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bin", default=os.path.join(HERE, "..", "..", "..", "build", "bin"))
    ap.add_argument("--keep", action="store_true")
    a = ap.parse_args()
    L = P.PARAMS["regtest"]["L"]
    P.PARAMS["regtest"]["MERGE"] = M * L
    d = tempfile.mkdtemp(prefix="shbeeb-merge-")
    rpc = E.rpc_for(d)

    def start_node():
        n = subprocess.Popen([os.path.join(a.bin, "shbeebd"), f"-datadir={d}", "-regtest", f"-rpcport={E.RPCPORT}",
                              f"-port={E.P2PPORT}", "-listen=0", "-fallbackfee=0.0001", "-printtoconsole=0",
                              f"-testactivationheight=trainingmerge@{M * L}"])
        for _ in range(120):
            try:
                rpc("getblockcount")
                return n
            except Exception:
                time.sleep(0.5)
        raise SystemExit("node didn't start")

    node = start_node()
    try:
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
        for name in ("v1", "ft-v1"):
            rpc("importtrainingfile", os.path.join(HERE, ptrain.CORPORA[name][0]))
        people = {w: part.Participant(w, E.rpc_for(d, w), part.Store(os.path.join(d, "store-" + w), rpc, wait=30))
                  for w in NAMES}
        assert not P.merges(FIRST, p) and P.merges(M, p)

        def run_round(e, honest=NAMES):
            mine_to(e * L - 1)
            names = {}
            for w, pp in people.items():
                pp.cheat = w not in honest
                names[pp.train_and_commit(e)] = w
            mine_to(e * L + L // 2)
            for pp in people.values():
                pp.check(e)
            mine_to((e + 1) * L - 1)
            info = ledger.round(e)
            nv = rpc("gettraininginfo", e)
            assert nv["base_model"] == info["base"] and nv["next_model"] == info["canonical"], (nv, info["canonical"])
            assert nv["accepted"] == info["accepted"], (nv["accepted"], info["accepted"])
            assert nv.get("next_merged_from", []) == info["merged"], (nv.get("next_merged_from"), info["merged"])
            for k, rk in (("phase", "phase"), ("nscored", "scored_rounds"), ("best", "best_score"),
                          ("since", "rounds_without_progress"), ("work", "accepted_commits"),
                          ("prev_best", "previous_best_score")):
                assert nv["schedule_after"][rk] == info["state"][k], (k, nv["schedule_after"], info["state"])
            # the next round's first block pays this round's accepted trainers: node template = reference
            mine_to((e + 1) * L)
            print(f"round {e} (phase {info['phase']}): accepted {sorted(names[t] for t in info['accepted'])}; "
                  f"next model {info['canonical'][:12]}"
                  + (f" = average of {len(info['merged'])}" if info["merged"] else "")
                  + f"; schedule after {info['state']}")
            return info, names

        # ---- before merging: the best commit wins
        info, _ = run_round(FIRST)
        best = max(info["accepted"], key=lambda t: info["result"][t]["score"])
        assert info["canonical"] == info["commits"][best]["fps"][-1] and not info["merged"]

        # ---- the first merging round: carol cheats; the three honest commits are averaged
        info, names = run_round(M, honest=("alice", "bob", "dave"))
        assert sorted(names[t] for t in info["accepted"]) == ["alice", "bob", "dave"], info["accepted"]
        finals = sorted(info["commits"][t]["fps"][-1] for t in info["accepted"])
        assert info["merged"] == finals and info["canonical"] == P.merge_id(finals)
        scores = [info["result"][t]["score"] for t in info["accepted"]]
        assert info["state"] == P.advance(info["start"], sum(scores) // 3, p, P.stages_for(M, p), 3, M), info["state"]
        merged = ptrain.merge((people["alice"].store.get(f) for f in finals), 3)
        for k in merged.m:                                   # floor of the exact average, weight by weight
            parts = [people["alice"].store.get(f).m[k] for f in finals]
            assert (merged.m[k] == (parts[0] + parts[1] + parts[2]) // 3).all()
        assert merged.fingerprint() not in finals
        print(f"  merged model: exact average of 3 checkpoints, fingerprint {merged.fingerprint()[:12]} "
              f"(named {info['canonical'][:12]} on chain)")

        # ---- everyone trains from the merged model; only alice honestly, so one commit is accepted
        e = M + 1
        assert ledger.model_for(e) == info["canonical"]
        info2, names2 = run_round(e, honest=("alice",))
        assert info2["base"] == info["canonical"] and len(info2["commits"]) == 4, info2["commits"].keys()
        nv = rpc("gettraininginfo", e)
        assert nv["base_merged_from"] == finals, nv.get("base_merged_from")
        alice = next(t for t in info2["commits"] if names2[t] == "alice")
        c = info2["commits"][alice]                          # her slice 0 replays from our own, independent average
        m = ptrain.Model.__new__(ptrain.Model)
        m.arch, m.m = merged.arch, {k: v.copy() for k, v in merged.m.items()}
        data, _, lr = people["alice"].data(info2["phase"])
        ptrain.train(m, ptrain.CPU(), data, f"{ledger.epoch_seed(e)}:{c['script']}", 0, p["SLICE"], lr_extra=lr)
        assert m.fingerprint() == c["fps"][0]
        print("  4 commits named the merge id as their base; alice's slice 0 replays from an independent average")
        assert info2["accepted"] == [alice], info2["accepted"]
        assert P.model_of(info2["state"]["phase"]) == P.model_of(info2["phase"]), info2["state"]
        assert info2["canonical"] == c["fps"][-1] and not info2["merged"], info2["canonical"]
        print("  one accepted commit: the next model is that checkpoint itself (no merge id)")

        # ---- restart: saved round results give the same answers
        last = rpc("getblockcount") // L
        before = {k: rpc("gettraininginfo", k) for k in range(FIRST, last + 1)}
        rpc("stop")
        node.wait(60)
        node = start_node()
        for k, nv in before.items():
            again = rpc("gettraininginfo", k)
            for f in ("base_model", "next_model", "accepted", "schedule_after"):
                assert again[f] == nv[f], (k, f)
            assert again.get("next_merged_from") == nv.get("next_merged_from"), k
        print("after a node restart: same models, merges and schedule")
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
