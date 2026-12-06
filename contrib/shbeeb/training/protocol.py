"""Shbeeb proof of training, v1: the consensus rules as a reference implementation.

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
"""
import hashlib
import struct

MAGIC, VERSION = b"SHBT", 1
MIN_TICKET = 100_000            # sats; also the cost of spamming commits
SHARE_PCT = 25                  # of the block subsidy (fees always go to the miner)
COIN = 100_000_000
PARAMS = {
    "main":     dict(L=60, STEPS=600, SLICE=60, HELDOUT=4, HALVING=1_050_000),
    "testnet4": dict(L=60, STEPS=600, SLICE=60, HELDOUT=4, HALVING=1_050_000),
    "regtest":  dict(L=12, STEPS=60, SLICE=10, HELDOUT=2, HALVING=150),
}
GENESIS_MODEL_SEED = "shbeeb-model-v1"


def subsidy(height, p):
    halvings = height // p["HALVING"]
    return 0 if halvings >= 64 else (10 * COIN) >> halvings


def encode_commit(epoch, base_fp, fps, url):
    u = url.encode()
    return (MAGIC + bytes([VERSION]) + b"C" + struct.pack("<I", epoch) + bytes.fromhex(base_fp)
            + struct.pack("<H", len(fps)) + b"".join(bytes.fromhex(f) for f in fps) + bytes([len(u)]) + u)


def encode_verdict(epoch, target_txid, slice_, ok, score):
    return (MAGIC + bytes([VERSION]) + b"V" + struct.pack("<I", epoch) + bytes.fromhex(target_txid)
            + struct.pack("<HBQ", slice_, 1 if ok else 0, score))


def decode(data):
    """Payload bytes -> dict, or None if it isn't a well-formed v1 payload."""
    try:
        if data[:5] != MAGIC + bytes([VERSION]):
            return None
        kind, body = data[5:6], data[6:]
        if kind == b"C":
            epoch, = struct.unpack_from("<I", body, 0)
            base = body[4:36].hex()
            n, = struct.unpack_from("<H", body, 36)
            fps = [body[38 + 32 * i:70 + 32 * i].hex() for i in range(n)]
            off = 38 + 32 * n
            ulen = body[off]
            url = body[off + 1:off + 1 + ulen]
            if len(url) != ulen or len(body) != off + 1 + ulen or len(body) < 38 + 32 * n:
                return None
            return {"kind": "C", "epoch": epoch, "base": base, "fps": fps, "url": url.decode("utf-8", "replace")}
        if kind == b"V" and len(body) == 4 + 32 + 2 + 1 + 8:
            epoch, = struct.unpack_from("<I", body, 0)
            slice_, ok, score = struct.unpack_from("<HBQ", body, 36)
            if ok > 1:
                return None
            return {"kind": "V", "epoch": epoch, "target": body[4:36].hex(), "slice": slice_, "ok": bool(ok),
                    "score": score}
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

    def round(self, e):
        """Everything about round e. Only cached once the round is finished on the current chain."""
        L, half = self.p["L"], self.p["L"] // 2
        tip = self.rpc("getblockcount")
        end_hash = self.rpc("getblockhash", (e + 1) * L - 1) if tip >= (e + 1) * L - 1 else None
        if end_hash and self.rounds.get(e, {}).get("end_hash") == end_hash:
            return self.rounds[e]
        base = self.model_for(e)
        nslices = self.p["STEPS"] // self.p["SLICE"]
        commits, verdicts = {}, {}
        for h in range(e * L, min((e + 1) * L, tip + 1)):
            in_commit = h < e * L + half
            for tx in self.block(h)["tx"][1:]:
                if not tx["vout"]:
                    continue
                data = op_return_data(tx["vout"][0]["scriptPubKey"]["hex"])
                msg = decode(data) if data is not None else None
                if not msg or msg["epoch"] != e:
                    continue
                if msg["kind"] == "C" and in_commit:
                    if (msg["base"] != base or len(msg["fps"]) != nslices or len(tx["vout"]) < 2
                            or round(tx["vout"][1]["value"] * COIN) < MIN_TICKET
                            or tx["vout"][1]["scriptPubKey"]["hex"].startswith("6a")):
                        continue
                    commits[tx["txid"]] = {"fps": msg["fps"], "url": msg["url"],
                                           "script": tx["vout"][1]["scriptPubKey"]["hex"], "height": h}
                elif msg["kind"] == "V" and not in_commit:
                    vin = tx["vin"][0]
                    verdicts.setdefault((vin.get("txid"), vin.get("vout")), []).append(msg)
        order = sorted(commits)
        mid_hash = self.rpc("getblockhash", e * L + half - 1) if tip >= e * L + half - 1 else None
        assign = assignment(order, mid_hash, nslices) if mid_hash else {}
        result = {}                                      # target -> verdict that counts
        for target, (checker, s) in assign.items():
            for v in verdicts.get((checker, 1), []):     # input 0 spent the checker's ticket
                if v["target"] == target and v["slice"] == s:
                    result[target] = v
                    break
        checked_duty = {assign[t][0] for t in result}    # checkers who posted their verdict
        accepted = [t for t in order if t in result and result[t]["ok"] and t in checked_duty]
        best = max(accepted, key=lambda t: (result[t]["score"], [-ord(c) for c in t]), default=None)
        info = {"epoch": e, "base": base, "commits": commits, "order": order, "assign": assign,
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
