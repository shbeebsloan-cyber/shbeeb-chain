"""Shbeeb proof of training (v1 and v2): the consensus rules as a reference implementation.

Everything here is computed from chain data only (plus, for trainers and checkers, the exact trainer in
ptrain.py). The node's C++ ledger must give the same answers; tests compare the two.

Round (epoch) e covers heights [e*L, (e+1)*L).
  commit window  [e*L, e*L + L/2)   trainers post commits
  check window   [e*L + L/2, (e+1)*L)   assigned checkers post verdicts
  rewards        every block of round e+1 pays round e's accepted trainers SHARE_PCT% of the subsidy.

Transactions (output 0 is OP_RETURN with the payload):
  commit:  "SHBT" 01 'C' epoch:u32 base_fp:32 nslices:u16 fps:32*nslices url_len:u8 url
           output 1 = the trainer's ticket (>= MIN_TICKET); its scriptPubKey is where rewards go.
  verdict: "SHBT" 01 'V' epoch:u32 target_txid:32 slice:u16 result:u8 score:u64
           input 0 must spend the checker's own ticket (checker_commit_txid:1), proving who checks.
Integers are little-endian; txids are in display (RPC) byte order.

v2 (rounds starting at or after PARAMS[...]["V2"]; payload version byte 2) closes v1's lazy-checker hole:
  commit:  "SHBT" 02 'C' epoch:u32 base_fp:32 nslices:u16 fps:32*nslices wits:32*nslices url_len:u8 url
           wits[s] = SHA256(fingerprint of the model one step before the end of slice s). The trainer keeps that
           fingerprint to itself, so only someone who replayed the slice can reveal it.
  verdict: "SHBT" 02 'V' epoch:u32 count:u8 then count entries of
           target_txid:32 slice:u16 result:u8 score:u64 [reveal:32 if result is pass]
           one transaction covers all of a checker's jobs; input 0 spends its ticket (so only one ever counts).
  Each commit gets k = min(3, n-1) checkers on k different slices. A pass counts only if SHA256(reveal) matches
  the commit's wit for that slice. A commit is accepted when 2 * valid passes > k. A trainer is paid if it is
  accepted and did its own duty: an entry for every job, no forged pass, and no fail on a commit that was
  accepted (a griefing fail). The score of an accepted commit is the lowest score among its valid passes.

Automatic schedule (no developer key, no vote): every node measures training from chain data alone and moves
through STAGES on its own. A round's score is the score of the commit that becomes the next model; rounds with
nothing accepted don't count. In each phase the network tracks the best score so far; a round that beats it by
more than 1/GAIN is progress. A phase is complete once it has at least MIN scored rounds and PATIENCE scored rounds
in a row without progress. Then the next round starts the next phase from the last model (weights carry over):
  phase 0  pretrain  byte-v1 on corpus-v1 (held-out score on corpus-v1)
  phase 1  finetune  byte-v1 on corpus-ft-v1 at half the learning rate (held-out score on corpus-ft-v1)
  phase 2  complete  no commits count and no training rewards are paid, until a next model is added to STAGES.
"""
import hashlib
import struct

MAGIC, VERSION = b"SHBT", 1
MAX_CHECKERS = 3                # v2
MAX_PAYOUTS = 1000              # paid per round: highest scores first, ties to the lowest txid
MAX_TICKET_SCRIPT = 34          # bytes of the ticket's scriptPubKey
MIN_TICKET = 100_000            # sats; also the cost of spamming commits
SHARE_PCT = 25                  # of the block subsidy (fees always go to the miner)
COIN = 100_000_000
PARAMS = {
    "main":     dict(L=60, STEPS=600, SLICE=60, HELDOUT=4, HALVING=1_050_000, V2=0, MIN=24, PATIENCE=12, GAIN=200),
    "testnet4": dict(L=60, STEPS=600, SLICE=60, HELDOUT=4, HALVING=1_050_000, V2=360, MIN=24, PATIENCE=12, GAIN=200),
    "regtest":  dict(L=12, STEPS=60, SLICE=10, HELDOUT=2, HALVING=150, V2=0, MIN=2, PATIENCE=1, GAIN=1),
}
STAGES = [("byte-v1", "pretrain"), ("byte-v1", "finetune")]   # index = phase; ptrain.PHASES says how to train each
COMPLETE = len(STAGES)
SCORE_CAP = 1 << 40             # scores above this count as this in the schedule math (keeps it in 64 bits)
START_STATE = {"phase": 0, "nscored": 0, "best": 0, "since": 0}


