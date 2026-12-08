#!/usr/bin/env python3
"""End-to-end proof-of-training test on a private regtest chain.

Four trainers run three v2 rounds: train, publish commits, share checkpoints over HTTP, check each other (each
commit gets 3 checkers on different slices), publish verdicts. Blocks are mined with ShbeebHash by a miner whose
coinbase pays the round's verified trainers.
  round 1: carol skips half her training; dave griefs (fails everyone without checking)
           -> carol is caught; dave trained honestly but is unpaid for griefing; alice and bob are paid
  round 2: carol trains honestly but is lazy: "passes" everyone with made-up reveals
           -> her forged passes don't count and she is unpaid; alice, bob and dave are paid
  round 3: everyone honest -> all four are paid
Later rounds (everyone honest) run the automatic schedule: byte-v1 pretrain and fine-tune, then a wait for the
byte-v2 upgrade's activation (round MODEL2_ROUND), then byte-v2 (the 6x larger model, from fresh weights) pretrain
and fine-tune, then complete.
Also: payouts in the next round's coinbases, the model improves, the node's ledger matches the reference in every
round, a block that skips the trainers is rejected, and the node's own miner pays them.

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
import ptrain as P_TRAIN        # noqa: E402

RPCPORT, P2PPORT = 29752, 29753
MODEL2_ROUND = 15               # byte-v2 phases may train from this round (regtest rounds are 12 blocks)


def rpc_for(datadir, wallet=None):
    return rpc_for_port(datadir, RPCPORT, wallet)


def rpc_for_port(datadir, port, wallet=None):
    def call(method, *params):
        cookie = open(os.path.join(datadir, "regtest", ".cookie")).read().strip()
        url = f"http://127.0.0.1:{port}/" + (f"wallet/{wallet}" if wallet else "")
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


def mine(rpc, ledger, payout_script, n=1, node_payouts=False, skip_trainers=False, training=None, bonus=0):
    """Mine n blocks with ShbeebHash, paying trainers per the reference ledger (or per the node's template)."""
    for _ in range(n):
        tpl = rpc("getblocktemplate", {"rules": ["segwit"]})
        tpl["coinbasevalue"] += bonus       # tests: a coinbase paying more than allowed
        want = [(bytes.fromhex(s), a) for s, a in ledger.payouts(tpl["height"])]
        if node_payouts:
            have = [(bytes.fromhex(t["script"]), t["amount"]) for t in tpl.get("trainingpayouts", [])]
            assert have == want, f"node template payouts {have} != reference {want}"
        if training is not None:          # a test block paying exactly these (returns the node's answer)
            want, skip_trainers = training, True
        cb_txid, cb_full = gm.build_coinbase(tpl, payout_script, 1, training=[] if skip_trainers and training is None else want)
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
    P.PARAMS["regtest"]["MODEL2"] = MODEL2_ROUND * P.PARAMS["regtest"]["L"]
    rpc = rpc_for(d)

    def restart():
        nonlocal node
        node = subprocess.Popen([os.path.join(a.bin, "shbeebd"), f"-datadir={d}", "-regtest", f"-rpcport={RPCPORT}",
                                 f"-port={P2PPORT}", "-listen=0", "-fallbackfee=0.0001", "-printtoconsole=0",
                                 f"-testactivationheight=trainingmodel2@{P.PARAMS['regtest']['MODEL2']}"])
        for _ in range(120):
            try:
                rpc("getblockcount")
                return
            except Exception:
                time.sleep(0.5)

    node = None
    restart()
    try:
        for w in ("miner", "alice", "bob", "carol", "dave"):
            rpc("createwallet", w, False, False, "", False, True, True)   # load on startup (restart test)
        miner = rpc_for(d, "miner")
        miner_script = bytes.fromhex(miner("getaddressinfo", miner("getnewaddress"))["scriptPubKey"])
        ledger = P.Ledger(rpc)
        L = ledger.p["L"]
        node_rules = not a.python_only
        mine(rpc, ledger, miner_script, 101, node_rules)
        for w in ("alice", "bob", "carol", "dave"):
            miner("sendtoaddress", rpc_for(d, w)("getnewaddress"), 1)
        mine(rpc, ledger, miner_script, 1, node_rules)
        people = {}
        for i, w in enumerate(("alice", "bob", "carol", "dave")):
            people[w] = part.Participant(w, rpc_for(d, w), part.Store(os.path.join(d, "store-" + w), rpc, wait=30))
        urls = []
        for name in ("v1", "ft-v1", "v2"):     # the first node on a network brings the training text; peers fetch it
            rpc("importtrainingfile", os.path.join(HERE, P_TRAIN.CORPORA[name][0]))
        first = rpc("getblockcount") // L + 1
        plan = [  # (who skips training, {who: check_mode}, expected paid); later rounds: everyone honest
            ({"carol"}, {"dave": "fail_all"}, ["alice", "bob"]),
            (set(), {"carol": "forge_pass"}, ["alice", "bob", "dave"]),
            (set(), {}, ["alice", "bob", "carol", "dave"]),
        ]
        half = L // 2

        def mine_to(h):
            mine(rpc, ledger, miner_script, h - rpc("getblockcount"), node_rules)

        phase_scores, seen, waited = {}, [], False
        e = first
        while True:
            assert e < first + 30, f"schedule never completed: {seen}"
            cheats, modes, expect = plan[e - first] if e - first < len(plan) else (set(), {}, list(people))
            assert P.version_for(e, ledger.p) == 2
            mine_to(e * L - 1)                                   # tip = last block before round e
            st = ledger.state_for(e)
            phase = st["phase"]
            seen.append(phase)
            if e > first:
                # every block of round e pays round e-1's accepted trainers (checked on the real coinbase)
                if node_rules and e == first + 1:
                    res = mine(rpc, ledger, miner_script, 1, node_rules, skip_trainers=True)
                    assert res == "bad-cb-training", res
                    print(f"  block that skips paying the trainers: rejected by the node ({res})")
                    rpc("generatetoaddress", 1, miner("getnewaddress"), 1000000)
                    print("  node's built-in miner (generatetoaddress) pays the trainers too")
                else:
                    mine_to(e * L)
                h = e * L
                prev = ledger.round(e - 1)
                cb = rpc("getblock", rpc("getblockhash", h), 2)["tx"][0]
                got = [(o["scriptPubKey"]["hex"], round(o["value"] * P.COIN)) for o in cb["vout"][1:1 + len(prev["accepted"])]]
                assert got == ledger.payouts(h), (got, ledger.payouts(h))
                each = P.subsidy(h, ledger.p) * P.SHARE_PCT // 100 // len(prev["accepted"]) if prev["accepted"] else 0
                print(f"  block {h} coinbase pays round {e - 1}'s {len(prev['accepted'])} accepted trainers "
                      f"{each / P.COIN} SHBC each")
            if P.COMPLETE > phase >= P.stages_for(e, ledger.p):  # byte-v2 not active yet: wait like "complete"
                assert all(p.train_and_commit(e, urls) is None for p in people.values())
                mine_to((e + 1) * L - 1)
                info = ledger.round(e)
                assert not info["commits"] and info["canonical"] == info["base"] == P.init_fp("byte-v2"), info
                assert info["state"] == info["start"]
                if node_rules:
                    nv = rpc("gettraininginfo", e)
                    assert nv["schedule"]["phase"] == phase and nv["next_model"] == info["canonical"], nv
                print(f"round {e} [{P.phase_name(phase)}]: waiting for activation at round {MODEL2_ROUND} - nobody "
                      f"trains, no trainer pay; next model is byte-v2's fresh weights {info['canonical'][:12]}")
                waited = True
                e += 1
                continue
            if phase >= P.COMPLETE:
                assert all(p.train_and_commit(e, urls) is None for p in people.values())
                print(f"round {e}: schedule complete - nobody trains")
                mine_to((e + 1) * L - 1)
                info = ledger.round(e)
                assert not info["commits"] and not info["accepted"] and info["canonical"] == info["base"]
                if node_rules:
                    nv = rpc("gettraininginfo", e)
                    assert nv["schedule"]["phase"] == P.COMPLETE and nv["schedule"]["name"] == "complete", nv
                    assert not nv["accepted"] and nv["next_model"] == info["canonical"]
                mine_to((e + 1) * L + 2)
                assert ledger.payouts((e + 1) * L) == []
                cb = rpc("getblock", rpc("getblockhash", (e + 1) * L), 2)["tx"][0]
                assert all(o["scriptPubKey"]["hex"].startswith("6a") or o["scriptPubKey"]["hex"] == miner_script.hex()
                           for o in cb["vout"]), "complete round still paid trainers"
                print(f"  block {(e + 1) * L} pays no trainers (the whole subsidy goes to the miner)")
                break
            for w, p in people.items():
                p.cheat, p.check_mode = w in cheats, modes.get(w, "honest")
            t = time.time()
            for p in people.values():
                p.train_and_commit(e, urls)
            if phase == 2 and 2 not in phase_scores:        # byte-v2's first round starts from its fresh weights
                assert ledger.model_for(e) == P.init_fp("byte-v2")
                print(f"  byte-v2 starts from fresh weights {P.init_fp('byte-v2')[:12]}; its checkpoints are "
                      f"{P_TRAIN.checkpoint_size('byte-v2'):,} bytes (byte-v1: {P_TRAIN.checkpoint_size('byte-v1'):,})")
            print(f"round {e} [{P.phase_name(phase)}]: 4 trainers trained {ledger.p['STEPS']} steps each from model "
                  f"{ledger.model_for(e)[:12]} and committed ({time.time() - t:.1f}s)"
                  + (f"; {', '.join(sorted(cheats))} skipped half" if cheats else "")
                  + "".join(f"; {w} checks as {m}" for w, m in modes.items()))
            mine_to(e * L + half)                                # commit window done
            name = {p.commits[e]: w for w, p in people.items()}
            for w, p in people.items():
                for target, sl, ok, score in p.check(e):
                    print(f"  {w} checked {name[target]} slice {sl}: {'PASS' if ok else 'FAIL'}"
                          + (f" (held-out score {score:,})" if ok else ""))
            mine_to((e + 1) * L - 1)                             # check window done
            info = ledger.round(e)
            assert people["alice"].store.get(info["commits"][people["alice"].commits[e]]["fps"][0]).arch == \
                P.model_of(phase)
            for t in info["order"]:
                print(f"  {name[t]}: checks {info['result'][t]['jobs']}")
            acc = sorted(name[t] for t in info["accepted"])
            nxt = info["state"]
            print(f"  paid: {acc}; next shared model {info['canonical'][:12]}; schedule after: "
                  f"{P.phase_name(nxt['phase'])} ({nxt['nscored']} scored, best {nxt['best']:,}, {nxt['since']} without progress)")
            assert acc == expect, (acc, expect)
            if node_rules:
                nv = rpc("gettraininginfo", e)
                assert nv["version"] == 2 and nv["accepted"] == info["accepted"], nv
                for c in nv["commits"]:
                    st_ = [x["status"] if x["status"] != "none" else None for x in c["checks"]]
                    assert st_ == info["result"][c["txid"]]["jobs"], (st_, info["result"][c["txid"]])
                assert nv["next_model"] == info["canonical"]
                for key, ref in (("schedule", info["start"]), ("schedule_after", nxt)):
                    got = {k: nv[key][k] for k in ("phase", "scored_rounds", "best_score", "rounds_without_progress")}
                    assert got == {"phase": ref["phase"], "scored_rounds": ref["nscored"], "best_score": ref["best"],
                                   "rounds_without_progress": ref["since"]}, (key, got, ref)
            phase_scores.setdefault(phase, []).append(max(info["result"][t]["score"] for t in info["accepted"]))
            e += 1
        if node_rules:
            print("node's own ledger (gettraininginfo) agreed with the reference in every round, schedule included")
        assert seen[0] == 0 and set(seen) == {0, 1, 2, 3, P.COMPLETE} and seen == sorted(seen), seen
        print(f"phases by round: {seen} (0-1 byte-v1 pretrain/fine-tune, 2-3 byte-v2 pretrain/fine-tune, "
              f"{P.COMPLETE} complete) - switched automatically" + (", waited for byte-v2's activation" if waited else ""))
        print(f"best held-out score per round, by phase (held-out text changes each round): {phase_scores}")
        assert phase_scores[0][-1] > phase_scores[0][0], phase_scores
        # a restart keeps the same schedule (saved round results)
        if node_rules:
            before = rpc("gettraininginfo", e)
            rpc("stop")
            node.wait(timeout=60)
            restart()
            after = rpc("gettraininginfo", e)
            assert before == after, (before, after)
            print("after a node restart the schedule and models are the same (saved round results)")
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
