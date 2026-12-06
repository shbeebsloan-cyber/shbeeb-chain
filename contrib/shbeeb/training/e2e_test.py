#!/usr/bin/env python3
"""End-to-end proof-of-training test on a private regtest chain.

Three trainers (alice, bob honest; carol skips half her work) run three rounds: train, publish commits, share
checkpoints over HTTP, check each other, publish verdicts. Blocks are mined with ShbeebHash by a miner whose
coinbase pays the round's verified trainers. Checks: carol is caught and unpaid, alice and bob are paid in every
block of the next round, the shared model improves, and the node's own ledger (if built in) agrees.

  e2e_test.py [--bin build/bin] [--python-only]
"""
import argparse
import base64
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, ".."))
import gpu_miner as gm          # noqa: E402
import shbeebhash as sh         # noqa: E402
import participant as part      # noqa: E402
import protocol as P            # noqa: E402

RPCPORT, P2PPORT = 29752, 29753


def rpc_for(datadir, wallet=None):
    def call(method, *params):
        cookie = open(os.path.join(datadir, "regtest", ".cookie")).read().strip()
        url = f"http://127.0.0.1:{RPCPORT}/" + (f"wallet/{wallet}" if wallet else "")
        req = urllib.request.Request(url, json.dumps({"jsonrpc": "1.0", "id": 0, "method": method,
                                                      "params": list(params)}).encode(),
                                     {"Authorization": "Basic " + base64.b64encode(cookie.encode()).decode()})
        try:
            r = json.load(urllib.request.urlopen(req, timeout=120))
        except urllib.error.HTTPError as e:
            r = json.load(e)
        if r.get("error"):
            raise RuntimeError(f"{method}: {r['error']}")
        return r["result"]
    return call


