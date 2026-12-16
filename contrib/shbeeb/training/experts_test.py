#!/usr/bin/env python3
"""Part C (DELTA-AND-EXPERTS.md) experts test on a private regtest chain, node rules vs the reference.

Regtest starts experts at phase 0 (XPHASE 0), so the small byte model stands in for Shbeeb AI 3 and expert lanes
train on the frozen texts ptrain.BYTE_LANES. Six trainers: alice and bob on lane 0 (the general model), carol and
dave on lane 1, erin and frank on lane 2. Merging and v4 from round FIRST, experts from round X = FIRST + 1.
  round FIRST:   no experts yet: all six train the one model; the next model T (the trunk) averages them
  round X:       experts begin: lanes 1..8 start from T under their own names (lane_alias); each pair trains its
                 lane, checkers replay commits of other lanes, every accepted commit is paid, and each lane's next
                 model is the average of its own accepted commits
  round X + 1:   dave can't build lane 1's model and trains from its fallback (T's alias): paid; lane 1's main line
                 (carol, 1) wins since a fallback line needs 2, and dave's work becomes lane 1's fallback head
  round X + 2:   only lane 0 trains: the expert lanes keep their models (no rollback: they just had no trainers)
  round X + 3:   everyone again
The schedule phase never ends once experts have begun (regtest MIN 2 / PATIENCE 1 would end phase 0 quickly).
Each round: gettraininginfo (models, lines, lanes, accepted, schedule) and the block template's trainer payouts
must equal the reference; after a node restart the saved results (with lanes) give the same answers.

  experts_test.py [--bin build/bin]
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

LANE_OF = {"alice": 0, "bob": 0, "carol": 1, "dave": 1, "erin": 2, "frank": 2}
NAMES = tuple(LANE_OF)
FIRST = 10                      # first round anyone trains (regtest L = 12: wallets need coins first)
X = FIRST + 1                   # first experts round


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bin", default=os.path.join(HERE, "..", "..", "..", "build", "bin"))
    ap.add_argument("--keep", action="store_true")
    a = ap.parse_args()
    L = P.PARAMS["regtest"]["L"]
    P.PARAMS["regtest"]["MERGE"] = FIRST * L
    P.PARAMS["regtest"]["FALLBACK"] = FIRST * L
    P.PARAMS["regtest"]["EXPERTS"] = X * L
    part.FALLBACK_WAIT = 3
    d = tempfile.mkdtemp(prefix="shbeeb-experts-")
    rpc = E.rpc_for(d)

    def start_node():
        n = subprocess.Popen([os.path.join(a.bin, "shbeebd"), f"-datadir={d}", "-regtest", f"-rpcport={E.RPCPORT}",
                              f"-port={E.P2PPORT}", "-listen=0", "-fallbackfee=0.0001", "-printtoconsole=0",
                              f"-testactivationheight=trainingmerge@{FIRST * L}",
                              f"-testactivationheight=trainingfallback@{FIRST * L}",
                              f"-testactivationheight=trainingexperts@{X * L}"])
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
        for name in {"v1"} | {ptrain.BYTE_LANES[(k - 1) % len(ptrain.BYTE_LANES)] for k in range(1, P.LANES)}:
            rpc("importtrainingfile", os.path.join(HERE, ptrain.CORPORA[name][0]))
        people = {w: part.Participant(w, E.rpc_for(d, w), part.Store(os.path.join(d, "store-" + w), rpc, wait=30),
                                      lane=LANE_OF[w]) for w in NAMES}
        assert not P.experts_on(FIRST, p, 0) and P.experts_on(X, p, 0)

        def run_round(e, order=NAMES, cant_build=()):
            """Train in `order` (others sit out); `cant_build`: trainers whose node can't get their lane's model."""
            mine_to(e * L - 1)
            names = {}
            for w in order:
                pp = people[w]
                if w in cant_build:
                    real = pp.model
                    lane_base = ledger.lane_bases(e)[LANE_OF[w]][0]

                    def blind(fp, wait=None, real=real, lane_base=lane_base):
                        if fp == lane_base:
                            raise LookupError(f"checkpoint {fp[:12]} not available from any peer yet")
                        return real(fp, wait)
                    pp.model = blind
                names[pp.train_and_commit(e)] = w
                if w in cant_build:
                    del pp.model
            mine_to(e * L + L // 2)
            for w in order:
                res = people[w].check(e)
                bad = [(t, s) for t, s, ok, _ in res or [] if not ok]
                assert not bad, f"{w}'s checks failed: {[people[w].why.get(x) for x in bad]}"
            mine_to((e + 1) * L - 1)
            info = ledger.round(e)
            nv = rpc("gettraininginfo", e)
            assert nv["base_model"] == info["base"] and nv["next_model"] == info["canonical"], (nv, info["canonical"])
            assert nv["accepted"] == info["accepted"], (nv["accepted"], info["accepted"])
            assert nv.get("next_merged_from", []) == info["merged"], (nv.get("next_merged_from"), info["merged"])
            assert nv["line"] == info["line"], (nv["line"], info["line"])
            assert nv.get("next_fallback_model") == info["next_fallback_head"]
            lanes = info["lanes"]
            assert len(nv.get("experts", [])) == len(lanes), (nv.get("experts"), lanes)
            for k, (x, ln) in enumerate(zip(nv.get("experts", []), lanes), 1):
                nxt = info["next_lanes"][k - 1]
                assert x["lane"] == k and x["base_model"] == ln["base"], (k, x, ln["base"])
                assert x.get("fallback_model", ln["base"]) == ln["fallback"], (k, x, ln["fallback"])
                assert x["line"] == ln["line"] and x["next_model"] == ln["next_canonical"] == nxt["canonical"], (k, x, ln)
                assert x.get("next_merged_from", []) == ln["merged"], (k, x, ln["merged"])
                assert x.get("next_fallback_model") == ln["next_fallback_head"], (k, x, ln["next_fallback_head"])
                assert (x["scored_rounds"], x["work"], x["best"]) == (nxt["state"]["nscored"], nxt["state"]["work"],
                                                                     nxt["state"]["best"]), (k, x, nxt["state"])
            for c in nv["commits"]:
                rc = info["commits"][c["txid"]]
                assert c.get("lane", 0) == rc["lane"], (c, rc["lane"])
                lane_base = info["base"] if rc["lane"] == 0 else lanes[rc["lane"] - 1]["base"]
                assert c["fallback"] == (rc["base"] != lane_base), c
            for k, rk in (("phase", "phase"), ("nscored", "scored_rounds"), ("best", "best_score"),
                          ("since", "rounds_without_progress"), ("work", "accepted_commits"),
                          ("prev_best", "previous_best_score")):
                assert nv["schedule_after"][rk] == info["state"][k], (k, nv["schedule_after"], info["state"])
            mine_to((e + 1) * L)            # pays this round's accepted trainers: node template = reference
            by_lane = {}
            for t in info["accepted"]:
                by_lane.setdefault(info["commits"][t]["lane"], []).append(names[t])
            print(f"round {e}: accepted by lane {dict(sorted(by_lane.items()))}; general line {info['line']}"
                  + (f"; lanes {[ln['line'] for ln in lanes[:3]]}" if lanes else ""))
            return info, names

        # ---- before experts: everyone trains the one model; the trunk T is their average
        info0, _ = run_round(FIRST)
        trunk = info0["canonical"]
        assert len(info0["accepted"]) == 6 and not info0["lanes"] and trunk == P.merge_id(info0["merged"])

        # ---- experts begin: each lane starts from T under its own name
        assert [b for b, _ in ledger.lane_bases(X)] == [trunk] + [P.lane_alias(k, trunk) for k in range(1, P.LANES)]
        assert rpc("gettraininginfo", X)["trunk"] == trunk
        info1, names1 = run_round(X)
        assert len(info1["accepted"]) == 6, "every lane's commits are checked (also by other lanes) and accepted"
        for t, c in info1["commits"].items():
            assert c["lane"] == LANE_OF[names1[t]], (names1[t], c["lane"])
        for k in (1, 2):
            finals = [info1["commits"][t]["fps"][-1] for t in info1["accepted"] if info1["commits"][t]["lane"] == k]
            assert info1["next_lanes"][k - 1]["canonical"] == P.merge_id(finals)
        assert all(ln["line"] == "none" for ln in info1["lanes"][2:]), "lanes without trainers keep their model"
        assert info1["state"]["phase"] == 0
        paid = ledger.payouts((X + 1) * L)
        assert len(paid) == 6 and len({a for _, a in paid}) == 1, "all six paid equally, whatever their lane"
        print("  experts began: three lanes trained side by side, checked across lanes, all paid equally")

        # ---- dave can't build lane 1's model: he trains from its fallback; carol's main line wins
        e = X + 1
        info2, names2 = run_round(e, cant_build=("dave",))
        dave = next(t for t in info2["commits"] if names2[t] == "dave")
        lane1 = info2["lanes"][0]
        assert info2["commits"][dave]["base"] == lane1["fallback"] == P.lane_alias(1, trunk), lane1["fallback"]
        assert dave in info2["accepted"] and lane1["line"] == "main"
        assert info2["next_lanes"][0]["fallback_head"] == info2["commits"][dave]["fps"][-1]
        print("  dave fell back within lane 1: paid, lane 1's main line won, his work is lane 1's fallback head")

        # ---- only lane 0 trains: the experts keep their models
        e = X + 2
        info3, _ = run_round(e, order=("alice", "bob"))
        for k, ln in enumerate(info3["lanes"], 1):
            assert ln["line"] == "none" and ln["next_canonical"] == ln["base"], (k, ln["line"])
        assert info3["next_lanes"][0]["fallback_head"] == info2["next_lanes"][0]["fallback_head"]
        print("  an empty expert lane keeps its model (no rollback)")

        # ---- everyone again; the schedule never moved past phase 0
        info4, _ = run_round(X + 3)
        assert len(info4["accepted"]) == 6
        assert all(ledger.round(k)["state"]["phase"] == 0 for k in range(X, X + 4)), "no phase ends with experts"
        print("  the schedule stays in its phase once experts have begun")

        # ---- restart: saved round results (with lanes) give the same answers
        last = rpc("getblockcount") // L
        before = {k: rpc("gettraininginfo", k) for k in range(FIRST, last + 1)}
        rpc("stop")
        node.wait(60)
        node = start_node()
        for k, nv in before.items():
            again = rpc("gettraininginfo", k)
            for f in ("base_model", "next_model", "accepted", "schedule_after", "line", "experts", "trunk"):
                assert again.get(f) == nv.get(f), (k, f, again.get(f), nv.get(f))
        print("after a node restart: same models, lanes and lines")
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
