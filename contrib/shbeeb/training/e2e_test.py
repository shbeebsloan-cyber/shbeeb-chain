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
and fine-tune, then a wait for the model ladder's activation (round LADDER_ROUND), then byte-v3, byte-v4 and byte-v5
(each from its own fresh weights, on corpus-v3), then (from round TRANSFORMER_ROUND) tok-t1, the first transformer,
on corpus-v3 as word tokens, then a wait for tok-t2's activation (round TOKT2_ROUND), then tok-t2 (~126M weights,
checkpoints shared as pieces, shorter slices), then a wait for tok-t3's activation (round TOKT3_ROUND), then tok-t3
(~319M weights, the last pretrained model, 10 pieces, 1-step slices on regtest). The test stops once tok-t3 has
levelled off, then (from round SLM_ROUND) Shbeeb SLM (slm-1 on the conversation mix, at least FLOOR accepted
commits), Shbeeb AI 2 and Shbeeb AI 3 (each must beat the model before), then the subject phases, a subject at a
time; the test stops when the second subject is reached.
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
from concurrent.futures import ThreadPoolExecutor
import threading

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
LADDER_ROUND = 26               # the model ladder (byte-v3..v5) may train from this round
TRANSFORMER_ROUND = 30          # tok-t1 may train from this round
TOKT2_ROUND = 36                # tok-t2 may train from this round
TOKT3_ROUND = 42                # tok-t3 may train from this round
SLM_ROUND = 48                  # Shbeeb SLM and every phase after it may train from this round
LAST_PHASE = 14                 # stop once the second subject phase (Shbeeb AI Crypto) is reached
CHAT_TEXTS = os.environ.get("SHBEEB_CORPORA", os.path.expanduser("~/shbeeb-data/corpora"))   # make_corpus_v4.py output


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
    P.PARAMS["regtest"]["LADDER"] = LADDER_ROUND * P.PARAMS["regtest"]["L"]
    P.PARAMS["regtest"]["TRANSFORMER"] = TRANSFORMER_ROUND * P.PARAMS["regtest"]["L"]
    P.PARAMS["regtest"]["TOKT2"] = TOKT2_ROUND * P.PARAMS["regtest"]["L"]
    P.PARAMS["regtest"]["TOKT3"] = TOKT3_ROUND * P.PARAMS["regtest"]["L"]
    P.PARAMS["regtest"]["SLM"] = SLM_ROUND * P.PARAMS["regtest"]["L"]
    rpc = rpc_for(d)

    def restart():
        nonlocal node
        node = subprocess.Popen([os.path.join(a.bin, "shbeebd"), f"-datadir={d}", "-regtest", f"-rpcport={RPCPORT}",
                                 f"-port={P2PPORT}", "-listen=0", "-fallbackfee=0.0001", "-printtoconsole=0",
                                 "-trainingkeepnew=5400",  # delete unneeded files after 90 min, not 3 h; more than training a round takes
                                 f"-testactivationheight=trainingmodel2@{P.PARAMS['regtest']['MODEL2']}",
                                 f"-testactivationheight=trainingladder@{P.PARAMS['regtest']['LADDER']}",
                                 f"-testactivationheight=trainingtransformer@{P.PARAMS['regtest']['TRANSFORMER']}",
                                 f"-testactivationheight=trainingtokt2@{P.PARAMS['regtest']['TOKT2']}",
                                 f"-testactivationheight=trainingtokt3@{P.PARAMS['regtest']['TOKT3']}",
                                 f"-testactivationheight=trainingslm@{P.PARAMS['regtest']['SLM']}"])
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
        # SHBEEB_E2E_DEVICE=cuda (or mps) trains and checks on that GPU; default the exact CPU backend
        dev = os.environ.get("SHBEEB_E2E_DEVICE", "cpu")
        backend = P_TRAIN.CPU() if dev == "cpu" else P_TRAIN.Torch(dev)
        print(f"trainers and checkers run on {backend.name if hasattr(backend, 'name') else dev}")
        node_lock = threading.Lock()      # trainers run side by side but share this one node: one file import at a time

        def store_rpc(*args):
            with node_lock:
                return rpc(*args)
        for i, w in enumerate(("alice", "bob", "carol", "dave")):
            people[w] = part.Participant(w, rpc_for(d, w), part.Store(os.path.join(d, "store-" + w), store_rpc, wait=30),
                                         backend=backend)
        urls = []
        for name in ("v1", "ft-v1", "v2", "v3"):     # the first node on a network brings the training text; peers fetch it
            rpc("importtrainingfile", os.path.join(HERE, P_TRAIN.CORPORA[name][0]))
        for name in ("shbeeb-v1", "talk-v1", "wiki-v1", "ai-v1", "crypto-v1"):   # the texts after tok-t3
            f = P_TRAIN.CORPORA[name][0]
            rpc("importtrainingfile", os.path.join(HERE, f) if os.path.exists(os.path.join(HERE, f)) else os.path.join(CHAT_TEXTS, f))
        first = rpc("getblockcount") // L + 1
        plan = [  # (who skips training, {who: check_mode}, expected paid); later rounds: everyone honest
            ({"carol"}, {"dave": "fail_all"}, ["alice", "bob"]),
            (set(), {"carol": "forge_pass"}, ["alice", "bob", "dave"]),
            (set(), {}, ["alice", "bob", "carol", "dave"]),
        ]
        half = L // 2

        def mine_to(h):
            mine(rpc, ledger, miner_script, h - rpc("getblockcount"), node_rules)

        phase_scores, seen, waited = {}, [], set()
        e = first
        while True:
            assert e < first + 140, f"schedule never reached phase {LAST_PHASE}: {seen}"
            cheats, modes, expect = plan[e - first] if e - first < len(plan) else (set(), {}, list(people))
            assert P.version_for(e, ledger.p) == 2
            mine_to(e * L - 1)                                   # tip = last block before round e
            st = ledger.state_for(e)
            phase = st["phase"]
            if phase >= LAST_PHASE:                              # the second subject: the ladder ran to the end
                assert phase == LAST_PHASE, phase
                break
            seen.append(phase)
            # tok-t2/t3 rounds: two trainers (checkpoints of 252 / 639 MB; four trainers' would need far more disk)
            trainers = people if P.model_of(phase) not in P.BIG_MODELS else {w: people[w] for w in ("alice", "bob")}
            if e - first >= len(plan):
                expect = sorted(trainers)
            free = shutil.disk_usage(d).free
            need = 6e9 + 4 * len(trainers) * P_TRAIN.checkpoint_size(P.model_of(phase))   # ~2 rounds of 6 slices kept
            assert free > need, f"only {free / 1e9:.1f} GB of disk left (want {need / 1e9:.1f}): stopping before it fills up"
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
            if phase >= P.stages_for(e, ledger.p):            # its upgrade isn't active yet: wait
                upgrade = (MODEL2_ROUND if phase < 4 else LADDER_ROUND if phase < 7 else TRANSFORMER_ROUND if phase < 8
                           else TOKT2_ROUND if phase < 9 else TOKT3_ROUND if phase < 10 else SLM_ROUND)
                assert all(p.train_and_commit(e, urls) is None for p in people.values())
                mine_to((e + 1) * L - 1)
                info = ledger.round(e)
                fresh = P.model_of(phase)
                assert not info["commits"] and info["canonical"] == info["base"] == P.init_fp(fresh), info
                assert info["state"] == info["start"]
                if node_rules:
                    nv = rpc("gettraininginfo", e)
                    assert nv["schedule"]["phase"] == phase and nv["next_model"] == info["canonical"], nv
                print(f"round {e} [{P.phase_name(phase)}]: waiting for activation at round {upgrade} - nobody "
                      f"trains, no trainer pay; next model is {fresh}'s fresh weights {info['canonical'][:12]}")
                waited.add(upgrade)
                e += 1
                continue
            for w, p in people.items():
                p.cheat, p.check_mode = w in cheats, modes.get(w, "honest")
            t = time.time()
            # trainers are independent (own wallet, store and model copy): train them side by side. The heavy numpy
            # and torch calls release the GIL, so threads use more than one core; results are the same as one by one.
            with ThreadPoolExecutor(len(trainers)) as ex:
                list(ex.map(lambda p: p.train_and_commit(e, urls), trainers.values()))
            if phase in (2, 4, 5, 6, 7, 8, 9, 10, 11, 12) and phase not in phase_scores:   # a new model's first round: fresh weights
                m = P.model_of(phase)
                assert ledger.model_for(e) == P.init_fp(m)
                print(f"  {m} starts from fresh weights {P.init_fp(m)[:12]}; its checkpoints are "
                      f"{P_TRAIN.checkpoint_size(m):,} bytes"
                      + (f" in {len(P_TRAIN.pieces(bytes(P_TRAIN.checkpoint_size(m))))} pieces" if P_TRAIN.pieced(m) else "")
                      + f"; {P.slice_len(phase, ledger.p)} steps per slice")
            print(f"round {e} [{P.phase_name(phase)}]: {len(trainers)} trainers trained {P.slice_len(phase, ledger.p) * (ledger.p['STEPS'] // ledger.p['SLICE'])} steps each from model "
                  f"{ledger.model_for(e)[:12]} and committed ({time.time() - t:.1f}s)"
                  + (f"; {', '.join(sorted(cheats))} skipped half" if cheats else "")
                  + "".join(f"; {w} checks as {m}" for w, m in modes.items()))
            mine_to(e * L + half)                                # commit window done
            name = {p.commits[e]: w for w, p in trainers.items()}
            with ThreadPoolExecutor(len(trainers)) as ex:      # checkers are independent too
                checked = dict(zip(trainers, ex.map(lambda p: p.check(e), trainers.values())))
            for w, p in trainers.items():
                for target, sl, ok, score in checked[w]:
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
                    got = {k: nv[key][k] for k in ("phase", "scored_rounds", "best_score", "rounds_without_progress",
                                                   "accepted_commits", "previous_best_score")}
                    assert got == {"phase": ref["phase"], "scored_rounds": ref["nscored"], "best_score": ref["best"],
                                   "rounds_without_progress": ref["since"], "accepted_commits": ref["work"],
                                   "previous_best_score": ref["prev_best"]}, (key, got, ref)
            phase_scores.setdefault(phase, []).append(max(info["result"][t]["score"] for t in info["accepted"]))
            e += 1
        if node_rules:
            print("node's own ledger (gettraininginfo) agreed with the reference in every round, schedule included")
        assert seen[0] == 0 and set(seen) == set(range(LAST_PHASE)) and seen == sorted(seen), seen
        assert LADDER_ROUND in waited and TOKT2_ROUND in waited and TOKT3_ROUND in waited, waited
        mine_to(e * L)                                           # round e's first block: the round has started
        if node_rules:
            nv = rpc("gettraininginfo", e)
            assert nv["schedule"]["phase"] == LAST_PHASE and nv["schedule"]["name"] == P.phase_name(LAST_PHASE), nv["schedule"]
            assert nv["schedule"]["active"], nv["schedule"]
            assert nv["schedule_rule"]["ladder_height"] == LADDER_ROUND * L, nv
            assert nv["schedule_rule"]["transformer_height"] == TRANSFORMER_ROUND * L, nv
            assert nv["schedule_rule"]["tokt2_height"] == TOKT2_ROUND * L, nv
            assert nv["schedule_rule"]["tokt3_height"] == TOKT3_ROUND * L, nv
            assert nv["schedule_rule"]["slm_height"] == SLM_ROUND * L, nv
        print(f"phases by round: {seen} (0-1 byte-v1, 2-3 byte-v2, 4-6 the ladder byte-v3/v4/v5, 7 tok-t1, 8 tok-t2, "
              f"9 tok-t3, 10 Shbeeb SLM, 11 Shbeeb AI 2, 12 Shbeeb AI 3, 13 the first subject; now {P.phase_name(LAST_PHASE)}) - switched automatically, waited for "
              f"activations at rounds {sorted(waited)}")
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
