#!/usr/bin/env python3
"""One-off restitution test (v0.2.8: main re-issues round 204's deposits at block 18,600) on a private regtest chain.

Four trainers; v3 from the first round, no deposit protection (as main had for the stuck round's outcome).
  round 1 (the restitution round): everyone commits; dave never sends his checks. alice, bob and carol are paid and get
           their deposits back as usual (block 1 of round 3); dave's deposit is lost under the normal rules.
  round 2: everyone honest (their pay and deposits come in block 1 of round 4).
  block 1 of round 4 (the restitution height): the round-2 payouts and refunds, then dave's round-1 deposit, and nothing
           for the three already refunded. A block without it, or paying 1 sat more, is rejected; later blocks may not
           re-issue it.
The node's template (trainingpayouts, coinbasevalue) and gettraininginfo must match the reference (protocol.py).
Uses its own ports, so it can run beside the other regtest tests.

  restitution_test.py [--bin build/bin]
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

NAMES = ("alice", "bob", "carol", "dave")
FIRST = 11                      # first v3 round (regtest L = 12: height 132)
RPCPORT, P2PPORT = 29862, 29863


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bin", default=os.path.join(HERE, "..", "..", "..", "build", "bin"))
    a = ap.parse_args()
    L = P.PARAMS["regtest"]["L"]
    R1, R2, R3, R4 = FIRST, FIRST + 1, FIRST + 2, FIRST + 3
    H = R4 * L                  # restitution height: round R4's first block
    P.PARAMS["regtest"].update(V3=FIRST * L, RESTITUTION=H, RESTITUTION_ROUND=R1)
    d = tempfile.mkdtemp(prefix="shbeeb-restitution-")
    rpc = E.rpc_for_port(d, RPCPORT)

    def start_node():
        n = subprocess.Popen([os.path.join(a.bin, "shbeebd"), f"-datadir={d}", "-regtest", f"-rpcport={RPCPORT}",
                              f"-port={P2PPORT}", "-listen=0", "-fallbackfee=0.0001", "-printtoconsole=0",
                              f"-testactivationheight=trainingv3@{FIRST * L}",
                              f"-testactivationheight=trainingrestitution@{H}",
                              f"-testactivationheight=trainingrestitutionround@{R1}"])
        for _ in range(120):
            try:
                rpc("getblockcount")
                break
            except Exception:
                time.sleep(0.5)
        return n

    node = start_node()
    try:
        for w in ("miner",) + NAMES:
            rpc("createwallet", w)
        miner = E.rpc_for_port(d, RPCPORT, "miner")
        miner_script = bytes.fromhex(miner("getaddressinfo", miner("getnewaddress"))["scriptPubKey"])
        ledger = P.Ledger(rpc)
        p = ledger.p
        mine_to = lambda h: E.mine(rpc, ledger, miner_script, h - rpc("getblockcount"), True)  # noqa: E731
        mine_to(108)
        for w in NAMES:
            miner("sendtoaddress", E.rpc_for_port(d, RPCPORT, w)("getnewaddress"), 10)
        mine_to(109)
        for name in ("v1", "ft-v1"):
            rpc("importtrainingfile", os.path.join(HERE, P_TRAIN.CORPORA[name][0]))
        people = {w: part.Participant(w, E.rpc_for_port(d, RPCPORT, w),
                                      part.Store(os.path.join(d, "store-" + w), rpc, wait=30))
                  for w in NAMES}
        rule = rpc("gettraininginfo")["schedule_rule"]
        assert rule["restitution_height"] == H and rule["restitution_round"] == R1, rule

        def train(e):
            mine_to(e * L - 1)
            for pp in people.values():
                pp.train_and_commit(e)
            return {pp.commits[e]: w for w, pp in people.items()}

        def check(e, skip=()):
            mine_to(e * L + L // 2)
            for w, pp in people.items():
                if w not in skip:
                    pp.check(e)
            mine_to((e + 1) * L - 1)

        def template(h):
            mine_to(h - 1)
            tpl = rpc("getblocktemplate", {"rules": ["segwit"]})
            assert tpl["height"] == h
            have = [(t["script"], t["amount"]) for t in tpl.get("trainingpayouts", [])]
            assert have == ledger.payouts(h), (have, ledger.payouts(h))
            return have

        def coinbase(h, n):
            cb = rpc("getblock", rpc("getblockhash", h), 2)["tx"][0]
            return [(o["scriptPubKey"]["hex"], round(o["value"] * P.COIN)) for o in cb["vout"][1:1 + n]]

        # ---- round 1: dave never sends his checks
        name1 = train(R1)
        check(R1, skip=("dave",))
        dave1 = people["dave"].commits[R1]
        c1 = ledger.round(R1)["commits"]
        print(f"round {R1}: 4 commits, dave sent no checks")

        # ---- round 2: everyone honest; it makes round 1 final
        name2 = train(R2)
        check(R2)
        fin1 = ledger.round(R2)["final_prev"]
        assert sorted(name1[t] for t in fin1["paid"]) == ["alice", "bob", "carol"], fin1
        assert (c1[dave1]["script"], c1[dave1]["deposit"]) not in fin1["refunds"], fin1
        nv = rpc("gettraininginfo", R2)["final_prev"]
        assert nv["paid"] == fin1["paid"], (nv, fin1)
        print(f"round {R1} final: alice, bob and carol paid with deposits back; dave's deposit not returned")

        # ---- block 1 of round 3: the normal round-1 refunds, no restitution yet
        out3 = template(R3 * L)
        assert len(out3) == 6 and all(sc != c1[dave1]["script"] for sc, _ in out3), out3
        mine_to(R3 * L)
        assert coinbase(R3 * L, len(out3)) == out3
        assert ledger.restitution(R3 * L) == []
        train(R3)
        check(R3)

        # ---- a restarted node rebuilds round 1 from saved results and the chain, and owes the same
        mine_to(H - 1)
        before = rpc("getblocktemplate", {"rules": ["segwit"]})["trainingpayouts"]
        rpc("stop")
        node.wait(timeout=60)
        node = start_node()
        for w in ("miner",) + NAMES:
            rpc("loadwallet", w)
        assert rpc("getblocktemplate", {"rules": ["segwit"]})["trainingpayouts"] == before
        print(f"after a node restart the template for block {H} is the same")

        # ---- the restitution height
        want = template(H)
        rest = ledger.restitution(H)
        assert rest == [(c1[dave1]["script"], c1[dave1]["deposit"])], rest
        assert want[-1:] == rest and len(want) == 2 * len(NAMES) + 1, want
        assert ledger.refund_total(H) == sum(x for _, x in want[len(NAMES):]), ledger.refund_total(H)
        wb = [(bytes.fromhex(sc), v) for sc, v in want]
        res = E.mine(rpc, ledger, miner_script, training=wb[:-1])
        assert res == "bad-cb-training", res
        res = E.mine(rpc, ledger, miner_script, training=wb, bonus=1)
        assert res == "bad-cb-amount", res
        print(f"block {H}: a block without dave's restitution, or paying 1 sat more, is rejected")
        mine_to(H)
        assert coinbase(H, len(want)) == want
        print(f"block {H} paid round {R2}'s four trainers and deposits, then dave's round-{R1} deposit "
              f"({rest[0][1] / P.COIN:g} SHBC); nothing again for alice, bob and carol")

        # ---- only once
        assert ledger.restitution(H + 1) == [] and ledger.restitution(H + L) == []
        h = rpc("getblockcount") + 1
        res = E.mine(rpc, ledger, miner_script, training=[(bytes.fromhex(sc), v) for sc, v in ledger.payouts(h)],
                     bonus=rest[0][1])
        assert res == "bad-cb-amount", res
        template(H + 1)
        mine_to(H + 1)
        print("the next block may not re-issue it")
        print("PASS")
    finally:
        try:
            rpc("stop")
        except Exception:
            pass
        node.wait(timeout=60)
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    main()
