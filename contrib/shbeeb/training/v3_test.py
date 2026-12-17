#!/usr/bin/env python3
"""Proof-of-training v3 test (deposits, escrowed pay, disputes and juries) on a private regtest chain.

Five trainers; v3 from the first round. Every commit posts a 1 SHBC deposit.
  round 1: carol skips half her training and her checkers collude (pass her with the reveals she hands them);
           erin trains honestly but her checkers grief her (fail without checking)
           -> v2 result: carol accepted, erin rejected
  round 2: everyone honest. dave spot-checks round 1's accepted commits, finds carol's fake and disputes it;
           erin appeals; bob files a frivolous dispute against alice's honest commit.
           A jury drawn from round 2's trainers replays each disputed commit
           -> carol fake (dave wins his bond back plus carol's deposit), erin good (bond back, incorrect checks cost rewards), alice good (bob loses his bond)
  round 3: block 1 pays round 1's final result and the refunds; everyone honest
  round 4: block 1 pays round 2 (all five, deposits back)
The node's ledger (gettraininginfo) and template (trainingpayouts, coinbasevalue) must match the reference.

  v3_test.py [--bin build/bin] [--python-only]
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
import ptrain as P_TRAIN        # noqa: E402

NAMES = ("alice", "bob", "carol", "dave", "erin")
FIRST = 11                      # first v3 round (regtest L = 12: height 132); round 10 is the last v2 one


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bin", default=os.path.join(HERE, "..", "..", "..", "build", "bin"))
    ap.add_argument("--python-only", action="store_true", help="the node doesn't know the v3 rules yet")
    ap.add_argument("--keep", action="store_true", help="leave the node running and its data in place (prints where)")
    ap.add_argument("--legacy", action="store_true", help="activate one round later to test historical settlement")
    a = ap.parse_args()
    L = P.PARAMS["regtest"]["L"]
    P.PARAMS["regtest"]["V3"] = FIRST * L
    activation = (FIRST + int(a.legacy)) * L
    P.PARAMS["regtest"]["DEPOSIT_PROTECTION"] = activation
    d = tempfile.mkdtemp(prefix="shbeeb-pot3-")
    rpc = E.rpc_for(d)

    def start_node():
        n = subprocess.Popen([os.path.join(a.bin, "shbeebd"), f"-datadir={d}", "-regtest", f"-rpcport={E.RPCPORT}",
                              f"-port={E.P2PPORT}", "-listen=0", "-fallbackfee=0.0001", "-printtoconsole=0"]
                             + ([] if a.python_only else [f"-testactivationheight=trainingv3@{FIRST * L}",
                                                           f"-testactivationheight=trainingdeposit@{activation}"]))
        for _ in range(120):
            try:
                rpc("getblockcount")
                return n
            except Exception:
                time.sleep(0.5)
        return n

    node = start_node()
    node_rules = not a.python_only
    try:
        for w in ("miner",) + NAMES:
            rpc("createwallet", w)
        miner = E.rpc_for(d, "miner")
        miner_script = bytes.fromhex(miner("getaddressinfo", miner("getnewaddress"))["scriptPubKey"])
        ledger = P.Ledger(rpc)
        p = ledger.p
        mine_to = lambda h: E.mine(rpc, ledger, miner_script, h - rpc("getblockcount"), node_rules)  # noqa: E731
        mine_to(108)
        for w in NAMES:
            miner("sendtoaddress", E.rpc_for(d, w)("getnewaddress"), 10)
        mine_to(109)
        for name in ("v1", "ft-v1"):
            rpc("importtrainingfile", os.path.join(HERE, P_TRAIN.CORPORA[name][0]))
        people = {w: part.Participant(w, E.rpc_for(d, w), part.Store(os.path.join(d, "store-" + w), rpc, wait=30),
                                      audit=10)
                  for w in NAMES}
        R0, R1, R2, R3, R4 = FIRST - 1, FIRST, FIRST + 1, FIRST + 2, FIRST + 3
        assert P.version_for(R1 - 1, p) == 2 and P.version_for(R1, p) == 3

        def train(e, cheats=()):
            mine_to(e * L - 1)
            t = time.time()
            for w, pp in people.items():
                pp.cheat = w in cheats
                pp.train_and_commit(e)
            for w, pp in people.items():
                tx = rpc("getrawtransaction", pp.commits[e], True)
                assert tx["vout"][2]["scriptPubKey"]["hex"] == P.DEPOSIT_SCRIPT
                assert round(tx["vout"][2]["value"] * P.COIN) == P.deposit_for(e * L, p)   # halves with the subsidy
            print(f"round {e}: 5 trainers committed with a {P.deposit_for(e * L, p) / P.COIN} SHBC deposit each "
                  f"({time.time() - t:.1f}s)" + (f"; {', '.join(cheats)} skipped half" if cheats else ""))
            return {pp.commits[e]: w for w, pp in people.items()}

        def check(e, name):
            mine_to(e * L + L // 2)
            for w, pp in people.items():
                for target, sl, ok, _ in pp.check(e):
                    print(f"  {w} checked {name.get(target, target[:8])} slice {sl}: {'PASS' if ok else 'FAIL'}")
            mine_to((e + 1) * L - 1)
            return ledger.round(e)

        def compare_node(e):
            if not node_rules:
                return
            info, nv = ledger.round(e), rpc("gettraininginfo", e)
            assert nv["version"] == 3 and nv["accepted"] == info["accepted"], nv
            for c in nv["commits"]:
                assert c["deposit"] == info["commits"][c["txid"]]["deposit"], c
            got = {x["target"]: x for x in nv.get("disputes", [])}
            assert sorted(got) == sorted(info["disputes"]), (got, info["disputes"])
            for t, dd in info["disputes"].items():
                assert got[t]["txid"] == dd["txid"] and got[t]["bond"] == dd["bond"], (got[t], dd)
                assert got[t]["jury"] == [[c, s] for c, s in info["jury"].get(t, [])], (got[t], info["jury"])
            fin = info["final_prev"]
            if fin:
                nf = nv["final_prev"]
                assert nf["paid"] == fin["paid"], (nf, fin)
                assert [(r["script"], r["amount"]) for r in nf["refunds"]] == fin["refunds"], (nf, fin)
                assert nf["outcomes"] == fin["outcome"], (nf, fin)

        def check_coinbase(h):
            mine_to(h - 1)
            want = ledger.payouts(h)
            if node_rules:
                tpl = rpc("getblocktemplate", {"rules": ["segwit"]})
                assert tpl["height"] == h
                have = [(t["script"], t["amount"]) for t in tpl.get("trainingpayouts", [])]
                assert have == want, (have, want)
            mine_to(h)
            cb = rpc("getblock", rpc("getblockhash", h), 2)["tx"][0]
            got = [(o["scriptPubKey"]["hex"], round(o["value"] * P.COIN)) for o in cb["vout"][1:1 + len(want)]]
            assert got == want, (got, want)
            return want

        # ---- round 0: the last v2 round (no deposits), paid in round 1 as before
        mine_to(R0 * L - 1)
        for pp in people.values():
            pp.train_and_commit(R0)
        name0 = {pp.commits[R0]: w for w, pp in people.items()}
        assert all(len(rpc("getrawtransaction", t, True)["vout"]) <= 3 for t in name0), "v2 commits carry no deposit"
        print(f"round {R0} (v2): 5 trainers committed, no deposit")
        info0 = check(R0, name0)
        assert sorted(name0[t] for t in info0["accepted"]) == sorted(NAMES), info0["accepted"]
        out = check_coinbase(R1 * L)
        assert len(out) == len(NAMES), out
        print(f"  block {R1 * L} (first v3 round) still pays round {R0}'s five v2 trainers")

        # ---- round 1: a cheater with colluding checkers, an honest trainer with griefing checkers
        name1 = train(R1, cheats=("carol",))
        mine_to(R1 * L + L // 2)
        info = ledger.round(R1)
        carol, erin, alice = (people[w].commits[R1] for w in ("carol", "erin", "alice"))
        colluders = {name1[c] for c, _ in info["assign"][carol]}
        griefers = {name1[c] for c, _ in info["assign"][erin]} - {"carol"}
        griefers = set(sorted(griefers)[:2])
        # Round 130 regression: Erin wins her own appeal but voted FAIL on another good commit.
        other = next(t for t, js in info["assign"].items() if t != carol and any(c == erin for c, _ in js))
        people["erin"].override[other] = "fail"
        for w in colluders:
            people[w].override[carol] = "collude"
        for w in griefers:
            people[w].override[erin] = "fail"
        print(f"  carol's checkers {sorted(colluders)} collude; erin's checkers {sorted(griefers)} grief her")
        info = check(R1, name1)
        assert carol in info["accepted"], "colluders should get carol's fake commit accepted (v2 result)"
        assert erin not in info["passed"], "griefers should get erin's commit rejected (v2 result)"
        compare_node(R1)
        print(f"  v2 result: accepted {sorted(name1[t] for t in info['accepted'])}; erin rejected")

        # ---- round 2: disputes and juries
        for pp in people.values():
            pp.override = {}
        assert check_coinbase(R2 * L) == [], "round 2 pays no trainers: round 1's pay waits for disputes"
        print(f"  block {R2 * L}: no trainer pay (round {R1}'s pay waits a round for disputes)")
        name2 = train(R2)
        found = people["dave"].watch(R1)
        assert (carol, "fake") in found, found
        print(f"  dave spot-checked round {R1}'s accepted commits and disputed carol's (bond {p['BOND'] / P.COIN} SHBC)")
        mine_to(R2 * L + 1)
        assert (erin, "appeal") in people["erin"].watch(R1)
        print("  erin appealed her rejected commit")
        mine_to(R2 * L + 2)
        for w in ("alice", "bob", "carol"):
            people[w].watch(R1)
        assert not any(people[w].disputes for w in ("alice", "bob", "carol")), "carol was already disputed"
        people["bob"].dispute(R1, alice)
        print("  bob filed a frivolous dispute against alice's honest commit")
        name = {**name1, **name2}
        info2 = check(R2, name)
        assert set(info2["disputes"]) == {carol, erin, alice}, info2["disputes"]
        assert info2["good"] == {carol: False, erin: True, alice: True}, info2["good"]
        fin = info2["final_prev"]
        assert fin["outcome"] == {carol: "won", erin: "won", alice: "lost"}, fin["outcome"]
        paid1 = sorted(name1[t] for t in fin["paid"])
        assert paid1 == sorted({"alice", "bob", "dave"} - griefers), (paid1, griefers)
        compare_node(R2)
        print(f"  juries: carol fake, erin good, alice good. Round {R1} final: paid {paid1}")

        # ---- round 3: round 1's pay and refunds
        if node_rules:
            mine_to(R3 * L - 1)
            want = [(bytes.fromhex(sc), v) for sc, v in ledger.payouts(R3 * L)]
            npay = len(ledger.round(R2)["final_prev"]["paid"])
            if not a.legacy:
                # A legacy coinbase with all rewards and bonds but no protected deposits must fail.
                res = E.mine(rpc, ledger, miner_script, training=want[:2 * npay] + want[-2:])
                assert res == "bad-cb-training", res
            res = E.mine(rpc, ledger, miner_script, training=want[:npay])
            assert res == "bad-cb-training", res
            res = E.mine(rpc, ledger, miner_script, training=want, bonus=1)   # 1 sat over subsidy + fees + refunds
            assert res == "bad-cb-amount", res
            print(f"  blocks that skip the refunds or pay more than subsidy + fees + refunds: rejected")
        out = check_coinbase(R3 * L)
        npaid = len(fin["paid"])
        each = P.subsidy(R3 * L, p) * P.SHARE_PCT // 100 // npaid
        refunds = out[npaid:]
        assert info2["disputes"][carol]["txid"] == people["dave"].disputes[carol]
        dave_script = info2["disputes"][carol]["script"]
        assert (dave_script, p["BOND"] + P.deposit_for(R1 * L, p)) in refunds, refunds
        expected = [] if a.legacy else sorted(t for t, w in name1.items() if w in griefers or w == "erin")
        assert fin["protected"] == expected
        assert len(refunds) == npaid + len(expected) + 2, refunds
        for t in expected:
            c = info["commits"][t]
            assert refunds.count((c["script"], c["deposit"])) == 1
        if node_rules:
            assert ledger.refund_total(R3 * L) == sum(r for _, r in refunds)
        print(f"  block {R3 * L} pays round {R1}'s {npaid} final trainers {each / P.COIN} SHBC each and refunds "
              f"{sum(r for _, r in refunds) / P.COIN} SHBC (deposits, erin's bond, dave's bond + carol's deposit)")
        mine_to(R3 * L + 1)
        assert ledger.payouts(R3 * L + 1) == out[:npaid], "refunds only in the first block"
        name3 = train(R3)
        check(R3, {**name, **name3})
        compare_node(R3)

        # ---- round 4: round 2 paid
        if not node_rules:      # a node without v3 doesn't allow refunds above the subsidy: stop here
            print("PASS (python only, through round 3)")
            return
        out = check_coinbase(R4 * L)
        fin2 = ledger.round(R3)["final_prev"]
        assert sorted(name2[t] for t in fin2["paid"]) == sorted(NAMES), fin2
        assert len(out) == 2 * len(NAMES)
        print(f"block {R4 * L} pays all five of round {R2} and returns their deposits")

        # ---- until the schedule completes; the first parked round still makes the round before it final
        e = R4
        while ledger.state_for(e)["phase"] < P.stages_for(e, ledger.p):
            assert e < R4 + 6, "schedule never completed"
            train(e)
            check(e, {})
            compare_node(e)
            e += 1
            check_coinbase(e * L)
        parked = e
        mine_to((parked + 1) * L - 1)
        assert all(pp.train_and_commit(parked) is None for pp in people.values())
        fin_last = ledger.round(parked)["final_prev"]
        assert fin_last and sorted(fin_last["paid"]) == sorted(ledger.round(parked - 1)["commits"]), fin_last
        compare_node(parked)
        out = check_coinbase((parked + 1) * L)
        assert len(out) == 2 * len(NAMES), out
        print(f"round {parked}: schedule complete; it still made round {parked - 1} final, paid in block "
              f"{(parked + 1) * L} with deposits back")
        assert check_coinbase((parked + 2) * L) == []
        print(f"  block {(parked + 2) * L}: nothing left to pay")
        if node_rules:
            # a later block may not re-issue the refunds again
            h = rpc("getblockcount") + 1
            want = [(bytes.fromhex(sc), v) for sc, v in ledger.payouts(h)]
            res = E.mine(rpc, ledger, miner_script, training=want, bonus=p["DEPOSIT"])
            assert res == "bad-cb-amount", res
            # a restart rebuilds the rounds from saved results (v3 rounds need the two before them in detail)
            before = [rpc("gettraininginfo", e) for e in (R1, R2, R3, R4)]
            payouts_before = rpc("getblocktemplate", {"rules": ["segwit"]})["trainingpayouts"]
            rpc("stop")
            node.wait(timeout=60)
            node = start_node()
            after = [rpc("gettraininginfo", e) for e in (R4, R3, R2, R1)][::-1]
            assert before == after, "ledger changed after restart"
            assert rpc("getblocktemplate", {"rules": ["segwit"]})["trainingpayouts"] == payouts_before
            print("after a node restart the ledger and payouts are the same")
            print("node's ledger, disputes, juries, final results and coinbase rules matched the reference")
        print("PASS")
        if a.keep:
            print(f"KEEP datadir={d} rpcport={E.RPCPORT} rounds={R1}-{R4}")
            return
    finally:
        if a.keep:
            return
        try:
            rpc("stop")
        except Exception:
            pass
        node.wait(timeout=60)
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    main()
