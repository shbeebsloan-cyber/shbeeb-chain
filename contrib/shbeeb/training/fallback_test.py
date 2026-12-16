#!/usr/bin/env python3
"""v4 fallback test (AVAILABILITY.md) on a private regtest chain, node rules vs the reference.

Four trainers (alice, bob, carol, dave), v2 rules, merging from round FIRST, v4 from round FIRST + 1.
  round FIRST:      everyone trains; the next model B1 is the average of the four
  round FIRST + 1:  dave trains from B1, then one of B1's checkpoints is deleted (never shared): the other three
                    can't build B1 and train from the fallback (FIRST's base) instead. They are checked and paid,
                    and the fallback line (3 accepted) becomes the next model
  round FIRST + 2:  dave alone can't build the base and falls back; the main line (3) wins, and dave's work becomes
                    the next round's fallback model
  round FIRST + 3:  nobody commits: the base rolls back to that fallback instead of carrying forward
  round FIRST + 4:  nobody commits again: one more level back
  round FIRST + 5:  everyone trains from the rolled-back model
Each round: the node's gettraininginfo (models, line, accepted, schedule) and its block template's trainer payouts
must equal the reference; after a node restart the saved results are the same.

  fallback_test.py [--bin build/bin]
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
F = FIRST + 1                   # first v4 round


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bin", default=os.path.join(HERE, "..", "..", "..", "build", "bin"))
    ap.add_argument("--keep", action="store_true")
    a = ap.parse_args()
    L = P.PARAMS["regtest"]["L"]
    P.PARAMS["regtest"]["MERGE"] = FIRST * L
    P.PARAMS["regtest"]["FALLBACK"] = F * L
    part.FALLBACK_WAIT = 3
    d = tempfile.mkdtemp(prefix="shbeeb-fallback-")
    rpc = E.rpc_for(d)
    files = os.path.join(d, "regtest", "trainingfiles")

    def start_node():
        n = subprocess.Popen([os.path.join(a.bin, "shbeebd"), f"-datadir={d}", "-regtest", f"-rpcport={E.RPCPORT}",
                              f"-port={E.P2PPORT}", "-listen=0", "-fallbackfee=0.0001", "-printtoconsole=0",
                              f"-testactivationheight=trainingmerge@{FIRST * L}",
                              f"-testactivationheight=trainingfallback@{F * L}"])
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
        assert not P.fallback_on(FIRST, p) and P.fallback_on(F, p)

        def run_round(e, order=NAMES, between=None, cant_build=()):
            """Train in `order` (others sit out); `between(i)` runs after the i-th trainer; `cant_build`: trainers
            whose own node can't get the round's model (they fall back)."""
            mine_to(e * L - 1)
            names = {}
            for i, w in enumerate(order):
                pp = people[w]
                if w in cant_build:
                    real, base = pp.model, ledger.model_for(e)

                    def blind(fp, wait=None, real=real, base=base):
                        if fp == base:
                            raise LookupError(f"checkpoint {fp[:12]} not available from any peer yet")
                        return real(fp, wait)
                    pp.model = blind
                names[pp.train_and_commit(e)] = w
                if w in cant_build:
                    del pp.model
                if between:
                    between(i)
            mine_to(e * L + L // 2)
            for w in order:
                people[w].check(e)
            mine_to((e + 1) * L - 1)
            info = ledger.round(e)
            nv = rpc("gettraininginfo", e)
            assert nv["base_model"] == info["base"] and nv["next_model"] == info["canonical"], (nv, info["canonical"])
            assert nv["accepted"] == info["accepted"], (nv["accepted"], info["accepted"])
            assert nv.get("next_merged_from", []) == info["merged"], (nv.get("next_merged_from"), info["merged"])
            if P.fallback_on(e, p):
                assert nv["line"] == info["line"], (nv["line"], info["line"])
                assert nv.get("fallback_model", info["base"]) == info["fallback"], (nv.get("fallback_model"), info["fallback"])
                assert nv.get("next_fallback_model") == info["next_fallback_head"], (nv.get("next_fallback_model"), info["next_fallback_head"])
                assert nv.get("next_fallback_merged_from", []) == info["fallback_merged"]
                for c in nv["commits"]:
                    assert c["fallback"] == (info["commits"][c["txid"]]["base"] != info["base"]), c
            for k, rk in (("phase", "phase"), ("nscored", "scored_rounds"), ("best", "best_score"),
                          ("since", "rounds_without_progress"), ("work", "accepted_commits"),
                          ("prev_best", "previous_best_score")):
                assert nv["schedule_after"][rk] == info["state"][k], (k, nv["schedule_after"], info["state"])
            mine_to((e + 1) * L)            # pays this round's accepted trainers: node template = reference
            fb = sorted(names[t] for t in info["commits"] if info["commits"][t]["base"] != info["base"])
            print(f"round {e}: commits {sorted(names.values())}" + (f" (fallback: {fb})" if fb else "")
                  + f"; accepted {sorted(names[t] for t in info['accepted'])}; line {info['line']}; "
                  f"next model {info['canonical'][:12]}")
            return info, names

        # ---- before v4: everyone trains; B1 = the average of the four
        info0, _ = run_round(FIRST)
        b0, b1 = info0["base"], info0["canonical"]
        assert len(info0["accepted"]) == 4 and b1 == P.merge_id(info0["merged"])

        # ---- v4: dave builds B1 and trains; then one of its parts is lost; the other three fall back to b0
        assert ledger.fallback_for(F) == b0 and ledger.model_for(F) == b1
        lost = info0["merged"][0]

        def lose(i):
            """The checkpoint is never shared: its full file and its delta (DELTA-AND-EXPERTS.md part A) both go."""
            if i != 0:
                return
            os.remove(os.path.join(files, lost))
            for c in info0["commits"].values():
                m = P.delta_manifest(c["url"], len(c["fps"])) if c["fps"][-1] == lost else None
                if m:
                    entry = open(os.path.join(files, m[0]), "rb").read()[36 * (len(c["fps"]) - 1):][:32].hex()
                    for h, _ in ptrain.parse_index(open(os.path.join(files, entry), "rb").read()):
                        os.remove(os.path.join(files, h))
                    os.remove(os.path.join(files, entry))
        info1, names1 = run_round(F, order=("dave", "alice", "bob", "carol"), between=lose)
        fb1 = [t for t in info1["commits"] if info1["commits"][t]["base"] == b0]
        assert sorted(names1[t] for t in fb1) == ["alice", "bob", "carol"], fb1
        assert set(fb1) <= set(info1["accepted"]), "fallback commits are checked and accepted"
        assert info1["line"] == "fallback" and info1["canonical"] == P.merge_id([info1["commits"][t]["fps"][-1] for t in fb1])
        assert ledger.payouts((F + 1) * L), "accepted trainers are paid"
        print("  the fallback line (3 accepted) became the next model; every accepted commit is paid")

        # ---- dave alone can't build the base: he falls back, the main line wins, his work carries the fallback line
        e = F + 1
        info2, names2 = run_round(e, cant_build=("dave",))
        dave = next(t for t in info2["commits"] if names2[t] == "dave")
        assert info2["commits"][dave]["base"] == info2["fallback"] == b0, info2["fallback"]
        assert set(info2["accepted"]) == set(info2["commits"]) and info2["line"] == "main", info2["line"]
        assert info2["next_fallback_head"] == info2["commits"][dave]["fps"][-1]
        assert ledger.fallback_for(e + 1) == info2["commits"][dave]["fps"][-1]
        print("  dave fell back alone: paid, the main line won, and his checkpoint is the next fallback model")

        # ---- an empty round rolls back one level: to the fallback line's head
        e = F + 2
        head = ledger.fallback_for(e)
        info3, _ = run_round(e, order=())
        assert info3["line"] == "rollback" and info3["canonical"] == head, info3["line"]
        assert ledger.fallback_for(e + 1) == info3["next_lineage"][0] == info2["base"], ledger.fallback_for(e + 1)
        print("  nobody committed: the base rolled back to the fallback instead of carrying forward")

        # ---- a second empty round rolls back one more level
        e = F + 3
        info4, _ = run_round(e, order=())
        assert info4["line"] == "rollback" and info4["canonical"] == info2["base"], info4["line"]
        print("  another empty round: one more level back")

        # ---- everyone trains from the rolled-back model (or, if the schedule moved on, from fresh weights)
        e = F + 4
        info5, _ = run_round(e)
        assert info5["base"] == info2["base"] and info5["line"] == "main" and len(info5["accepted"]) == 4
        if P.model_of(info5["state"]["phase"]) != P.model_of(info5["phase"]):
            assert not info5["next_lineage"] and info5["next_fallback_head"] is None
            print("  the schedule moved to a new model: fresh weights, and no rollback past them")

        # ---- restart: saved round results give the same answers
        last = rpc("getblockcount") // L
        before = {k: rpc("gettraininginfo", k) for k in range(FIRST, last + 1)}
        rpc("stop")
        node.wait(60)
        node = start_node()
        for k, nv in before.items():
            again = rpc("gettraininginfo", k)
            for f in ("base_model", "next_model", "accepted", "schedule_after", "line", "fallback_model",
                      "next_fallback_model", "next_merged_from"):
                assert again.get(f) == nv.get(f), (k, f, again.get(f), nv.get(f))
        print("after a node restart: same models, lines and fallbacks")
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
