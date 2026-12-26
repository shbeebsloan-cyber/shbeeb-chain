#!/usr/bin/env python3
"""shbeeb-trainer: earn SHBC by training the network's shared AI model (proof of training v1).

Runs next to your Shbeeb node. Every round (60 blocks, about 2 hours) it:
  1. downloads the shared model and trains it on your GPU (or CPU),
  2. publishes its checkpoints and posts a commit (costs a 0.001 SHBC ticket plus a tiny fee),
  3. replays a random slice of another trainer's work when the chain assigns it, and posts the verdict.
Trainers who pass their check and do their own check split 25% of every block reward of the next round.
Blocks only come while someone mines, so rounds move at the network's pace.

  python shbeeb_trainer.py --testnet4                  (reads the node's cookie from the usual data folder)
  python shbeeb_trainer.py --testnet4 --wallet main --device cpu
"""
import argparse
import base64
import http.client
import json
import os
import sys
import time
from urllib.parse import quote

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import participant as part   # noqa: E402
import protocol as P         # noqa: E402
import ptrain                # noqa: E402

PORTS = {"main": 9732, "testnet4": 19732, "regtest": 19743}


def default_datadir():
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/Shbeeb")
    if os.name == "nt":
        return os.path.join(os.environ["LOCALAPPDATA"], "Shbeeb")
    return os.path.expanduser("~/.shbeeb")


def make_rpc(port, datadir, sub, wallet, user=None, password=None):
    # Replaying the ledger takes thousands of calls. One socket per call can exhaust Windows ports.
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=300)
    path = "/wallet/" + quote(wallet, safe="") if wallet else "/"
    last_used = 0

    def call(method, *params):
        nonlocal last_used
        if user:
            creds = f"{user}:{password}"
        else:
            with open(os.path.join(datadir, sub, ".cookie")) as cookie:
                creds = cookie.read().strip()
        headers = {"Authorization": "Basic " + base64.b64encode(creds.encode()).decode(),
                   "Content-Type": "application/json"}
        body = json.dumps({"jsonrpc": "1.0", "id": 0, "method": method, "params": params}).encode()
        if time.monotonic() - last_used > 5:
            conn.close()
        for attempt in range(2):
            try:
                conn.request("POST", path, body, headers)
                with conn.getresponse() as response:
                    data = response.read()
                last_used = time.monotonic()
                break
            except (OSError, http.client.HTTPException):
                conn.close()
                # A disconnected request may already have run. Never repeat a wallet operation.
                if attempt or method not in ("getblock", "getblockhash", "getblockcount",
                                              "getblockchaininfo", "gettrainingfile", "listwallets"):
                    raise
        r = json.loads(data)
        if r.get("error"):
            raise RuntimeError(f"{method}: {r['error'].get('message')}")
        return r["result"]
    call.close = conn.close
    return call


def pick_backend(name):
    if name == "cpu":
        return ptrain.CPU()
    if name != "auto":
        return ptrain.Torch(name)
    try:
        import torch
        if torch.cuda.is_available():
            return ptrain.Torch("cuda")
        if torch.backends.mps.is_available():
            return ptrain.Torch("mps")
    except ImportError:
        pass
    return ptrain.CPU()   # DirectML is slower than numpy for this small model, so Windows uses the CPU


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


FINAL_BLOCKS = 4   # blocks before the end of the check window when a still-missing checkpoint counts as withheld


def check_window(me, epoch, blocks_left):
    # Reserve the last block for inclusion. Allow 45 seconds per earlier block for
    # polling across all pieces, merges and delta fallbacks. Local reads still work.
    final = blocks_left <= FINAL_BLOCKS
    budget = (blocks_left - 1) * 45 if final else 40
    me.store.deadline = time.monotonic() + budget
    try:
        return me.check(epoch, final=final)
    finally:
        me.store.deadline = None


