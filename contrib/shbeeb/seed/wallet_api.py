"""Wallet API for the Shbeeb web and desktop wallet (contrib/shbeeb/wallet), served by shbeeb-front under /api/w/.

Everything here is read from one Shbeeb node over RPC; nothing about users is stored. Swap offers live on chain
(OP_RETURN "SHBX", see wallet/SWAPS.md): this module indexes them from blocks and the mempool so the wallet can show
an offer book and follow each swap (takes, fills, and the HTLC spends that reveal secrets).

  GET  /api/w/tip                     height, median time, fee rate (sat/vB)
  GET  /api/w/utxos/<address>         unspent outputs of an address (with scriptPubKey)
  POST /api/w/utxos                   body = JSON list of up to 1000 addresses -> unspent outputs of all of them
  GET  /api/w/tx/<txid>               a transaction (verbose) with confirmations, or 404
  POST /api/w/broadcast               body = raw transaction hex -> {"txid"}
  GET  /api/w/offers                  open offers (ticket unspent, not expired)
  GET  /api/w/swap/<offer_txid>       the offer, its takes and fill, and spends of their SHBC locks
  GET  /api/w/htlc/<script_hex>       outputs paying this P2WSH script and how each was spent (witness)
  GET  /api/w/trades                  completed swaps (SHBC lock claimed with the secret), newest first
  GET  /api/w/network                 network hash rate, block subsidy and spacing (for the price estimate)
  GET  /api/w/price-history/<range>   SHBC estimate as bars: 1m 5m 30m 1h 12h 24h 7d 30d 1y 10y all
                                      (recorded by wallet/scripts_price_recorder.mjs into PRICE_DIR)

Run standalone for tests: python3 wallet_api.py --rpcport N --datadir D --chain regtest --listen 127.0.0.1:P
"""
import base64
import hashlib
import json
import os
import re
import struct
import threading
import time
import urllib.request