def phase_name(phase):
    return "complete" if phase >= COMPLETE else f"{STAGES[phase][0]} {STAGES[phase][1]}"


def advance(state, round_score, p):
    """State after a round that ran in state["phase"]. round_score is None if nothing was accepted."""
    if state["phase"] >= COMPLETE or round_score is None:
        return dict(state)
    s = min(round_score, SCORE_CAP)
    st = dict(state, nscored=state["nscored"] + 1)
    if s * p["GAIN"] > st["best"] * (p["GAIN"] + 1):
        st["best"], st["since"] = s, 0
    else:
        st["since"] += 1
    if st["nscored"] >= p["MIN"] and st["since"] >= p["PATIENCE"]:
        st = dict(START_STATE, phase=st["phase"] + 1)
    return st
GENESIS_MODEL_SEED = "shbeeb-model-v1"


def subsidy(height, p):
    halvings = height // p["HALVING"]
    return 0 if halvings >= 64 else (10 * COIN) >> halvings


def version_for(e, p):
    return 2 if e * p["L"] >= p["V2"] else 1


def witness(reveal_fp):
    """v2: what a commit publishes for the fingerprint one step before a slice's end."""
    return hashlib.sha256(bytes.fromhex(reveal_fp)).hexdigest()


def encode_commit(epoch, base_fp, fps, url, wits=None):
    """v1 if wits is None, else v2."""
    u = url.encode()
    ver = 1 if wits is None else 2
    return (MAGIC + bytes([ver]) + b"C" + struct.pack("<I", epoch) + bytes.fromhex(base_fp)
            + struct.pack("<H", len(fps)) + b"".join(bytes.fromhex(f) for f in fps)
            + (b"".join(bytes.fromhex(w) for w in wits) if wits is not None else b"") + bytes([len(u)]) + u)


def encode_verdict(epoch, target_txid, slice_, ok, score):
    return (MAGIC + bytes([VERSION]) + b"V" + struct.pack("<I", epoch) + bytes.fromhex(target_txid)
            + struct.pack("<HBQ", slice_, 1 if ok else 0, score))


def encode_verdicts(epoch, entries):
    """v2: entries = [(target_txid, slice, ok, score, reveal_fp or None)]."""
    out = MAGIC + bytes([2]) + b"V" + struct.pack("<IB", epoch, len(entries))
    for target, slice_, ok, score, reveal in entries:
        out += bytes.fromhex(target) + struct.pack("<HBQ", slice_, 1 if ok else 0, score)
        if ok:
            out += bytes.fromhex(reveal)
    return out


def decode(data):
    """Payload bytes -> dict, or None if it isn't a well-formed v1 payload."""
    try:
        if data[:4] != MAGIC or len(data) < 6 or data[4] not in (1, 2):
            return None
        ver, kind, body = data[4], data[5:6], data[6:]
        if kind == b"C":
            epoch, = struct.unpack_from("<I", body, 0)
            base = body[4:36].hex()
            n, = struct.unpack_from("<H", body, 36)
            per = 64 if ver == 2 else 32
            fps = [body[38 + 32 * i:70 + 32 * i].hex() for i in range(n)]
            wits = [body[38 + 32 * (n + i):70 + 32 * (n + i)].hex() for i in range(n)] if ver == 2 else None
            off = 38 + per * n
            ulen = body[off]
            url = body[off + 1:off + 1 + ulen]
            if len(url) != ulen or len(body) != off + 1 + ulen:
                return None
            return {"kind": "C", "ver": ver, "epoch": epoch, "base": base, "fps": fps, "wits": wits,
                    "url": url.decode("utf-8", "replace")}
        if kind == b"V" and ver == 2:
            epoch, count = struct.unpack_from("<IB", body, 0)
            off, entries = 5, []
            for _ in range(count):
                target = body[off:off + 32].hex()
                slice_, ok, score = struct.unpack_from("<HBQ", body, off + 32)
                off += 43
                if ok > 1 or len(target) != 64:
                    return None
                reveal = None
                if ok:
                    if len(body) < off + 32:
                        return None
                    reveal = body[off:off + 32].hex()
                    off += 32
                entries.append({"target": target, "slice": slice_, "ok": bool(ok), "score": score, "reveal": reveal})
            if off != len(body):
                return None
            return {"kind": "V", "ver": 2, "epoch": epoch, "entries": entries}
        if kind == b"V" and ver == 1 and len(body) == 4 + 32 + 2 + 1 + 8:
            epoch, = struct.unpack_from("<I", body, 0)
            slice_, ok, score = struct.unpack_from("<HBQ", body, 36)
            if ok > 1:
                return None
            return {"kind": "V", "ver": 1, "epoch": epoch, "target": body[4:36].hex(), "slice": slice_,
                    "ok": bool(ok), "score": score}
    except (struct.error, IndexError):
        return None
    return None


