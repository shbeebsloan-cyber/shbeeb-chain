#!/usr/bin/env python3
"""Shbeeb Coin (SHBC) mining pool: solo and public (PPLNS) modes, paid straight from the block reward.

Miners (contrib/shbeeb/gpu_miner.py --pool URL) ask for work and send back shares over plain HTTP/JSON, so the
pool works behind any web front (shbeebpool.com proxies /coin/api to it). Nothing is held in a pool wallet:

  solo    the block's reward goes to the miner who found it (minus the pool fee)
  public  every block pays everyone in the last-N-shares window (PPLNS), in the block itself; the window is
          the most recent public shares worth WINDOW x the block's expected guesses

Every reward transaction pays, in order: the pool fee (output 0), the trainers proof of training requires
(outputs 1..n, a consensus rule), then the miners. Shares are checked by the node (getpowhash).

API (all JSON):
  POST /api/work    {"address", "worker", "mode": "solo"|"public"}  -> {"job", "prefix", "share_target", ...}
  POST /api/submit  {"job", "nonce"}                                 -> {"ok", "block"?: hash, "error"?}
  GET  /api/stats                                                    -> pool, network, blocks, window
  GET  /api/miner?address=...                                        -> that address's workers, shares, blocks
  GET  /api/validate?address=...                                     -> {"isvalid": true|false} (asks the node)

Stratum (--stratum HOST:PORT, optional): the same work over TCP, for GPU miners and rigs that speak stratum v1.
Newline-delimited JSON-RPC; see STRATUM below (and contrib/shbeeb/pool/STRATUM.md).

  shbc_pool.py --fee-address ADDR [--rpcport 9732] [--datadir ~/.shbeeb] [--listen 127.0.0.1:8096] [--db pool.db]
               [--stratum 0.0.0.0:3340]
"""
import argparse
import base64
import collections
import hashlib
import ipaddress
import json
import os
import re
import sqlite3
import struct
import threading
import time
import urllib.parse
import traceback
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socket
import socketserver

FEE_PCT = 2
WINDOW = 2                     # PPLNS window = this many blocks' worth of expected guesses
SHARE_SECONDS = 10             # vardiff aims for one share per worker this often
MIN_GUESSES, START_GUESSES = 256, 16384
RETARGET_SECONDS = 30           # vardiff changes a worker's share size at most this often
VARDIFF_STEP = 16               # ... and by at most this factor each time
MAX_OUTPUTS = 100              # miners paid per public block
DUST = 10_000                  # sats; smaller PPLNS shares are dropped (their weight goes to the others)
JOB_TTL = 600
# Every list a visitor can grow has a limit. Past it the oldest entries go, never the whole list.
MAX_JOBS = 50_000              # all jobs together
MAX_JOBS_PER_CONNECTION = 64   # stratum: one miner on its own connection
MAX_JOBS_PER_WORKER = 1_000    # rigs behind one address often share one worker name
#                                    # ... per visitor asking for them: nobody can push out another miner's jobs by using its name
MAX_JOBS_PER_VISITOR = 10_000
MAX_NONCES_PER_JOB = 10_000    # nonces sent for one job (remembered so none counts twice); then ask for new work
MAX_NONCES = 1_000_000         # all jobs together
MAX_WORKERS = 50_000           # workers whose share size is remembered
MAX_WORKERS_PER_ADDRESS = 1_000
WORK_PER_MINUTE = 1_200        # work requests per visitor address
BAD_SHARES_PER_MINUTE = 600    # refused shares per visitor address: each costs the node a hash
MAX_BODY = 4096
COIN = 100_000_000
TWO256 = 1 << 256


# ---------------------------------------------------------------- block building (same as gpu_miner.py)
def sha256d(b):
    return hashlib.sha256(hashlib.sha256(b).digest()).digest()


def varint(n):
    if n < 0xFD:
        return bytes([n])
    if n <= 0xFFFF:
        return b"\xfd" + struct.pack("<H", n)
    if n <= 0xFFFFFFFF:
        return b"\xfe" + struct.pack("<I", n)
    return b"\xff" + struct.pack("<Q", n)


def push(data):
    return (bytes([len(data)]) if len(data) < 0x4C else b"\x4c" + bytes([len(data)])) + data