MAGIC = b"SHBX"
CHAINS = {1: "btc", 2: "eth", 3: "bnb", 4: "tron", 5: "sol", 6: "ltc", 7: "pol", 8: "usdcpol", 9: "usdc"}
STATE = os.environ.get("WALLET_INDEX")  # where the index is kept between restarts (building it again takes hours)
SAVE_EVERY = 200                  # blocks, while catching up
SCAN_BACK = 30 * 720              # blocks of history indexed (~30 days at 2-minute blocks)
MIN_TICKET = 1000
PRICE_DIR = os.environ.get("SHBEEB_PRICE_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "price-history"))
# range -> (window seconds, bar seconds, source file); "all" picks its bar size from the data
PRICE_RANGES = {
    "1m": (60, 10, "fine"), "5m": (300, 30, "fine"), "30m": (1800, 60, "fine"), "1h": (3600, 120, "fine"),
    "12h": (43200, 1800, "fine"), "24h": (86400, 3600, "fine"), "7d": (7 * 86400, 6 * 3600, "coarse"),
    "30d": (30 * 86400, 86400, "coarse"), "1y": (365 * 86400, 7 * 86400, "coarse"),
    "10y": (3650 * 86400, 91 * 86400, "coarse"), "all": (None, None, "coarse"),
}


def price_history(rng, now=None, directory=None):
    """Bars of SHBC's estimated USD price: each bar is the average of the samples in it (low/high = the estimate's
    range at its widest), or None where nothing was recorded."""
    window, step, src = PRICE_RANGES[rng]
    now = int(now or time.time())
    def read(name):
        out = []
        try:
            with open(os.path.join(directory or PRICE_DIR, name + ".jsonl")) as f:
                for line in f:
                    try:
                        r = json.loads(line)
                        out.append((int(r["t"]), float(r["usd"]), float(r["low"]), float(r["high"]), int(r.get("n", 1))))
                    except (ValueError, KeyError, TypeError):
                        continue
        except FileNotFoundError:
            pass
        return out
    rows = read(src)
    if src == "coarse":                                 # the newest minutes aren't averaged yet: add them from fine
        done = max((r[0] for r in rows), default=0) + 600
        rows += [r for r in read("fine") if r[0] >= done]
    if window is None:                                  # all time: about 40 bars from the first sample on
        first = min((r[0] for r in rows), default=now)
        window = max(600, now - first + 600)
        step = max(600, -(-window // 40) // 600 * 600 or 600)
    start = now - window
    start -= start % step
    n = -(-(now - start) // step)
    acc = [None] * n
    for t, usd, lo, hi, w in rows:
        i = (t - start) // step
        if 0 <= i < n:
            a = acc[i] or [0.0, 0, lo, hi]
            a[0] += usd * w; a[1] += w; a[2] = min(a[2], lo); a[3] = max(a[3], hi)
            acc[i] = a
    bars = [None if a is None else {"t": start + i * step, "usd": a[0] / a[1], "low": a[2], "high": a[3]}
            for i, a in enumerate(acc)]
    return {"range": rng, "step": step, "from": start, "to": now, "bars": bars,
            "since": min((r[0] for r in rows), default=None)}


class RpcError(Exception):
    pass


class Node:
    def __init__(self, port, datadir, sub=""):
        self.port, self.cookie_path = port, os.path.join(datadir, sub, ".cookie")

    def __call__(self, method, *params):
        cookie = open(self.cookie_path).read().strip()
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/", data=json.dumps(
            {"jsonrpc": "1.0", "id": 0, "method": method, "params": list(params)}).encode(),
            headers={"Authorization": "Basic " + base64.b64encode(cookie.encode()).decode()})
        try:
            r = json.load(urllib.request.urlopen(req, timeout=30))
        except urllib.error.HTTPError as e:
            r = json.load(e)
        if r.get("error"):
            raise RpcError(r["error"].get("message", "node error"))
        return r["result"]


def sats(v):
    return int(round(v * 100_000_000))


def op_return_data(script_hex):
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


def decode(data):
    """SHBX payload -> dict or None (mirrors wallet/src/swapmsg.js)."""
    try:
        if data[:4] != MAGIC or len(data) < 6 or data[4] != 1:
            return None
        kind, b = data[5:6], data[6:]
        if kind == b"O":
            side, chain = b[0], b[1]
            shbc, other, expires = struct.unpack_from("<QQI", b, 2)
            maker_pub = b[22:55].hex()
            n = b[55]
            maker_other = b[56:56 + n]
            if side > 1 or chain not in CHAINS or len(maker_other) != n or len(b) != 56 + n or len(maker_pub) != 66:
                return None
            return {"kind": "offer", "side": side, "chain": CHAINS[chain], "shbc": shbc, "other": other,
                    "expires": expires, "maker_pub": maker_pub, "maker_other": maker_other.hex()}
        if kind == b"T":
            offer, h = b[0:32].hex(), b[32:64].hex()
            locktime, = struct.unpack_from("<I", b, 64)
            taker_pub = b[68:101].hex()
            n = b[101]
            taker_other = b[102:102 + n]
            m = b[102 + n]
            ref = b[103 + n:103 + n + m]
            if len(ref) != m or len(b) != 103 + n + m or len(taker_pub) != 66:
                return None
            return {"kind": "take", "offer": offer, "hash": h, "locktime": locktime, "taker_pub": taker_pub,
                    "taker_other": taker_other.hex(), "lock_ref": ref.hex()}
        if kind == b"F" and len(b) == 68:
            locktime, = struct.unpack_from("<I", b, 64)
            return {"kind": "fill", "offer": b[0:32].hex(), "take": b[32:64].hex(), "locktime": locktime}
    except (struct.error, IndexError):
        return None
    return None


class Index:
    """SHBX messages and spends of the SHBC outputs they lock, from recent blocks and the mempool."""

    def __init__(self, rpc):
        self.rpc = rpc
        self.lock = threading.RLock()     # refresh() takes it again inside a query
        self.height = -1                  # last block indexed
        self.hashes = {}                  # height -> block hash (to notice reorgs)
        self.msgs = {}                    # txid -> message (+ txid, height, vout info)
        self.spends = {}                  # "txid:vout" -> {"txid", "witness", "height"}
        self.scripts = {}                 # P2WSH script hex -> ["txid:vout", ...] (outputs indexed by script)
        self.outputs = {}                 # "txid:vout" -> {"script", "amount", "height"}
        self.mempool_seen = 0
        self.times = {}                   # height -> block time
        self._load()

    def _load(self):
        try:
            with open(STATE) as f:
                d = json.load(f)
        except (TypeError, OSError, ValueError):
            return
        if d.get("v") != 1:
            return
        self.height, self.msgs, self.spends, self.scripts, self.outputs = d["height"], d["msgs"], d["spends"], d["scripts"], d["outputs"]
        self.hashes = {int(h): v for h, v in d["hashes"].items()}
        self.times = {int(h): v for h, v in d["times"].items()}

    def _save(self):
        """Only blocks: unconfirmed entries are dropped and fetched again at every refresh."""
        if not STATE:
            return
        keep = lambda d: {k: v for k, v in d.items() if v["height"] is not None}
        d = {"v": 1, "height": self.height, "hashes": self.hashes, "times": self.times, "msgs": keep(self.msgs),
             "spends": keep(self.spends), "outputs": keep(self.outputs),
             "scripts": {s: [k for k in ks if self.outputs.get(k, {}).get("height") is not None] for s, ks in self.scripts.items()}}
        try:
            with open(STATE + ".new", "w") as f:
                json.dump(d, f)
            os.replace(STATE + ".new", STATE)
        except OSError:
            pass

    def _add_tx(self, tx, height):
        for vin in tx.get("vin", []):
            if "txid" in vin:
                key = f'{vin["txid"]}:{vin["vout"]}'
                if key in self.outputs:
                    self.spends[key] = {"txid": tx["txid"], "witness": vin.get("txinwitness", []), "height": height}
        for i, o in enumerate(tx["vout"]):
            spk = o["scriptPubKey"]
            if spk.get("type") == "witness_v0_scripthash":
                key = f'{tx["txid"]}:{i}'
                self.outputs[key] = {"script": spk["hex"], "amount": sats(o["value"]), "height": height}
                self.scripts.setdefault(spk["hex"], [])
                if key not in self.scripts[spk["hex"]]:
                    self.scripts[spk["hex"]].append(key)
        if not tx["vout"]:
            return
        data = op_return_data(tx["vout"][0]["scriptPubKey"]["hex"])
        msg = decode(data) if data else None
        if msg:
            msg.update(txid=tx["txid"], height=height,
                       out1=({"amount": sats(tx["vout"][1]["value"]), "script": tx["vout"][1]["scriptPubKey"]["hex"]}
                             if len(tx["vout"]) > 1 else None),
                       spends=[f'{v["txid"]}:{v["vout"]}' for v in tx.get("vin", []) if "txid" in v])
            self.msgs[tx["txid"]] = msg

    def _drop_from(self, height):
        for d in (self.msgs, self.spends, self.outputs):
            for k in [k for k, v in d.items() if v["height"] is None or v["height"] >= height]:
                del d[k]
        for s, keys in list(self.scripts.items()):
            self.scripts[s] = [k for k in keys if k in self.outputs]
        for h in [h for h in self.hashes if h >= height]:
            del self.hashes[h]
            self.times.pop(h, None)
        self.height = min(self.height, height - 1)

    def refresh(self):
        with self.lock:
            tip = self.rpc("getblockcount")
            if self.height < 0:
                self.height = max(-1, tip - SCAN_BACK)
            # reorg: drop blocks whose hash changed
            for h in sorted(self.hashes, reverse=True)[:12]:
                if h <= tip and self.rpc("getblockhash", h) == self.hashes[h]:
                    break
                self._drop_from(h)
            self._drop_from(10**12)                              # forget mempool entries (height None)
            added = 0
            while self.height < tip:
                h = self.height + 1
                b = self.rpc("getblock", self.rpc("getblockhash", h), 2)
                for tx in b["tx"][1:]:
                    self._add_tx(tx, h)
                self.hashes[h] = b["hash"]
                self.times[h] = b["time"]
                self.height = h
                added += 1
                if added % SAVE_EVERY == 0:
                    self._save()
            if added:
                self._save()
            for txid in self.rpc("getrawmempool"):
                try:
                    self._add_tx(self.rpc("getrawtransaction", txid, True), None)
                except RpcError:
                    pass

    # -------- queries (call refresh() first)
    def offers(self, now):
        out = []
        for m in self.msgs.values():
            if m["kind"] != "offer" or m["expires"] <= now or not m["out1"] or m["out1"]["amount"] < MIN_TICKET:
                continue
            if self.rpc("gettxout", m["txid"], 1, True) is None:          # ticket spent: cancelled or filled
                continue
            takes = [t for t in self.msgs.values() if t["kind"] == "take" and t["offer"] == m["txid"]]
            out.append(dict(m, pending_takes=len(takes)))
        return sorted(out, key=lambda m: (m["chain"], m["side"], m["other"] / max(m["shbc"], 1)))

    def swap(self, offer_txid):
        offer = self.msgs.get(offer_txid)
        takes = sorted((t for t in self.msgs.values() if t["kind"] == "take" and t["offer"] == offer_txid),
                       key=lambda t: (t["height"] is None, t["height"] or 0, t["txid"]))
        fills = [f for f in self.msgs.values() if f["kind"] == "fill" and f["offer"] == offer_txid
                 and offer and f"{offer_txid}:1" in f["spends"]]           # a fill must spend the offer ticket
        locks = {}
        for m in takes + fills:
            key = f'{m["txid"]}:1'
            if key in self.outputs:
                locks[key] = dict(self.outputs[key], spent=self.spends.get(key))
        return {"offer": offer, "takes": takes, "fill": fills[0] if fills else None, "locks": locks}

    def trades(self):
        """Swaps that finished: an SHBC lock of the swap was spent by a witness that reveals the take's secret
        (sha256(secret) == hash). A refund has no such item, so refunded swaps are left out."""
        out = []
        for take in self.msgs.values():
            if take["kind"] != "take":
                continue
            offer = self.msgs.get(take["offer"])
            if not offer or offer["kind"] != "offer":
                continue
            fills = [f for f in self.msgs.values() if f["kind"] == "fill" and f["offer"] == offer["txid"]
                     and f["take"] == take["txid"]]
            want = bytes.fromhex(take["hash"])
            for m in [take] + fills:
                sp = self.spends.get(f'{m["txid"]}:1')
                if not sp or sp["height"] is None:
                    continue
                if any(len(w) == 64 and hashlib.sha256(bytes.fromhex(w)).digest() == want for w in sp["witness"]):
                    out.append({"offer": offer["txid"], "chain": offer["chain"], "side": offer["side"],
                                "shbc": offer["shbc"], "other": offer["other"], "height": sp["height"],
                                "time": self.times.get(sp["height"])})
                    break
        return sorted(out, key=lambda t: -t["height"])

    def htlc(self, script_hex):
        return [dict(self.outputs[k], outpoint=k, spent=self.spends.get(k)) for k in self.scripts.get(script_hex, [])]


def unspent(call, error, addrs):
    """Confirmed unspent outputs of these addresses, in scantxoutset's shape. Read from the node's address index: a lookup of
    these addresses only, where scantxoutset reads every coin there is, one caller at a time. A node without the index (or
    older than getaddressunspent), or an address with too long a history, still gets the scan."""
    if not LOOKUPS.acquire(timeout=20):
        raise error("too many address lookups at once, try again in a moment")
    try:
        return call("getaddressunspent", addrs)
    except error as e:
        if not re.search("Method not found|address index|too many transactions", str(e)):
            raise
    finally:
        LOOKUPS.release()
    with SCAN_LOCK:
        return call("scantxoutset", "start", [f"addr({a})" for a in addrs])


LOOKUPS = threading.BoundedSemaphore(4)   # a busy address can take the node a moment: only a few at a time
SCAN_LOCK = threading.Lock()              # the node runs one scantxoutset at a time


class Api:
    def __init__(self, rpc):
        self.rpc = rpc
        self.index = Index(rpc)
        self.last_refresh = 0
        self.price_lock = threading.Lock()
        self.tip_cache = (0, None)
        self.price_cache = {}               # range -> (time, bars)

    def _fresh(self):
        if time.time() - self.last_refresh > 5:
            self.index.refresh()
            self.last_refresh = time.time()

    def utxos(self, addrs):
        """Confirmed unspent outputs of these addresses plus unconfirmed ones paying them, minus those already spent
        in the mempool. Each has its address, scriptPubKey, height (0 = unconfirmed) and whether it is mined (coinbase)."""
        res = unspent(self.rpc, RpcError, addrs)
        if not res.get("success", True):
            raise RpcError("scan failed")
        want = set(addrs)
        spent_in_mempool, pending = set(), []
        for txid in self.rpc("getrawmempool"):
            tx = self.rpc("getrawtransaction", txid, True)
            for vin in tx["vin"]:
                spent_in_mempool.add(f'{vin.get("txid")}:{vin.get("vout")}')
            for o in tx["vout"]:          # unconfirmed outputs to these addresses (change, incoming): height 0
                if o["scriptPubKey"].get("address") in want:
                    pending.append({"txid": txid, "vout": o["n"], "amount": sats(o["value"]), "address": o["scriptPubKey"]["address"],
                                    "script": o["scriptPubKey"]["hex"], "height": 0, "coinbase": False})
        confirmed = [{"txid": u["txid"], "vout": u["vout"], "amount": sats(u["amount"]), "script": u["scriptPubKey"],
                      "address": u["desc"][5:].split(")")[0] if u.get("desc", "").startswith("addr(") else None,
                      "height": u["height"], "coinbase": bool(u.get("coinbase"))} for u in res["unspents"]]
        return {"height": res["height"], "utxos": [u for u in confirmed + pending
                                                   if f'{u["txid"]}:{u["vout"]}' not in spent_in_mempool]}

    def handle(self, method, path, body=b""):
        """(status, JSON-able) for /api/w/... paths, or None if not ours."""
        if not path.startswith("/api/w/"):
            return None
        p = path[len("/api/w/"):]
        try:
            if method == "POST" and p == "utxos":
                try:
                    addrs = json.loads(body.decode() or "[]")
                except ValueError:
                    return 400, {"error": "body must be a JSON list of addresses"}
                if (not isinstance(addrs, list) or not 0 < len(addrs) <= 1000
                        or not all(isinstance(a, str) and re.fullmatch(r"[A-Za-z0-9]{20,90}", a) for a in addrs)):
                    return 400, {"error": "body must be a JSON list of 1 to 1000 addresses"}
                return 200, self.utxos(list(dict.fromkeys(addrs)))
            if method == "POST" and p == "broadcast":
                raw = body.decode().strip()
                if not re.fullmatch(r"[0-9a-fA-F]{20,400000}", raw):
                    return 400, {"error": "not a raw transaction"}
                txid = self.rpc("sendrawtransaction", raw, 0.1, 1_000_000)   # burns allowed (deposits, bonds)
                self.last_refresh = 0
                return 200, {"txid": txid}
            if method != "GET":
                return 405, {"error": "method not allowed"}
            m = re.fullmatch(r"price-history/([0-9a-z]{2,3})", p)
            if m:
                if m.group(1) not in PRICE_RANGES:
                    return 400, {"error": "range must be one of " + " ".join(PRICE_RANGES)}
                with self.price_lock:             # parses the whole history file: one at a time, and not for every request
                    at, bars = self.price_cache.get(m.group(1), (0, None))
                    if time.time() - at > 20:
                        bars = price_history(m.group(1))
                        self.price_cache[m.group(1)] = (time.time(), bars)
                return 200, bars
            if p == "network":
                info = self.rpc("getblockchaininfo")
                halvings = info["blocks"] // (150 if info["chain"] == "regtest" else 1_050_000)
                return 200, {"height": info["blocks"], "hashps": self.rpc("getnetworkhashps", 120),
                             "subsidy": (10 * 100_000_000) >> halvings if halvings < 64 else 0,
                             "training_share": 0.25, "spacing": 120}
            if p == "tip":                        # every open wallet polls this
                at, tip = self.tip_cache
                if time.time() - at < 4:
                    return 200, tip
                info = self.rpc("getblockchaininfo")
                fee = self.rpc("estimatesmartfee", 6).get("feerate")
                tip = {"height": info["blocks"], "mediantime": info["mediantime"], "chain": info["chain"],
                       "fee_rate": max(2, round((fee or 0) * 1e8 / 1000))}
                self.tip_cache = (time.time(), tip)
                return 200, tip
            m = re.fullmatch(r"utxos/([A-Za-z0-9]{20,90})", p)
            if m:
                if not self.rpc("validateaddress", m.group(1)).get("isvalid"):
                    return 400, {"error": "not a Shbeeb address"}
                return 200, self.utxos([m.group(1)])
            m = re.fullmatch(r"tx/([0-9a-f]{64})", p)
            if m:
                try:
                    tx = self.rpc("getrawtransaction", m.group(1), True)
                except RpcError:
                    return 404, {"error": "unknown transaction"}
                tx.setdefault("confirmations", 0)
                return 200, tx
            # While the index is being built (minutes after a restart) or refreshed, a request waits a
            # little and then gives up, rather than holding one of the site's page threads: waiting
            # without a limit filled them all and took the whole site down (2026-12-20).
            if not self.index.lock.acquire(timeout=3):
                return 503, {"error": "the swap list is still loading; try again in a minute"}
            try:
                self._fresh()
                return self._from_index(p)
            finally:
                self.index.lock.release()
        except RpcError as e:
            return 400, {"error": str(e)}

    def _from_index(self, p):
        """Answers that come from the index (its lock held, refreshed)."""
        if p == "trades":
            return 200, {"trades": self.index.trades()}
        if p == "offers":
            return 200, {"offers": self.index.offers(int(time.time()))}
        m = re.fullmatch(r"swap/([0-9a-f]{64})", p)
        if m:
            return 200, self.index.swap(m.group(1))
        m = re.fullmatch(r"htlc/([0-9a-f]{68})", p)
        if m:
            return 200, {"outputs": self.index.htlc(m.group(1))}
        return 404, {"error": "unknown API path"}


def main():
    import argparse
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    ap = argparse.ArgumentParser()
    ap.add_argument("--rpcport", type=int, required=True)
    ap.add_argument("--datadir", required=True)
    ap.add_argument("--chain", default="regtest")
    ap.add_argument("--listen", default="127.0.0.1:8097")
    a = ap.parse_args()
    api = Api(Node(a.rpcport, a.datadir, "" if a.chain == "main" else a.chain))

    class H(BaseHTTPRequestHandler):
        def _go(self, method):
            n = int(self.headers.get("Content-Length") or 0)
            r = api.handle(method, self.path.split("?")[0], self.rfile.read(n) if n else b"")
            st, obj = r if r else (404, {"error": "not found"})
            data = json.dumps(obj).encode()
            self.send_response(st)
            self.send_header("Content-Type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self._go("GET")

        def do_POST(self):
            self._go("POST")

        def do_OPTIONS(self):
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()

        def log_message(self, *args):
            pass

    host, port = a.listen.rsplit(":", 1)
    ThreadingHTTPServer((host, int(port)), H).serve_forever()


if __name__ == "__main__":
    main()