def op_return_data(script_hex):
    """Data of an 'OP_RETURN <single push>' script, else None."""
    s = bytes.fromhex(script_hex)
    if len(s) < 2 or s[0] != 0x6A:
        return None
    op, i = s[1], 2
    if op <= 75:
        n = op
    elif op == 0x4C and len(s) >= 3:
        n, i = s[2], 3
    elif op == 0x4D and len(s) >= 4:
        n, i = struct.unpack_from("<H", s, 2)[0], 4
    else:
        return None
    return s[i:i + n] if len(s) == i + n else None


def assignment(commit_txids, h_hex, nslices):
    """{target_txid: (checker_txid, slice)} for sorted commit txids, from the block hash h_hex."""
    n = len(commit_txids)
    if n < 2:
        return {}
    r = int(h_hex, 16) % (n - 1)
    out = {}
    for i, t in enumerate(commit_txids):
        s = int.from_bytes(hashlib.sha256(bytes.fromhex(h_hex) + bytes.fromhex(t)).digest(), "big") % nslices
        out[t] = (commit_txids[(i + 1 + r) % n], s)
    return out


def assignment_v2(commit_txids, h_hex, nslices):
    """{target_txid: [(checker_txid, slice), ...]}: k = min(MAX_CHECKERS, n-1) distinct checkers on distinct slices."""
    n = len(commit_txids)
    if n < 2:
        return {}
    k = min(MAX_CHECKERS, n - 1)
    r = int(h_hex, 16) % (n - 1)
    out = {}
    for i, t in enumerate(commit_txids):
        b = int.from_bytes(hashlib.sha256(bytes.fromhex(h_hex) + bytes.fromhex(t)).digest(), "big") % nslices
        out[t] = [(commit_txids[(i + 1 + (r + j) % (n - 1)) % n], (b + j) % nslices) for j in range(k)]
    return out