def script_height(h):
    if h == 0:
        return b"\x00"
    if 1 <= h <= 16:
        return bytes([0x50 + h])
    b = h.to_bytes((h.bit_length() + 8) // 8, "little")
    return push(b)


def merkle_root(txids):
    layer = list(txids)
    while len(layer) > 1:
        if len(layer) % 2:
            layer.append(layer[-1])
        layer = [sha256d(layer[i] + layer[i + 1]) for i in range(0, len(layer), 2)]
    return layer[0]


def target_from_bits(bits):
    exp, mant = bits >> 24, bits & 0x007FFFFF
    return mant << (8 * (exp - 3)) if exp > 3 else mant >> (8 * (3 - exp))


def coinbase(tpl, outputs, extranonce, tag=b"/shbeeb-pool/"):
    """outputs: [(script bytes, sats)] already in order (fee, trainers, miners). Returns (txid bytes, full tx)."""
    script_sig = script_height(tpl["height"]) + push(struct.pack("<Q", extranonce)) + push(tag)
    vin = varint(1) + b"\x00" * 32 + b"\xff" * 4 + varint(len(script_sig)) + script_sig + b"\xff" * 4
    outs = [struct.pack("<q", a) + varint(len(sc)) + sc for sc, a in outputs]
    commitment = tpl.get("default_witness_commitment")
    if commitment:
        c = bytes.fromhex(commitment)
        outs.append(struct.pack("<q", 0) + varint(len(c)) + c)
    vout = varint(len(outs)) + b"".join(outs)
    version, locktime = struct.pack("<i", 2), struct.pack("<I", 0)
    plain = version + vin + vout + locktime
    full = version + b"\x00\x01" + vin + vout + varint(1) + varint(32) + b"\x00" * 32 + locktime if commitment else plain
    return sha256d(plain), full


# ---------------------------------------------------------------- node
def block_reward(tpl):
    """The block reward a miner competes for: subsidy + fees. Not coinbasevalue: at the start of a
    training round that also holds trainers' returned deposits, which go back to them, not to the miner."""
    halvings = tpl["height"] // 1_050_000
    subsidy = 0 if halvings >= 64 else (10 * COIN) >> halvings
    return subsidy + sum(t.get("fee", 0) for t in tpl.get("transactions", []))


class Node:
    def __init__(self, port, datadir, sub="", user=None, password=None, host="127.0.0.1"):
        self.url = f"http://{host}:{port}/"
        self.cookie = os.path.join(datadir, sub, ".cookie") if datadir else None
        self.user, self.password = user, password

    def call(self, method, *params):
        creds = f"{self.user}:{self.password}" if self.user else open(self.cookie).read().strip()
        req = urllib.request.Request(self.url, json.dumps({"jsonrpc": "1.0", "id": 0, "method": method,
                                                           "params": list(params)}).encode(),
                                     {"Authorization": "Basic " + base64.b64encode(creds.encode()).decode()})
        try:
            r = json.load(urllib.request.urlopen(req, timeout=60))
        except urllib.error.HTTPError as e:
            r = json.load(e)
        if r.get("error"):
            raise RuntimeError(f"{method}: {r['error'].get('message', r['error'])}")
        return r["result"]


# ---------------------------------------------------------------- pool
class Pool:
    def __init__(self, node, fee_script, db_path):
        self.node, self.fee_script = node, fee_script
        self.lock = threading.Lock()
        self.db = sqlite3.connect(db_path, check_same_thread=False)
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS shares (id INTEGER PRIMARY KEY, t REAL, address TEXT, worker TEXT,
                                               mode TEXT, guesses REAL);
            CREATE INDEX IF NOT EXISTS shares_t ON shares(t);
            CREATE INDEX IF NOT EXISTS shares_addr ON shares(address, t);
            CREATE TABLE IF NOT EXISTS blocks (height INTEGER, hash TEXT PRIMARY KEY, t REAL, mode TEXT,
                                               finder TEXT, worker TEXT, reward INTEGER, paid TEXT);
        """)
        self.tpl, self.tpl_time, self.extranonce = None, 0, int(time.time()) << 20
        self.jobs = collections.OrderedDict()   # job id -> job, oldest first; each job holds the nonces sent for it
        self.nonces = 0                         # nonces held by all jobs
        self.worker_jobs = {}                   # (visitor, address, worker) -> its job ids, oldest first
        self.visitor_jobs = {}                  # visitor -> its job ids, oldest first
        self.asked = {}                         # visitor address -> [minute, work requests in it]
        self.vardiff = collections.OrderedDict()   # address -> OrderedDict(worker -> st), least recently used first
        self.workers = 0                        # entries in vardiff
        # st: {"g": guesses/share, "times": [share times], "at": last retarget}
        self.scripts = {}                 # address -> script bytes
        self.window_cache = (0, None)

    # templates
    def template(self):
        with self.lock:
            if self.tpl and time.time() - self.tpl_time < 5:
                return self.tpl
        tpl = self.node.call("getblocktemplate", {"rules": ["segwit"]})
        with self.lock:
            if self.tpl and tpl["previousblockhash"] != self.tpl["previousblockhash"]:
                self.stale_jobs = set(self.jobs)                # a late share of these is "stale", so the miner asks for new work
                while self.jobs:                                # work on the old tip is worth nothing now
                    self.drop_job(next(iter(self.jobs)))
            self.tpl, self.tpl_time = tpl, time.time()
        return tpl

    def script_for(self, address):
        if address not in self.scripts:
            if len(address) > 100 or not re.fullmatch(r"[A-Za-z0-9]+", address):
                raise ValueError("bad address")
            v = self.node.call("validateaddress", address)
            if not v.get("isvalid"):
                raise ValueError("not a Shbeeb Coin address")
            if len(self.scripts) > 100_000:
                self.scripts.clear()
            self.scripts[address] = bytes.fromhex(v["scriptPubKey"])
        return self.scripts[address]

    # PPLNS
    def window(self, block_guesses):
        """[(address, weight)] for the last public shares worth WINDOW blocks of guesses (cached 10 s)."""
        t, cached = self.window_cache
        if cached is not None and time.time() - t < 10:
            return cached
        need, got, weights = WINDOW * block_guesses, 0.0, {}
        cur = self.db.execute("SELECT address, guesses FROM shares WHERE mode='public' AND t > ? ORDER BY id DESC",
                              (time.time() - 30 * 86400,))
        for address, g in cur:
            take = min(g, need - got)
            weights[address] = weights.get(address, 0) + take
            got += take
            if got >= need:
                break
        out = sorted(weights.items(), key=lambda kv: -kv[1])
        self.window_cache = (time.time(), out)
        return out

    def miner_outputs(self, mode, value, address, block_guesses):
        if mode == "solo":
            return [(self.script_for(address), value)]
        win = [(a, int(w)) for a, w in self.window(block_guesses)[:MAX_OUTPUTS] if int(w) > 0]   # integer math only
        total = sum(w for _, w in win)
        if not total:
            return [(self.script_for(address), value)]    # empty window: like solo
        while True:
            keep = [(a, w) for a, w in win if value * w // total >= DUST] or win[:1]
            if len(keep) == len(win):
                break
            win, total = keep, sum(w for _, w in keep)
        outs = [(self.script_for(a), value * w // total) for a, w in win]
        outs[0] = (outs[0][0], outs[0][1] + value - sum(v for _, v in outs))   # rounding to the largest
        return outs

    # lists with limits (all called with the lock held)
    def drop_job(self, job_id):
        """Forget a job and, with it, the nonces sent for it: the job is unknown from now on, so none can be sent again."""
        job = self.jobs.pop(job_id)
        self.nonces -= len(job["nonces"])
        for lists, key in ((self.worker_jobs, (job["visitor"], job["address"], job["worker"])), (self.visitor_jobs, job["visitor"])):
            lists[key].pop(job_id)
            if not lists[key]:
                del lists[key]

    def add_job(self, job_id, job):
        now = job["t"]
        if not job["visitor"]:                          # nobody says who asks: then limit each address, not all miners as one
            job["visitor"] = "address " + job["address"]
        while self.jobs and now - next(iter(self.jobs.values()))["t"] > JOB_TTL:
            self.drop_job(next(iter(self.jobs)))
        while len(self.jobs) >= MAX_JOBS:               # full: whoever holds the most loses their oldest, not everybody
            self.drop_job(next(iter(max(self.visitor_jobs.values(), key=len))))
        lists = ((self.worker_jobs, (job["visitor"], job["address"], job["worker"]), MAX_JOBS_PER_WORKER),
                 (self.visitor_jobs, job["visitor"], MAX_JOBS_PER_VISITOR))
        for by, key, most in lists:
            while len(by.get(key, ())) >= most:
                self.drop_job(next(iter(by[key])))
        self.jobs[job_id] = job
        for by, key, _ in lists:
            by.setdefault(key, {})[job_id] = True

    def worker_state(self, key, default):
        """This worker's share size and times (default(address's workers) for a new one), now the most recently used."""
        address, worker = key
        mine = self.vardiff.setdefault(address, collections.OrderedDict())
        self.vardiff.move_to_end(address)
        if worker not in mine:
            st = default(mine)
            if len(mine) >= MAX_WORKERS_PER_ADDRESS:
                mine.popitem(last=False)
                self.workers -= 1
            mine[worker] = st
            self.workers += 1
            while self.workers > MAX_WORKERS:
                oldest = next(iter(self.vardiff))
                self.vardiff[oldest].popitem(last=False)
                self.workers -= 1
                if not self.vardiff[oldest]:
                    del self.vardiff[oldest]
        mine.move_to_end(worker)
        return mine[worker]

    def count_bad(self, visitor, res):
        if visitor and "target" in res.get("error", ""):            # only these cost a hash; a late share is nobody's fault
            self.too_fast("bad:" + visitor)

    def too_many_bad(self, visitor):
        a = self.asked.get("bad:" + visitor)
        return bool(a) and a[0] == int(time.time() // 60) and a[1] >= BAD_SHARES_PER_MINUTE

    def too_fast(self, visitor):
        """Whether this visitor asks for work more than WORK_PER_MINUTE times a minute."""
        if not visitor:
            return False
        minute = int(time.time() // 60)
        with self.lock:
            if len(self.asked) > 20_000:
                self.asked = {k: v for k, v in self.asked.items() if v[0] == minute}
            a = self.asked.setdefault(visitor, [minute, 0])
            if a[0] != minute:
                a[:] = [minute, 0]
            a[1] += 1
            return a[1] > WORK_PER_MINUTE

    # work
    def guesses_for(self, key, cap):
        """Share size for a worker. Retargets at most once per RETARGET_SECONDS, by at most VARDIFF_STEP either way,
        and never above one block's worth: retargeting on every work request compounded and pushed fast miners to
        block difficulty, so they only sent a share when they found a block and showed ~0 speed in between."""
        now = time.time()
        # new worker name: start from the address's latest size, not from scratch
        st = self.worker_state(key, lambda mine: {"g": max((v["g"] for v in mine.values()), default=START_GUESSES),
                                                  "times": [], "at": now})
        st["times"] = [t for t in st["times"] if now - t < 120]
        if now - st["at"] >= RETARGET_SECONDS:
            recent = [t for t in st["times"] if t > st["at"]]
            if len(recent) >= 4:
                per_target = len(recent) / max(now - st["at"], 1) * SHARE_SECONDS     # shares per SHARE_SECONDS
                if per_target > 2 or per_target < 0.5:
                    st["g"] *= min(max(per_target, 1 / VARDIFF_STEP), VARDIFF_STEP)
            elif now - max(st["times"][-1] if st["times"] else 0, st["at"]) > 6 * SHARE_SECONDS:
                st["g"] /= 4                                                      # too hard: no share for a while
            st["at"] = now
        st["g"] = min(max(MIN_GUESSES, st["g"]), cap)
        return st["g"]

    def work(self, address, worker, mode, visitor=""):
        if mode not in ("solo", "public"):
            raise ValueError("mode must be solo or public")
        worker = re.sub(r"[^A-Za-z0-9_.-]", "", str(worker or "default"))[:32] or "default"
        self.script_for(address)
        tpl = self.template()
        bits = int(tpl["bits"], 16)
        target = target_from_bits(bits)
        block_guesses = TWO256 / (target + 1)
        training = [(bytes.fromhex(t["script"]), t["amount"]) for t in tpl.get("trainingpayouts", [])]
        reward = tpl["coinbasevalue"] - sum(a for _, a in training)
        fee = reward * FEE_PCT // 100
        with self.lock:
            self.extranonce += 1
            en = self.extranonce
            g = self.guesses_for((address, worker), block_guesses)
            outs = [(self.fee_script, fee)] + training + self.miner_outputs(mode, reward - fee, address, block_guesses)
        cb_txid, _ = coinbase(tpl, outs, en)
        txids = [cb_txid] + [bytes.fromhex(t["txid"])[::-1] for t in tpl["transactions"]]
        ntime = max(tpl["curtime"], tpl["mintime"])
        prefix = (struct.pack("<i", tpl["version"]) + bytes.fromhex(tpl["previousblockhash"])[::-1]
                  + merkle_root(txids) + struct.pack("<II", ntime, bits))
        share_target = min(int(TWO256 / g) - 1, TWO256 - 1)
        job = hashlib.sha256(prefix + struct.pack("<Q", en)).hexdigest()[:24]
        with self.lock:
            # the reward transaction is rebuilt if the job finds a block: with many trainers it is big, and jobs are many
            self.add_job(job, {"t": time.time(), "prefix": prefix, "miners": outs[1 + len(training):], "fee": fee, "en": en,
                               "tpl": tpl, "address": address, "worker": worker, "visitor": visitor, "mode": mode, "share_target": share_target,
                               "guesses": g, "target": target, "reward": reward - fee, "nonces": set()})
        return {"job": job, "prefix": prefix.hex(), "share_target": f"{share_target:064x}",
                "block_target": f"{target:064x}", "height": tpl["height"], "mode": mode,
                "guesses_per_share": round(g), "expires": JOB_TTL}

    def submit(self, job_id, nonce):
        with self.lock:
            job = self.jobs.get(job_id)
            if not job and job_id in getattr(self, "stale_jobs", ()):
                return {"ok": False, "error": "stale (a new block was found; ask for new work)"}
            if not job or time.time() - job["t"] > JOB_TTL:
                return {"ok": False, "error": "unknown or expired job"}
            if not isinstance(nonce, int) or not 0 <= nonce < 2**32:
                return {"ok": False, "error": "bad nonce"}
            if nonce in job["nonces"]:
                return {"ok": False, "error": "duplicate"}
            if len(job["nonces"]) >= MAX_NONCES_PER_JOB:
                return {"ok": False, "error": "too many shares for this job; ask for new work"}
            job["nonces"].add(nonce)
            self.nonces += 1
            if self.nonces > MAX_NONCES:                # full: the job with the most goes; its miner just asks for new work
                self.drop_job(max(self.jobs, key=lambda j: len(self.jobs[j]["nonces"])))
            stale = self.tpl and job["tpl"]["previousblockhash"] != self.tpl["previousblockhash"]
        if stale:
            return {"ok": False, "error": "stale (a new block was found; ask for new work)"}
        header = job["prefix"] + struct.pack("<I", nonce)
        h = int(self.node.call("getpowhash", header.hex()), 16)
        if h > job["share_target"]:
            return {"ok": False, "error": "share does not meet the target"}
        now = time.time()
        with self.lock:
            self.db.execute("INSERT INTO shares (t, address, worker, mode, guesses) VALUES (?,?,?,?,?)",
                            (now, job["address"], job["worker"], job["mode"], job["guesses"]))
            self.db.commit()
            self.worker_state((job["address"], job["worker"]),
                              lambda _: {"g": job["guesses"], "times": [], "at": now})["times"].append(now)
        if h > job["target"]:
            return {"ok": True}
        tpl = job["tpl"]
        training = [(bytes.fromhex(t["script"]), t["amount"]) for t in tpl.get("trainingpayouts", [])]
        _, cb_full = coinbase(tpl, [(self.fee_script, job["fee"])] + training + job["miners"], job["en"])
        block = header + varint(1 + len(tpl["transactions"])) + cb_full + b"".join(
            bytes.fromhex(t["data"]) for t in tpl["transactions"])
        res = self.node.call("submitblock", block.hex())
        bhash = sha256d(header)[::-1].hex()
        if res is not None:
            return {"ok": True, "block_rejected": res}
        with self.lock:
            self.db.execute("INSERT OR IGNORE INTO blocks VALUES (?,?,?,?,?,?,?,?)",
                            (tpl["height"], bhash, now, job["mode"], job["address"], job["worker"], job["reward"], ""))
            self.db.commit()
            self.tpl_time = 0                                   # fetch the next template right away
        return {"ok": True, "block": bhash}

    # stats
    @staticmethod
    def rate(guesses, first, now, span=600):
        """Guesses/s for one worker over the last `span` s. A worker that started less than `span` ago is timed from
        its first share (plus one share interval, the work before that share), so a new miner shows its real speed."""
        return guesses / max(30, min(span, now - first + SHARE_SECONDS))

    def hashrate(self, where="", args=(), span=600):
        """Pool-wide guesses/s: all share work in the last `span` s over `span` s. Not a sum of per-worker rates:
        miners that reconnect under fresh worker names would each be timed from their first share, and a lucky
        early share then counts the same work several times over (the pool showed more speed than the network)."""
        g, = self.db.execute(f"SELECT SUM(guesses) FROM shares WHERE t > ? {where}", (time.time() - span, *args)).fetchone()
        return (g or 0) / span

    def network_hashrate(self, info):
        """Network guesses/s over the last 60 blocks (~1 hour). The node's default (120 blocks) lags well behind when
        miners join or leave quickly, which made the pool look faster than the whole network."""
        try:
            return self.node.call("getnetworkhashps", 60)
        except Exception:
            return info.get("networkhashps")

    def stats(self):
        tpl = self.template()
        target = target_from_bits(int(tpl["bits"], 16))
        block_guesses = TWO256 / (target + 1)
        info = self.node.call("getmininginfo")
        miners, = self.db.execute("SELECT COUNT(DISTINCT address || '.' || worker) FROM shares WHERE t > ?",
                                  (time.time() - 600,)).fetchone()
        blocks = [dict(zip(("height", "hash", "time", "mode", "finder", "worker", "reward"), r)) for r in self.db.execute(
            "SELECT height, hash, t, mode, finder, worker, reward FROM blocks ORDER BY t DESC LIMIT 25")]
        for b in blocks:   # still on the main chain?
            try:
                b["confirmations"] = self.node.call("getblockheader", b["hash"])["confirmations"]
            except Exception:
                b["confirmations"] = -1
        win = self.window(block_guesses)
        tot = sum(w for _, w in win) or 1
        return {
            "network": {"height": tpl["height"] - 1, "difficulty": info.get("difficulty"),
                        "hashrate": self.network_hashrate(info), "block_guesses": block_guesses,
                        "reward": block_reward(tpl), "training_share": sum(t["amount"] for t in tpl.get("trainingpayouts", []))},
            "pool": {"hashrate": self.hashrate(), "solo_hashrate": self.hashrate("AND mode='solo'"),
                     "public_hashrate": self.hashrate("AND mode='public'"), "miners": miners, "fee_pct": FEE_PCT,
                     "window_blocks": WINDOW},
            "window": [{"address": a, "percent": round(100 * w / tot, 3)} for a, w in win[:50]],
            "blocks": blocks, "time": time.time(),
        }

    def worker_work(self, address, prefix, since, until):
        """Share work credited to `address` by workers whose name starts with `prefix`, between two times: what GPU
        rentals bill on (wallet/RENTALS.md). guesses = hashes the work stands for; minutes = minutes with a share."""
        if len(address) > 100 or not re.fullmatch(r"[A-Za-z0-9]+", address):
            raise ValueError("bad address")
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,32}", prefix):
            raise ValueError("bad worker prefix")
        since, until = float(since), float(until)
        g, n, first, last, minutes = self.db.execute(
            "SELECT SUM(guesses), COUNT(*), MIN(t), MAX(t), COUNT(DISTINCT CAST(t / 60 AS INTEGER)) FROM shares "
            "WHERE address=? AND t >= ? AND t < ? AND substr(worker, 1, ?) = ?",
            (address, since, until, len(prefix), prefix)).fetchone()
        return {"address": address, "prefix": prefix, "since": since, "until": until, "guesses": g or 0,
                "shares": n, "first": first, "last": last, "minutes": minutes, "share_seconds": SHARE_SECONDS}

    def miner(self, address):
        if len(address) > 100 or not re.fullmatch(r"[A-Za-z0-9]+", address):
            raise ValueError("bad address")
        now = time.time()
        workers = [{"worker": w, "mode": m, "hashrate": self.rate(g, first, now), "shares": n, "last": last}
                   for w, m, g, n, first, last in self.db.execute(
            "SELECT worker, mode, SUM(guesses), COUNT(*), MIN(t), MAX(t) FROM shares WHERE address=? AND t > ? "
            "GROUP BY worker, mode", (address, now - 600))]
        blocks = [dict(zip(("height", "hash", "time", "mode", "worker", "reward"), r)) for r in self.db.execute(
            "SELECT height, hash, t, mode, worker, reward FROM blocks WHERE finder=? ORDER BY t DESC LIMIT 50", (address,))]
        tpl = self.template()
        win = self.window(TWO256 / (target_from_bits(int(tpl["bits"], 16)) + 1))
        tot = sum(w for _, w in win) or 1
        share = next((w for a, w in win if a == address), 0)
        return {"address": address, "workers": workers, "hashrate": sum(w["hashrate"] for w in workers),
                "blocks": blocks, "window_percent": round(100 * share / tot, 3)}


def make_handler(pool):
    class H(BaseHTTPRequestHandler):
        def reply(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path, _, query = self.path.partition("?")
            path = path.rstrip("/").removeprefix("/coin")
            try:
                if path == "/api/stats":
                    return self.reply(200, pool.stats())
                if path == "/api/miner":
                    q = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
                    return self.reply(200, pool.miner(q.get("address", "")))
                if path == "/api/worker":             # GPU rentals: one worker group's share work over a time window
                    q = {k: urllib.parse.unquote(v) for k, v in (p.split("=", 1) for p in query.split("&") if "=" in p)}
                    now = time.time()
                    return self.reply(200, pool.worker_work(q.get("address", ""), q.get("prefix", ""),
                                                            q.get("since", now - 3600), q.get("until", now + 60)))
                if path == "/api/validate":           # used by the website's account page (SHBC address)
                    q = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
                    a = urllib.parse.unquote(q.get("address", ""))[:100]
                    ok = bool(re.fullmatch(r"[A-Za-z0-9]{20,90}", a)) and pool.node.call("validateaddress", a).get("isvalid", False)
                    return self.reply(200, {"address": a, "isvalid": bool(ok)})
            except ValueError as e:
                return self.reply(400, {"error": str(e)})
            except Exception as e:
                return self.reply(503, {"error": f"pool not ready: {e}"})
            self.reply(404, {"error": "not found"})

        def visitor(self):
            """The address asking: the connection's, or the one the web server in front of us reports (it adds it last)."""
            ip = self.client_address[0]
            if ip.startswith("127.") or ip == "::1":
                ip = self.headers.get("X-Forwarded-For", "").split(",")[-1].strip()[:45]
                if not ip and not getattr(pool, "warned", False):
                    pool.warned = True
                    print("pool: the web server in front doesn't send X-Forwarded-For, so the limits per visitor count reward addresses instead", flush=True)
            return visitor_key(ip)

        def do_POST(self):
            path = self.path.partition("?")[0].rstrip("/").removeprefix("/coin")
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > MAX_BODY:
                return self.reply(413, {"error": "bad body"})
            try:
                req = json.loads(self.rfile.read(n))
                if path == "/api/work":
                    who = self.visitor()
                    if pool.too_fast(who):
                        return self.reply(429, {"error": "too many work requests; wait a minute"})
                    return self.reply(200, pool.work(str(req.get("address", "")), req.get("worker"),
                                                     str(req.get("mode", "solo")), who))
                if path == "/api/submit":
                    who = self.visitor()
                    if pool.too_many_bad(who):
                        return self.reply(429, {"ok": False, "error": "too many refused shares; wait a minute"})
                    res = pool.submit(str(req.get("job", "")), req.get("nonce"))
                    pool.count_bad(who, res)
                    return self.reply(200, res)
            except (ValueError, KeyError, TypeError) as e:
                return self.reply(400, {"error": str(e)})
            except Exception as e:
                traceback.print_exc()
                return self.reply(503, {"error": f"pool not ready: {e}"})
            self.reply(404, {"error": "not found"})

        def log_message(self, *a):
            pass
    return H