def until_block(me, height, step):
    """Run step() with every wait for peers' files cut off once the chain reaches `height`, so a missing checkpoint
    can't hold the trainer past the window that matters (its own commit, then its checks)."""
    me.store.stop_height = height
    try:
        return step()
    finally:
        me.store.stop_height = None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    net = ap.add_mutually_exclusive_group()
    net.add_argument("--testnet4", action="store_true")
    net.add_argument("--regtest", action="store_true")
    ap.add_argument("--datadir", default=default_datadir())
    ap.add_argument("--rpcport", type=int)
    ap.add_argument("--rpcuser")
    ap.add_argument("--rpcpassword")
    ap.add_argument("--wallet", help="wallet name (needed when the node has several loaded)")
    ap.add_argument("--device", default="auto", help="auto, cpu, cuda, mps or dml")
    ap.add_argument("--store", default=os.path.expanduser("~/shbeeb-node/checkpoints"))
    ap.add_argument("--poll", type=float, default=10)
    ap.add_argument("--expert", help="once experts begin (Shbeeb AI 3 done): the lane to train, 'general' or a subject ("
                    + ", ".join(P.SUBJECTS) + "); default: picked from the wallet name, which spreads trainers evenly")
    ap.add_argument("--once", action="store_true", help="exit after the first round you complete (for tests)")
    a = ap.parse_args()
    chain = "regtest" if a.regtest else "testnet4" if a.testnet4 else "main"
    sub = {"main": "", "testnet4": "testnet4", "regtest": "regtest"}[chain]
    rpc = make_rpc(a.rpcport or PORTS[chain], a.datadir, sub, None, a.rpcuser, a.rpcpassword)
    wallet = a.wallet
    if not wallet:
        loaded = rpc("listwallets")
        if len(loaded) != 1:
            sys.exit(f"the node has {len(loaded)} wallets loaded; pick one with --wallet")
        wallet = loaded[0]
    wrpc = make_rpc(a.rpcport or PORTS[chain], a.datadir, sub, wallet, a.rpcuser, a.rpcpassword)
    store = part.Store(os.path.join(a.store, chain), rpc)
    backend = pick_backend(a.device)
    lane = None
    if a.expert:
        names = ["general"] + [x.lower() for x in P.SUBJECTS]
        if a.expert.lower() not in names:
            sys.exit(f"--expert must be one of: {', '.join(names)}")
        lane = names.index(a.expert.lower())
    me = part.Participant(wallet, wrpc, store, backend, lane=lane)
    me.ledger = P.Ledger(rpc)
    p = me.ledger.p
    L, half = p["L"], p["L"] // 2
    state_path = os.path.join(a.store, chain, f"state-{wallet}.json")
    state = json.load(open(state_path)) if os.path.exists(state_path) else {"commits": {}, "checked": [], "reported": []}
    me.commits = {int(k): v for k, v in state["commits"].items()}

    def save():
        state["commits"] = {str(k): v for k, v in me.commits.items()}
        json.dump(state, open(state_path + ".tmp", "w"))
        os.replace(state_path + ".tmp", state_path)

    log(f"shbeeb-trainer on {chain}, wallet '{wallet}', training on {backend.name}; checkpoints and training text "
        f"are shared peer to peer by the node ({rpc('listtrainingfiles')['dir']})")
    nsl = p["STEPS"] // p["SLICE"]
    log(f"rounds are {L} blocks: commit in the first {half}, check in the rest; {p['STEPS']} steps per round "
        f"({', '.join(str(p[k] * nsl) + ' for ' + m for m, k in P.BIG_MODELS.items())})")
    last, last_phase, active = None, None, False
    while True:
        try:
            h = rpc("getblockcount")
            e, off = h // L, h % L
            if h != last:
                last = h
                phase = "commit" if off < half else "check"
                log(f"block {h}: round {e}, {phase} window ({off + 1}/{L})")
                st = me.ledger.state_for(e)
                now_active = st["phase"] < P.stages_for(e, p)
                if (st["phase"], now_active) != (last_phase, active):
                    last_phase, active = st["phase"], now_active
                    upgrade = p["MODEL2"] if st["phase"] < 4 else p["LADDER"] if st["phase"] < 7 else p["TRANSFORMER"]
                    log(f"round {e}: network schedule is at phase {st['phase']} ({P.phase_name(st['phase'])})"
                        + (f" - waiting for its upgrade to activate at block {upgrade:,}" if not active else
                           f"; {st['nscored']} scored rounds, best {st['best']:,}, {st['since']} without progress"
                           f" (switches after {p['MIN']}+ rounds and {p['PATIENCE']} in a row without progress)"))
            # report finished rounds we took part in
            for k in sorted(me.commits):
                v3 = P.version_for(k, p) >= 3
                if v3 and k < e - 1 and k not in state["reported"]:      # v3: final once round k+1 has ended
                    fin = me.ledger.round(k + 1)["final_prev"]
                    if me.ledger.round(k + 1)["end_hash"] and fin:
                        mine = me.commits[k]
                        if mine in fin["paid"]:
                            each = P.subsidy(h, p) * P.SHARE_PCT // 100 // len(fin["paid"])
                            log(f"round {k}: FINAL - you get {each / P.COIN:g} SHBC in each block of round {k + 2}, "
                                f"and your deposit back in its first block")
                        elif mine in fin["protected"]:
                            log((f"round {k}: no reward (failed or missing checks), but your deposit comes back from block "
                                 f"{(k + 2) * L} on" if P.fair_on(k, p) else
                                 f"round {k}: incorrect check, no reward. Your deposit returns in block {(k + 2) * L}")
                                + (f" (dispute {fin['outcome'][mine]})" if mine in fin["outcome"] else ""))
                        else:
                            log(f"round {k}: not paid; your deposit is not returned"
                                + (f" (dispute {fin['outcome'][mine]})" if mine in fin["outcome"] else ""))
                        for t, d in me.disputes.items():       # outcomes go by target, with fair checks by dispute
                            oc = fin["outcome"].get(t) or fin["outcome"].get(d)
                            if oc:
                                log(f"round {k}: your dispute against {t[:16]} {oc}"
                                    + (" - bond back" + (" plus a reward from the cheater's deposit" if oc == "won" and t != mine
                                                         else "") if oc in ("won", "undecided") else " - bond lost"))
                        state["reported"].append(k)
                        save()
                elif not v3 and k < e and k not in state["reported"]:
                    info = me.ledger.round(k)
                    if info["end_hash"]:
                        mine = me.commits[k]
                        if mine in info["accepted"]:
                            each = P.subsidy(h, p) * P.SHARE_PCT // 100 // len(info["accepted"])
                            log(f"round {k}: ACCEPTED - you get {each / P.COIN:g} SHBC in each block of round {k + 1}")
                        else:
                            res = info["result"].get(mine)
                            mine_jobs = [info["result"][t]["jobs"][j] for t, js in info["assign"].items()
                                         for j, (c, _) in enumerate(js) if c == mine]
                            why = ("not enough trainers to check each other" if mine not in info["assign"] else
                                   f"failed its checks ({res['jobs']})" if not res["ok"] else
                                   "your own checks were missing or didn't count" if None in mine_jobs
                                   or "forged" in mine_jobs else
                                   "you failed a trainer the other checkers proved honest")
                            log(f"round {k}: not paid ({why})")
                        state["reported"].append(k)
                        save()
            # commit early in the round (leave 2 blocks of margin so it confirms inside the window)
            if e not in me.commits and off <= half - 3 and active:
                bal = wrpc("getbalance")
                dep = P.deposit_for(h + 1, p) / P.COIN
                need = 0.002 + (dep if P.version_for(e, p) >= 3 else 0)
                if bal < need:
                    log(f"wallet balance {bal} SHBC is too low for a ticket (0.001)"
                        + (f", the {dep:g} SHBC deposit" if need > 0.002 else "")
                        + " and fees; mine or receive some")
                elif (stuck := part.upload_backlog(rpc("listtrainingfiles")["files"])) and off < part.UPLOAD_HOLD_BLOCKS:
                    if state.get("upload_warned") != h:
                        state["upload_warned"] = h
                        left = sum(f["size"] - min(f["served_bytes"], f["size"]) for f in stuck)
                        log(f"WARNING: your upload can't keep up: {len(stuck)} of your checkpoint files were asked for "
                            f"by other nodes but haven't fully reached any of them ({left / 1e6:.0f} MB still to send). "
                            f"Nobody else has them, so other trainers can't build the next model from them. Holding off "
                            f"this round's commit until block {e * L + part.UPLOAD_HOLD_BLOCKS} to let them get out; "
                            f"check your upload speed or run the trainer somewhere with more upload.")
                else:
                    if stuck:
                        log(f"WARNING: {len(stuck)} of your checkpoint files still haven't fully reached another node; "
                            f"committing anyway (block {h}). If this keeps happening, your upload is too slow.")
                    t = time.time()
                    txid = until_block(me, e * L + half - 2, lambda: me.train_and_commit(e))
                    save()
                    what = f" of {P.lane_name(me.last_lane)}" if me.last_lane is not None else ""
                    log(f"round {e}: trained {P.slice_len(me.ledger.state_for(e)['phase'], p) * (p['STEPS'] // p['SLICE'])} steps{what} in {time.time() - t:.1f}s, committed {txid[:16]}")
                    if me.fell_back and me.fell_back[0] == e:
                        log(f"round {e}: trained from the FALLBACK model {me.ledger.fallback_for(e)[:12]}: this round's model "
                            f"couldn't be built ({me.fell_back[1]}). You are still checked and paid as usual.")
            # v3: appeal our own wrongly failed commit and spot-check last round's winners (commit window only)
            watched = state.setdefault("watched", [])
            if (P.version_for(e, p) >= 3 and e >= 1 and (e - 1) not in watched and off <= half - 3
                    and P.version_for(e - 1, p) >= 3 and wrpc("getbalance") >= p["BOND"] / P.COIN + 0.002):
                for t, why in until_block(me, e * L + half - 2, lambda: me.watch(e - 1)):
                    log(f"round {e - 1}: disputed {t[:16]} ({'appeal of our own commit' if why == 'appeal' else 'replay did not match'}),"
                        f" bond {p['BOND'] / P.COIN:g} SHBC")
                watched.append(e - 1)
                save()
            # our check (and v3 jury duty), once the assignment exists
            # A checkpoint we need may still be on its way from a slow peer: keep retrying through the window and only
            # count it as withheld (FAIL) in the last FINAL_BLOCKS blocks, or an honest checker loses its deposit.
            if off >= half and e in me.commits and e not in state["checked"] and off <= L - 2:
                jobs = check_window(me, e, L - off)
                if jobs is None:
                    if state.get("waiting") != [e, me.missing]:
                        log(f"round {e}: waiting for checkpoint{'s' if len(me.missing) > 1 else ''} "
                            f"{', '.join(fp[:12] for fp in me.missing)} from peers before checking "
                            f"(final pass starts at block {e * L + L - FINAL_BLOCKS})")
                        state["waiting"] = [e, me.missing]
                else:
                    for target, sl, ok, score in jobs:
                        log(f"round {e}: checked {target[:16]} slice {sl} - {'PASS' if ok else 'FAIL'}"
                            + (f", held-out score {score:,}" if ok else f" ({me.why.get((target, sl), 'no reason recorded')})"))
                    if not jobs:
                        log(f"round {e}: no check assigned (fewer than 2 trainers this round)")
                    # Keep the evidence across restarts even when the launcher truncates stdout.
                    failures = [{"target": t, "slice": sl, "reason": me.why.get((t, sl), "unknown")}
                                for t, sl, ok, _ in jobs if not ok]
                    if failures:
                        state.setdefault("failed_checks", {})[str(e)] = failures
                    state["checked"].append(e)
                    save()
            if a.once and any(k < e for k in state["reported"]):
                return
        except Exception as ex:   # keep going; the next poll retries
            log(f"error: {ex}")
        time.sleep(a.poll)


if __name__ == "__main__":
    main()