class Ledger:
    """Reads the chain through RPC and applies the rules. Caches finished rounds."""

    def __init__(self, rpc):
        self.rpc = rpc
        self.chain = rpc("getblockchaininfo")["chain"]
        self.p = PARAMS[self.chain]
        self.rounds = {}
        self._genesis_fp = None

    def genesis_fp(self):
        if self._genesis_fp is None:
            import ptrain
            self._genesis_fp = ptrain.Model(GENESIS_MODEL_SEED).fingerprint()
        return self._genesis_fp

    def block(self, h):
        return self.rpc("getblock", self.rpc("getblockhash", h), 2)

    def epoch_seed(self, e):
        return self.rpc("getblockhash", max(e * self.p["L"] - 1, 0))

    def model_for(self, e):
        """Fingerprint of the shared model that round e trains from."""
        return self.genesis_fp() if e <= 0 else self.round(e - 1)["canonical"]

    def state_for(self, e):
        """Schedule state round e runs in (phase etc.), from all earlier rounds."""
        return dict(START_STATE) if e <= 0 else self.round(e - 1)["state"]

    def round(self, e):
        """Everything about round e. Only cached once the round is finished on the current chain."""
        L, half = self.p["L"], self.p["L"] // 2
        tip = self.rpc("getblockcount")
        end_hash = self.rpc("getblockhash", (e + 1) * L - 1) if tip >= (e + 1) * L - 1 else None
        if end_hash and self.rounds.get(e, {}).get("end_hash") == end_hash:
            return self.rounds[e]
        base = self.model_for(e)
        start = self.state_for(e)
        parked = start["phase"] >= COMPLETE
        nslices = self.p["STEPS"] // self.p["SLICE"]
        ver = version_for(e, self.p)
        commits, verdicts = {}, {}
        for h in range(e * L, min((e + 1) * L, tip + 1)):
            in_commit = h < e * L + half
            for tx in self.block(h)["tx"][1:]:
                if not tx["vout"]:
                    continue
                data = op_return_data(tx["vout"][0]["scriptPubKey"]["hex"])
                msg = decode(data) if data is not None else None
                if parked or not msg or msg["epoch"] != e or msg["ver"] != ver:
                    continue
                if msg["kind"] == "C" and in_commit:
                    if (msg["base"] != base or len(msg["fps"]) != nslices or len(tx["vout"]) < 2
                            or round(tx["vout"][1]["value"] * COIN) < MIN_TICKET
                            or len(tx["vout"][1]["scriptPubKey"]["hex"]) > 2 * MAX_TICKET_SCRIPT
                            or tx["vout"][1]["scriptPubKey"]["hex"].startswith("6a")):
                        continue
                    commits[tx["txid"]] = {"fps": msg["fps"], "wits": msg["wits"], "url": msg["url"],
                                           "script": tx["vout"][1]["scriptPubKey"]["hex"], "height": h}
                elif msg["kind"] == "V" and not in_commit:
                    vin = tx["vin"][0]
                    verdicts.setdefault((vin.get("txid"), vin.get("vout")), []).append(msg)
        order = sorted(commits)
        mid_hash = self.rpc("getblockhash", e * L + half - 1) if tip >= e * L + half - 1 else None
        if ver == 1:
            a1 = assignment(order, mid_hash, nslices) if mid_hash else {}
            assign = {t: [job] for t, job in a1.items()}
        else:
            assign = assignment_v2(order, mid_hash, nslices) if mid_hash else {}
        # status of every job: "pass" (with score), "fail", "forged" (pass with a bad reveal) or None (missing)
        jobs = {t: [None] * len(js) for t, js in assign.items()}
        scores = {t: [None] * len(js) for t, js in assign.items()}
        for target, js in assign.items():
            for j, (checker, s) in enumerate(js):
                msgs = verdicts.get((checker, 1), [])        # input 0 spent the checker's ticket
                if ver == 1:
                    for v in msgs:
                        if v["target"] == target and v["slice"] == s:
                            jobs[target][j] = "pass" if v["ok"] else "fail"
                            scores[target][j] = v["score"]
                            break
                    continue
                if not msgs:
                    continue
                for ent in msgs[0]["entries"]:               # a ticket is spent once: only its first verdict
                    if ent["target"] == target and ent["slice"] == s:
                        if not ent["ok"]:
                            jobs[target][j] = "fail"
                        elif witness(ent["reveal"]) == commits[target]["wits"][s]:
                            jobs[target][j] = "pass"
                            scores[target][j] = ent["score"]
                        else:
                            jobs[target][j] = "forged"
                        break
        if ver == 1:
            passed = {t for t in order if jobs.get(t) and jobs[t][0] == "pass"}
            dutiful = {js[0][0] for t, js in assign.items() if jobs[t][0] is not None}
        else:
            passed = {t for t in order if t in jobs and 2 * jobs[t].count("pass") > len(jobs[t])}
            dutiful = set(order)
            for t, js in assign.items():
                for j, (checker, _) in enumerate(js):
                    st = jobs[t][j]
                    if st is None or st == "forged" or (st == "fail" and t in passed):
                        dutiful.discard(checker)
        accepted = [t for t in order if t in passed and t in dutiful]
        score = {t: min(x for x, st in zip(scores[t], jobs[t]) if st == "pass") for t in accepted}
        best = None
        for t in accepted:                                   # highest score; ties go to the lowest txid
            if best is None or score[t] > score[best]:
                best = t
        if len(accepted) > MAX_PAYOUTS:
            accepted = sorted(sorted(accepted, key=lambda t: -score[t])[:MAX_PAYOUTS])   # stable: ties keep txid order
        result = {t: {"ok": t in passed, "score": score.get(t, 0), "jobs": jobs[t]} for t in assign}
        state = advance(start, score[best] if best else None, self.p)
        info = {"epoch": e, "version": ver, "phase": start["phase"], "start": start, "state": state, "base": base, "commits": commits, "order": order, "assign": assign,
                "mid_hash": mid_hash, "result": result, "accepted": accepted,
                "canonical": commits[best]["fps"][-1] if best else base, "end_hash": end_hash}
        if end_hash:
            self.rounds[e] = info
        return info

    def payouts(self, height):
        """[(scriptPubKey hex, sats)] the coinbase at `height` must pay, in order, after the miner's output."""
        e = height // self.p["L"]
        if e < 1:
            return []
        prev = self.round(e - 1)
        n = len(prev["accepted"])
        if not n:
            return []
        each = subsidy(height, self.p) * SHARE_PCT // 100 // n
        return [(prev["commits"][t]["script"], each) for t in prev["accepted"]]