# ---------------------------------------------------------------- stratum
STRATUM = """
Shbeeb Coin stratum (stratum v1 framing; one JSON object per line). Work is a 76-byte header prefix: the miner only
varies the 4-byte nonce, so there is no coinbase/extranonce assembly on the miner (each worker gets its own prefix).

  -> {"id":1,"method":"mining.subscribe","params":["miner/1.0"]}
  <- {"id":1,"result":[[["mining.notify","<session>"]],"",0],"error":null}
  -> {"id":2,"method":"mining.authorize","params":["<SHBC address>.<worker>","<password>"]}
       password "x" or anything = solo; "public" (or containing mode=public) = public/PPLNS
  <- {"id":2,"result":true,"error":null}
  <- {"id":null,"method":"mining.set_target","params":["<share target, 64 hex>"]}
  <- {"id":null,"method":"mining.notify","params":["<job>","<prefix, 152 hex>","<block target, 64 hex>",<height>,<clean>]}
  -> {"id":3,"method":"mining.submit","params":["<address.worker>","<job>","<nonce, 8 hex>"]}
       nonce hex is the uint32 value big-endian ("0000002a" = 42); the header is prefix + nonce as 4 bytes little-endian
  <- {"id":3,"result":true,"error":null}            or  "error":[code,"message",null]  (21 stale/unknown, 22 duplicate,
                                                         23 low difficulty, 24 unauthorized, 20 other)
A share is valid when ShbeebHash(prefix + nonce) <= share target; at <= block target it is also a block.
New work is pushed on every new block (clean=true) and every 60 s (clean=false, a fresh prefix and difficulty).
"""
STRATUM_MAX_LINE = 4096
STRATUM_PER_IP = 64
STRATUM_IDLE = 600
STRATUM_REFRESH = 60