def mine(rpc, ledger, payout_script, n=1, node_payouts=False, skip_trainers=False):
    """Mine n blocks with ShbeebHash, paying trainers per the reference ledger (or per the node's template)."""
    for _ in range(n):
        tpl = rpc("getblocktemplate", {"rules": ["segwit"]})
        want = [(bytes.fromhex(s), a) for s, a in ledger.payouts(tpl["height"])]
        if node_payouts:
            have = [(bytes.fromhex(t["script"]), t["amount"]) for t in tpl.get("trainingpayouts", [])]
            assert have == want, f"node template payouts {have} != reference {want}"
        cb_txid, cb_full = gm.build_coinbase(tpl, payout_script, 1, training=[] if skip_trainers else want)
        txids = [gm.sha256d(cb_txid)] + [bytes.fromhex(t["txid"])[::-1] for t in tpl["transactions"]]
        bits = int(tpl["bits"], 16)
        prefix = (struct.pack("<i", tpl["version"]) + bytes.fromhex(tpl["previousblockhash"])[::-1]
                  + gm.merkle_root(txids) + struct.pack("<II", max(tpl["curtime"], tpl["mintime"]), bits))
        target = gm.target_from_bits(bits)
        for nonce in range(10_000):
            header = prefix + struct.pack("<I", nonce)
            if int.from_bytes(sh.pow_hash(header), "little") <= target:
                break
        block = header + gm.varint(1 + len(tpl["transactions"])) + cb_full + b"".join(
            bytes.fromhex(t["data"]) for t in tpl["transactions"])
        res = rpc("submitblock", block.hex())
        if skip_trainers:
            return res
        assert res is None, f"block {tpl['height']} rejected: {res}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bin", default=os.path.join(HERE, "..", "..", "..", "build", "bin"))
    ap.add_argument("--python-only", action="store_true", help="the node doesn't know the training rules yet")
    a = ap.parse_args()
    d = tempfile.mkdtemp(prefix="shbeeb-pot-")
    node = subprocess.Popen([os.path.join(a.bin, "shbeebd"), f"-datadir={d}", "-regtest", f"-rpcport={RPCPORT}",
                             f"-port={P2PPORT}", "-listen=0", "-fallbackfee=0.0001", "-printtoconsole=0"])
    try:
        rpc = rpc_for(d)
        for _ in range(60):
            try:
                rpc("getblockcount")
                break
            except Exception:
                time.sleep(0.5)
        for w in ("miner", "alice", "bob", "carol"):
            rpc("createwallet", w)
        miner = rpc_for(d, "miner")
        miner_script = bytes.fromhex(miner("getaddressinfo", miner("getnewaddress"))["scriptPubKey"])
        ledger = P.Ledger(rpc)
        L = ledger.p["L"]
        node_rules = not a.python_only
        mine(rpc, ledger, miner_script, 101, node_rules)
        for w in ("alice", "bob", "carol"):
            miner("sendtoaddress", rpc_for(d, w)("getnewaddress"), 1)
        mine(rpc, ledger, miner_script, 1, node_rules)
        people = {}
        for i, (w, cheat) in enumerate((("alice", False), ("bob", False), ("carol", True))):
            people[w] = part.Participant(w, rpc_for(d, w), part.Store(os.path.join(d, "store-" + w), 29760 + i),
                                         cheat=cheat)
        urls = [p.store.url for p in people.values()]
        first = rpc("getblockcount") // L + 1
        scores = []
        for e in range(first, first + 3):
            mine(rpc, ledger, miner_script, e * L - 1 - rpc("getblockcount"), node_rules)   # tip = last block before round e
            t = time.time()
            for p in people.values():
                p.train_and_commit(e, urls)
            print(f"round {e}: 3 trainers trained {ledger.p['STEPS']} steps each from model "
                  f"{ledger.model_for(e)[:12]} and committed ({time.time() - t:.1f}s)")
            mine(rpc, ledger, miner_script, L // 2, node_rules)          # commit window
            verdicts = {w: p.check(e) for w, p in people.items()}
            info = ledger.round(e)
            name = {p.commits[e]: w for w, p in people.items()}
            for w, v in verdicts.items():
                print(f"  {w} checked {name[v[0]]} slice {info['assign'][v[0]][1]}: "
                      f"{'PASS' if v[1] else 'FAIL'} (held-out score {v[2]:,})")
            mine(rpc, ledger, miner_script, L // 2, node_rules)          # check window
            info = ledger.round(e)
            acc = sorted(name[t] for t in info["accepted"])
            print(f"  accepted: {acc}; next shared model {info['canonical'][:12]}")
            assert acc == ["alice", "bob"], acc
            best = max(v[2] for v in verdicts.values())
            scores.append(best)
        # payouts: every block of the round after a finished round pays alice and bob
        mine(rpc, ledger, miner_script, 2, node_rules)
        h = rpc("getblockcount")
        cb = rpc("getblock", rpc("getblockhash", h), 2)["tx"][0]
        info = ledger.round(h // L - 1)
        expect = P.subsidy(h, ledger.p) * P.SHARE_PCT // 100 // 2
        paid = {o["scriptPubKey"]["hex"]: round(o["value"] * P.COIN) for o in cb["vout"][1:3]}
        for t in info["accepted"]:
            assert paid[info["commits"][t]["script"]] == expect
        print(f"block {h} coinbase pays alice and bob {expect / P.COIN} SHBC each "
              f"({P.SHARE_PCT}% of the {P.subsidy(h, ledger.p) / P.COIN} SHBC subsidy); carol nothing")
        assert scores[-1] > scores[0], scores
        print(f"held-out score of the best model, first round vs last (held-out text changes each round): {scores}")
        if node_rules:
            node_view = rpc("gettraininginfo", h // L - 1)
            assert sorted(node_view["accepted"]) == sorted(info["accepted"]), node_view
            print("node's own ledger (gettraininginfo) agrees with the reference")
            res = mine(rpc, ledger, miner_script, 1, node_rules, skip_trainers=True)
            assert res == "bad-cb-training", res
            print(f"block that skips paying the trainers: rejected by the node ({res})")
            rpc("generatetoaddress", 1, miner("getnewaddress"), 1000000)
            h = rpc("getblockcount")
            cb = rpc("getblock", rpc("getblockhash", h), 2)["tx"][0]
            got = [(o["scriptPubKey"]["hex"], round(o["value"] * P.COIN)) for o in cb["vout"][1:1 + len(info["accepted"])]]
            assert got == ledger.payouts(h), (got, ledger.payouts(h))
            print("node's built-in miner (generatetoaddress) pays the trainers too")
        print("PASS")
    finally:
        try:
            rpc_for(d)("stop")
        except Exception:
            pass
        node.wait(timeout=60)
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    main()