def visitor_key(ip):
    """What limits per visitor count: an IPv4 address, or an IPv6 address's /64 (one customer has a whole one)."""
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if a.version == 6 and a.ipv4_mapped:
        return str(a.ipv4_mapped)
    return str(ipaddress.ip_network((a, 64), strict=False).network_address) if a.version == 6 else str(a)


class StratumSession(socketserver.StreamRequestHandler):
    timeout = STRATUM_IDLE

    def setup(self):
        super().setup()
        srv = self.server
        self.ip = visitor_key(self.client_address[0])
        self.send_lock = threading.Lock()
        self.auth = None                        # (address, worker, mode)
        self.jobs = {}                          # job ids given to this connection, oldest first
        self.sid = os.urandom(4).hex()
        self.last_work = 0.0
        with srv.lock:
            srv.per_ip[self.ip] = srv.per_ip.get(self.ip, 0) + 1
            self.allowed = srv.per_ip[self.ip] <= STRATUM_PER_IP
            if self.allowed:
                srv.sessions.add(self)

    def finish(self):
        srv = self.server
        with srv.lock:
            srv.per_ip[self.ip] -= 1
            if not srv.per_ip[self.ip]:
                del srv.per_ip[self.ip]
            srv.sessions.discard(self)
        try:
            super().finish()
        except OSError:
            pass

    def send(self, obj):
        data = (json.dumps(obj) + "\n").encode()
        with self.send_lock:
            self.wfile.write(data)
            self.wfile.flush()

    def push_work(self, clean):
        """Give this worker a fresh job (its own prefix and share target)."""
        address, worker, mode = self.auth
        w = self.server.pool.work(address, worker, mode, self.ip)
        self.jobs[w["job"]] = True
        while len(self.jobs) > MAX_JOBS_PER_CONNECTION:
            self.jobs.pop(next(iter(self.jobs)))
        self.last_work = time.time()
        self.send({"id": None, "method": "mining.set_target", "params": [w["share_target"]]})
        self.send({"id": None, "method": "mining.notify",
                   "params": [w["job"], w["prefix"], w["block_target"], w["height"], bool(clean)]})

    def handle(self):
        if not self.allowed:
            return
        pool = self.server.pool
        while True:
            try:
                line = self.rfile.readline(STRATUM_MAX_LINE + 1)
            except (socket.timeout, OSError):
                return
            if not line or len(line) > STRATUM_MAX_LINE:
                return
            line = line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
                rid, method, params = req.get("id"), req.get("method"), req.get("params") or []
            except (ValueError, AttributeError):
                return
            try:
                if method == "mining.subscribe":
                    self.send({"id": rid, "result": [[["mining.notify", self.sid]], "", 0], "error": None})
                elif method == "mining.authorize":
                    user, password = str(params[0]), str(params[1] if len(params) > 1 else "")
                    address, _, worker = user.partition(".")
                    mode = "public" if "public" in password.lower() else "solo"
                    if pool.too_fast(self.ip):
                        self.send({"id": rid, "result": None, "error": [20, "too many work requests; wait a minute", None]})
                        continue
                    pool.script_for(address)                       # raises ValueError if not an SHBC address
                    self.auth = (address, worker or "default", mode)
                    self.send({"id": rid, "result": True, "error": None})
                    self.push_work(True)
                elif method == "mining.submit":
                    if not self.auth:
                        self.send({"id": rid, "result": None, "error": [24, "unauthorized", None]})
                        continue
                    job, nonce_hex = str(params[1]), str(params[2])
                    if job not in self.jobs:
                        self.send({"id": rid, "result": None, "error": [21, "unknown or expired job", None]})
                        continue
                    if not re.fullmatch(r"(0x)?[0-9a-fA-F]{1,8}", nonce_hex):
                        self.send({"id": rid, "result": None, "error": [20, "bad nonce", None]})
                        continue
                    if pool.too_many_bad(self.ip):
                        self.send({"id": rid, "result": None, "error": [20, "too many refused shares; wait a minute", None]})
                        continue
                    res = pool.submit(job, int(nonce_hex, 16))
                    pool.count_bad(self.ip, res)
                    if res.get("ok"):
                        self.send({"id": rid, "result": True, "error": None})
                        if res.get("block"):
                            print(f"stratum: block {res['block']} by {self.auth[0]}.{self.auth[1]}", flush=True)
                    else:
                        err = res.get("error", "")
                        code = 22 if "duplicate" in err else 23 if "target" in err else 21 if ("stale" in err or "job" in err) else 20
                        self.send({"id": rid, "result": None, "error": [code, err, None]})
                        if code == 21:
                            self.push_work(True)
                elif method in ("mining.extranonce.subscribe", "mining.configure", "mining.suggest_difficulty"):
                    self.send({"id": rid, "result": False, "error": None})
                else:
                    self.send({"id": rid, "result": None, "error": [20, "unknown method", None]})
            except ValueError as e:
                self.send({"id": rid, "result": None, "error": [20, str(e), None]})
            except (OSError, BrokenPipeError):
                return
            except Exception as e:
                traceback.print_exc()
                try:
                    self.send({"id": rid, "result": None, "error": [20, f"pool not ready: {e}", None]})
                except OSError:
                    return


class StratumServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128

    def __init__(self, addr, pool):
        self.pool, self.lock, self.sessions, self.per_ip = pool, threading.Lock(), set(), {}
        super().__init__(addr, StratumSession)
        threading.Thread(target=self.pusher, daemon=True).start()

    def pusher(self):
        """New block -> clean work to everyone; otherwise refresh each worker's job every STRATUM_REFRESH s."""
        last_prev = None
        while True:
            time.sleep(1)
            try:
                prev = self.pool.template()["previousblockhash"]
            except Exception:
                continue
            new_block = last_prev is not None and prev != last_prev
            last_prev = prev
            with self.lock:
                sessions = [s for s in self.sessions if s.auth]
            for s in sessions:
                if new_block or time.time() - s.last_work > STRATUM_REFRESH:
                    try:
                        s.push_work(new_block)
                    except Exception:
                        pass


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fee-address", required=True, help="SHBC address that receives the pool fee")
    ap.add_argument("--rpcport", type=int, default=9732)
    ap.add_argument("--rpchost", default="127.0.0.1")
    ap.add_argument("--datadir", default=os.path.expanduser("~/.shbeeb"))
    ap.add_argument("--chain", default="", help="'' for main, testnet4, regtest (cookie subfolder)")
    ap.add_argument("--rpcuser")
    ap.add_argument("--rpcpassword")
    ap.add_argument("--listen", default="127.0.0.1:8096")
    ap.add_argument("--db", default=os.path.expanduser("~/shbc-pool.db"))
    ap.add_argument("--stratum", help="also serve stratum on HOST:PORT (e.g. 0.0.0.0:3340)")
    a = ap.parse_args()
    node = Node(a.rpcport, a.datadir, a.chain, a.rpcuser, a.rpcpassword, a.rpchost)
    fee = bytes.fromhex(node.call("validateaddress", a.fee_address)["scriptPubKey"])
    pool = Pool(node, fee, a.db)
    host, port = a.listen.rsplit(":", 1)
    srv = ThreadingHTTPServer((host, int(port)), make_handler(pool))
    if a.stratum:
        shost, sport = a.stratum.rsplit(":", 1)
        st = StratumServer((shost, int(sport)), pool)
        threading.Thread(target=st.serve_forever, daemon=True).start()
        print(f"stratum on {a.stratum}", flush=True)
    print(f"Shbeeb Coin pool on {a.listen} (fee {FEE_PCT}% to {a.fee_address})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
