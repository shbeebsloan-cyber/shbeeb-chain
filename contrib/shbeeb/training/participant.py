"""A proof-of-training participant: trains, shares checkpoints, checks other trainers, posts on chain.

No servers: checkpoints and training text are files named by their SHA256 (a checkpoint's is its fingerprint) that
the trainer's own node shares with its peers (importtrainingfile). Every node fetches the files the chain points to
from peers by itself; a trainer just asks its node where a file is (gettrainingfile) and waits until it's there.
"""
import hashlib
import json
import os
import re
import random
import struct
import time

import protocol as P
import ptrain

P2P_URL = "p2p"     # the commit's url field: checkpoints travel between nodes, not from a web address


class Store:
    """Checkpoints through the local node's shared training files."""

    def __init__(self, folder, rpc, wait=900):
        self.dir, self.rpc, self.wait = folder, rpc, wait
        os.makedirs(folder, exist_ok=True)
        self.deadline = None
        self.stop_height = None  # give up waiting for peers once the chain reaches this height (see out_of_time)
        self.url = P2P_URL

    def _import(self, data, name):
        path = os.path.join(self.dir, name + ".bin")
        tmp = path + ".part"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
        got = self.rpc("importtrainingfile", os.path.abspath(path))["hash"]
        os.remove(path)                   # the node keeps the copy
        return got

    def put(self, model, publish=True):
        data = ptrain.to_bytes(model)
        if ptrain.pieced(model.arch):     # the pieces first, then the index that names them (the fingerprint)
            return self.put_pieced(data)[0]
        fp = hashlib.sha256(data).hexdigest()
        got = self._import(data, fp)
        assert got == fp, (got, fp)
        return fp

    def put_pieced(self, data):
        """Share bytes as pieces plus the index naming them. Returns (index SHA256, index size)."""
        for i, piece in enumerate(ptrain.pieces(data)):
            self._import(piece, f"piece{i}")
        index = ptrain.index_bytes(data)
        fp = hashlib.sha256(index).hexdigest()
        got = self._import(index, fp)
        assert got == fp, (got, fp)
        return fp, len(index)

    def get_pieced(self, fp, size, wait=None):
        """Bytes shared with put_pieced (asks our node to fetch them first)."""
        self.rpc("fetchtrainingfile", fp, size, True)
        index = open(self.file(fp, "delta index", wait), "rb").read()
        return b"".join(open(self.file(h, "delta piece", wait), "rb").read() for h, _ in ptrain.parse_index(index))

    def out_of_time(self):
        """True once the chain has reached stop_height: the step waiting for files must give way (main, round 204:
        trainers spent hours waiting for missing audit checkpoints and sent no check verdict at all)."""
        return self.stop_height is not None and self.rpc("getblockcount") >= self.stop_height

    def file(self, sha, what="file", wait=None):
        """Local path of a shared file, waiting (up to `wait` s, default self.wait) for the node to fetch it from peers."""
        deadline = time.monotonic() + (self.wait if wait is None else wait)
        if self.deadline is not None:
            deadline = min(deadline, self.deadline)
        while True:
            info = self.rpc("gettrainingfile", sha)
            if info["have"]:
                return info["path"]
            remaining = deadline - time.monotonic()
            if remaining <= 0 or self.out_of_time():
                raise LookupError(f"{what} {sha[:12]} not available from any peer yet")
            time.sleep(min(3, remaining))

    def get(self, fp, urls=(), wait=None):
        """Model with fingerprint fp (the node fetches it from peers if the chain points to it); verified."""
        data = open(self.file(fp, "checkpoint", wait), "rb").read()
        if len(data) < 64 * 36 and len(data) % 36 == 0:  # a piece index: the node fetches the pieces it lists
            data = b"".join(open(self.file(h, "checkpoint piece", wait), "rb").read() for h, _ in ptrain.parse_index(data))
        m = ptrain.from_bytes(data)
        assert m.fingerprint() == fp
        return m


DELTAS = os.environ.get("SHBEEB_DELTAS", "1") != "0"   # write delta records with our commits (DELTA-AND-EXPERTS.md A)
DELTA_WAIT = 300          # how long to wait for a checkpoint's delta before waiting for the full file instead
FALLBACK_WAIT = 900       # v4: wait this long (s) for the round's model before training from the fallback instead
UPLOAD_HOLD_BLOCKS = 10   # wait this far into the commit window for our last files to get out, then commit anyway


def upload_backlog(files):
    """Our own files (listtrainingfiles) that outside peers asked for but haven't received in full yet: the sign of an
    upload that can't keep up. Those files exist nowhere else, so committing more work only piles up more of them.
    Empty on nodes too old to report it."""
    return [f for f in files if f.get("own") and f.get("have") and f.get("requested_groups", 0) > 0
            and f.get("served_bytes", 0) < f["size"]]


def _varint(n):
    if n < 0xFD:
        return bytes([n])
    return b"\xfd" + struct.pack("<H", n) if n <= 0xFFFF else b"\xfe" + struct.pack("<I", n)


def _push(data):
    if len(data) <= 75:
        return bytes([len(data)]) + data
    if len(data) <= 255:
        return b"\x4c" + bytes([len(data)]) + data
    return b"\x4d" + struct.pack("<H", len(data)) + data


def unfunded_tx(outputs, coin=None):
    """Raw transaction with no inputs (or just `coin`, {"txid", "vout"}, as input 0) and these [(sats, scriptPubKey bytes)] outputs, for fundrawtransaction.
    (createrawtransaction can't make an OP_RETURN output that carries value, which v3 deposits and bonds are.)"""
    ins = _varint(0) if coin is None else (_varint(1) + bytes.fromhex(coin["txid"])[::-1] + struct.pack("<I", coin["vout"])
                                           + _varint(0) + b"\xfd\xff\xff\xff")
    outs = b"".join(struct.pack("<q", v) + _varint(len(s)) + s for v, s in outputs)
    return (struct.pack("<i", 2) + ins + _varint(len(outputs)) + outs + struct.pack("<I", 0)).hex()


class Pending(Exception):
    """A checkpoint a check needs hasn't arrived from peers yet (retry later in the check window)."""

    def __init__(self, fp):
        super().__init__(f"checkpoint {fp[:12]} not here yet")
        self.fp = fp


class Participant:
    """cheat=True skips half of every slice. check_mode (tests only): "honest", "fail_all" (griefs without
    replaying) or "forge_pass" (passes everything without replaying, with made-up reveals). Tests can also set
    per-target modes in `override` ({target_txid: "fail" or "collude"}; collude = pass a cheater's slice with the
    reveal the cheater handed over). v3: `audit` = how many accepted commits of the last round (after the winner)
    to spot-check one slice of, and dispute if fake; `appeal` = dispute our own commit if it was wrongly failed."""

    def __init__(self, name, rpc, store, backend=None, cheat=False, check_mode="honest", audit=3, appeal=True, lane=None):
        self.name, self.rpc, self.store, self.cheat, self.check_mode = name, rpc, store, cheat, check_mode
        self.lane = lane             # part C: the expert lane we train (None: picked from our name, see my_lane)
        self.backend = backend or ptrain.CPU()
        self.ledger = P.Ledger(rpc)
        self._data = {}
        self.commits = {}            # epoch -> our commit txid
        self.override = {}
        self.audit, self.appeal = audit, appeal
        self.disputes = {}           # target txid -> our dispute txid
        self.why = {}                # (target, slice) -> why our check of it failed
        self.fell_back = None        # v4: (round, why) when we last trained from the fallback model
        self.last_lane = None        # part C: the lane our last commit trained (None before experts)
        self._checked = {}           # epoch -> {(kind, target, slice): (ok, score, reveal)} done so far
        self.missing = []            # checkpoints the last non-final check() was still waiting for
        self.pending_wait = 20       # seconds a non-final check waits for a missing checkpoint before retrying later
        # The final pass starts FINAL_BLOCKS before the window ends and the verdict must be sent before it closes, so
        # it can't use the store's long default wait (900 s): one withheld checkpoint would block every verdict.
        # seconds the final pass waits for a checkpoint still missing. 5 s was far too short: a file a peer is still
        # sending counted as withheld, and the checker lost its deposit. The final pass runs in the last FINAL_BLOCKS of
        # the window, which is long enough for a few of these waits.
        self.final_wait = 90
        self._deltas = {}            # checkpoint fp -> (delta index fp, its size, base fp), from commits' manifests
        self._manifests = set()      # manifests already read
        self._bases = {}             # base fp -> model (the last two), to rebuild checkpoints from deltas
        self.rebuilt = 0             # checkpoints we got from deltas instead of full files

    def my_lane(self):
        """Part C: the lane we train once experts begin. Fixed per trainer (so it keeps its lane's model and the
        deltas against it), spread evenly over the lanes by our name unless set (--expert)."""
        if self.lane is not None:
            return self.lane
        return int(hashlib.sha256(self.name.encode()).hexdigest(), 16) % P.LANES

    def data(self, phase, e=0, lane=None):
        """(train, held-out, extra lr shift) for a schedule phase in round e (lane: part C expert lane, None before
        experts); loaded once."""
        forever = P.forever(e, self.ledger.p)
        name, lr_extra = ptrain.phase_spec(phase, forever) if lane is None else ptrain.lane_spec(phase, lane)
        if name not in self._data:   # by text, not phase: the ladder and subject phases reuse big texts
            tok = ptrain.ARCHS.get(P.model_of(phase), {}).get("TOK")
            tok_path = self.store.file(ptrain.CORPORA[ptrain.TOKENIZERS[tok]["SOURCE"]][1], "training text") if tok else None
            where = lambda c: self.store.file(ptrain.CORPORA[c][1], "training text")
            while len(self._data) >= 2:  # two texts at a time (our lane's and a checked lane's): the mixes are big
                self._data.pop(next(iter(self._data)))
            self._data[name] = ptrain.phase_data(phase, where, tok_path, forever, lane)[:2]
        return (*self._data[name], lr_extra)

    def model(self, fp, wait=None):
        """The model named fp: a model's fresh weights, the exact average a merge id names (each part fetched from
        peers and checked), or a shared checkpoint. wait: seconds to wait for files from peers (None: the store's)."""
        m = P.init_model(fp)
        if m is not None:
            return m
        if fp in self.ledger.aliases:            # part C: an expert's first model is the general model's weights
            return self.model(self.ledger.aliases[fp], wait)
        parts = self.ledger.merged.get(fp)
        if parts:
            return ptrain.merge((self._get(x, wait) for x in parts), len(parts))
        return self._get(fp, wait)

    def _learn_deltas(self):
        """Read the delta manifests of the last few rounds' commits that our node has (and ask it for the rest)."""
        e = self.rpc("getblockcount") // self.ledger.p["L"]
        for k in range(max(0, e - 2), e + 1):
            for c in self.ledger.round(k)["commits"].values():
                m = P.delta_manifest(c.get("url", ""), len(c["fps"]))
                if not m or m[0] in self._manifests:
                    continue
                info = self.rpc("gettrainingfile", m[0])
                if not info["have"]:
                    self.rpc("fetchtrainingfile", m[0], m[1], False)
                    continue
                data = open(info["path"], "rb").read()
                self._manifests.add(m[0])
                if len(data) != m[1]:
                    continue
                base = c.get("base") or self.ledger.round(k)["base"]
                for i, fp in enumerate(c["fps"]):
                    h, size = data[36 * i:36 * i + 32], struct.unpack("<I", data[36 * i + 32:36 * i + 36])[0]
                    if any(h) and size:
                        self._deltas.setdefault(fp, (h.hex(), size, base))

    def _base(self, fp, wait):
        if fp not in self._bases:
            while len(self._bases) >= 2:
                self._bases.pop(next(iter(self._bases)))
            self._bases[fp] = self.model(fp, wait)
        return self._bases[fp]

    def _get(self, fp, wait=None):
        """A shared checkpoint: from its delta if a commit published one and our node lacks the full file (rebuilt,
        checked against its fingerprint, and shared whole from our node), else the full file as before."""
        try:
            have = self.rpc("gettrainingfile", fp)["have"]
        except (TypeError, KeyError):
            have = True                      # a stand-in node (tests) that only serves full files
        if not have:
            if fp not in self._deltas:
                self._learn_deltas()
            d = self._deltas.get(fp)
            if d and d[2] != fp:
                try:
                    budget = DELTA_WAIT if wait is None else min(wait, DELTA_WAIT)
                    rec = self.store.get_pieced(d[0], d[1], wait=budget)
                    m = ptrain.apply_delta(self._base(d[2], wait), rec)
                    self.store.put(m)
                    self.rebuilt += 1
                    return m
                except (LookupError, AssertionError, OSError):
                    pass                     # no delta in time, or a bad one: the full file as before
        return self.store.get(fp, wait=wait)

    def _send(self, inputs, outputs, change_pos, raw=None):
        raw = raw or self.rpc("createrawtransaction", inputs, outputs)
        funded = self.rpc("fundrawtransaction", raw, {"add_inputs": True, "changePosition": change_pos, "fee_rate": 2,
                                                      "lockUnspents": False})
        signed = self.rpc("signrawtransactionwithwallet", funded["hex"])
        assert signed["complete"], signed
        # v3 deposits and bonds are burned on purpose: allow that much to go to OP_RETURN
        return self.rpc("sendrawtransaction", signed["hex"], 0.1, 1_000_000)

    def _script(self, label):
        addr = self.rpc("getnewaddress", label)
        return self.rpc("getaddressinfo", addr)["scriptPubKey"]

    def _replay(self, start_model, seed, s, v2, phase=0, cheat=False, e=0, lane=None):
        """Replay slice s: returns (fingerprint one step before its end (v2) or None, final fingerprint).
        cheat=True replays the way a cheater trains (half the slice), as a colluding checker would."""
        sl = P.slice_len(phase, self.ledger.p)
        data, _, lr = self.data(phase, e, lane)
        if cheat:
            ptrain.train(start_model, self.backend, data, seed, s * sl, sl // 2, lr_extra=lr)
            fp = start_model.fingerprint()
            return fp, fp
        if not v2:
            ptrain.train(start_model, self.backend, data, seed, s * sl, sl, lr_extra=lr)
            return None, start_model.fingerprint()
        ptrain.train(start_model, self.backend, data, seed, s * sl, sl - 1, lr_extra=lr)
        reveal = start_model.fingerprint()
        ptrain.train(start_model, self.backend, data, seed, (s + 1) * sl - 1, 1, lr_extra=lr)
        return reveal, start_model.fingerprint()

    def train_and_commit(self, e, peers_urls=()):
        """Train round e and post the commit. Returns its txid, or None once the schedule is complete."""
        p = self.ledger.p
        phase = self.ledger.state_for(e)["phase"]
        if phase >= P.stages_for(e, p):
            return None
        ver = P.version_for(e, p)
        v2 = ver >= 2
        base_fp = self.ledger.model_for(e)
        fallback_fp = self.ledger.fallback_for(e)
        lane = None
        if P.experts_on(e, p, phase):                       # part C: train our lane's model on its subject
            lane = self.my_lane()
            base_fp, fallback_fp = self.ledger.lane_bases(e)[lane]
        self.last_lane = lane
        if fallback_fp != base_fp:
            # v4: if the round's model can't be built (its checkpoints were never shared), train from the fallback
            try:
                model = self.model(base_fp, wait=FALLBACK_WAIT)
            except LookupError as ex:
                self.fell_back = (e, str(ex))
                base_fp = fallback_fp
                model = self.model(base_fp)
        else:
            model = self.model(base_fp)      # fresh weights, the merged average of last round, or a checkpoint
        if base_fp not in self.ledger.merged and base_fp not in self.ledger.aliases:
            self.store.put(model)
        ticket_addr = self.rpc("getnewaddress", f"shbeeb-training-{e}")
        script = self.rpc("getaddressinfo", ticket_addr)["scriptPubKey"]
        coin = self._coin(P.deposit_for(self.rpc("getblockcount") + 1, p) + P.MIN_TICKET) if P.fair_on(e, p) else None
        try:
            return self._train(e, phase, ver, lane, model, base_fp, ticket_addr, script, coin)
        except BaseException:
            if coin:
                self.rpc("lockunspent", True, [coin])
            raise

    def _coin(self, need):
        """With fair checks the training is tied to the coin that will pay for the commit: pick one and keep it."""
        note = os.path.join(self.store.dir, f"training-coin-{re.sub('[^A-Za-z0-9_-]', '_', str(self.name))}.json") if hasattr(self.store, "dir") else None
        if note and os.path.exists(note):                    # stopped in the middle of an earlier round: let that coin go
            try:
                with open(note) as f:
                    self.rpc("lockunspent", True, [json.load(f)])
            except Exception:
                pass                                         # spent meanwhile, or not locked any more
        coins = [c for c in self.rpc("listunspent", 1) if c.get("spendable", True)] or self.rpc("listunspent", 0)
        if not coins:
            raise RuntimeError("Insufficient funds: this wallet has no coin to pay the training deposit with")
        enough = [c for c in coins if round(c["amount"] * P.COIN) >= need + 100_000]
        c = min(enough, key=lambda c: c["amount"]) if enough else max(coins, key=lambda c: c["amount"])
        coin = {"txid": c["txid"], "vout": c["vout"]}
        if note:
            with open(note + ".part", "w") as f:
                json.dump(coin, f)
            os.replace(note + ".part", note)
        self.rpc("lockunspent", False, [coin])
        return coin

    def _train(self, e, phase, ver, lane, model, base_fp, ticket_addr, script, coin):
        p, v2 = self.ledger.p, ver >= 2
        seed = self.ledger.work_seed(e, script, f"{coin['txid']}:{coin['vout']}" if coin else None)
        fps, wits, records = [], [], []
        squeeze = P.compress_on(e, p, phase)               # part B: the final is base + Q(result - base)
        start = model.copy() if DELTAS or squeeze else None
        sl = P.slice_len(phase, p)
        nslices = p["STEPS"] // p["SLICE"]
        for s in range(nslices):
            if self.cheat:                                  # skips half of every slice
                data, _, lr = self.data(phase, e, lane)
                ptrain.train(model, self.backend, data, seed, s * sl, sl // 2, lr_extra=lr)
                reveal = model.fingerprint()
            else:
                reveal, _ = self._replay(model, seed, s, True, phase, e=e, lane=lane)
            if squeeze and s == nslices - 1:
                ptrain.compress(start, model, f"{seed}:q")
            fps.append(self.store.put(model))
            wits.append(P.witness(reveal))                  # the reveal itself is never published
            if DELTAS:                                      # this checkpoint as a delta from the round's start
                records.append(self.store.put_pieced(ptrain.delta_record(start, model)))
        url = self.store.url
        if records:                                         # one manifest entry per checkpoint
            manifest = b"".join(bytes.fromhex(h) + struct.pack("<I", n) for h, n in records)
            mfp = hashlib.sha256(manifest).hexdigest()
            assert self.store._import(manifest, mfp) == mfp
            url = f"{url} delta:{mfp}:{len(manifest)}"
        payload = P.encode_commit(e, base_fp, fps, url, wits if v2 else None, ver if v2 else None)
        if ver >= 3:                                        # output 2: the deposit
            raw = unfunded_tx([(0, b"\x6a" + _push(payload)), (P.MIN_TICKET, bytes.fromhex(script)),
                               (P.deposit_for(self.rpc("getblockcount") + 1, p), bytes.fromhex(P.DEPOSIT_SCRIPT))], coin)
            txid = self._send(None, None, 3, raw)
        else:
            txid = self._send([], [{"data": payload.hex()}, {ticket_addr: P.MIN_TICKET / P.COIN}], 2)
        # keep the ticket for our verdict: the wallet must not spend it on anything else
        self.rpc("lockunspent", False, [{"txid": txid, "vout": 1}], True)
        self.commits[e] = txid
        return txid

    def _check_one(self, e, info, target, s, v2, score_it=True, final=True):
        """(ok, score, reveal) for one job. info is the target's round (e = its epoch).
        final=False: if the starting checkpoint can't be fetched yet, raise Pending instead of failing the job, so the
        caller can retry later in the check window (a slow peer must not make an honest checker vote FAIL)."""
        c = info["commits"][target]
        mode = self.override.get(target, self.check_mode)
        if mode in ("fail_all", "fail"):
            return False, 0, None
        if mode == "forge_pass":
            return True, 1, os.urandom(32).hex()
        start_fp = c.get("base", info["base"]) if s == 0 else c["fps"][s - 1]   # v4: a fallback commit's own base
        try:
            model = self.model(start_fp, wait=self.final_wait if final else self.pending_wait)
        except AssertionError:
            self.why[(target, s)] = f"checkpoint {start_fp[:12]} did not match its fingerprint"
            return False, 0, None
        except LookupError:
            if not final:
                raise Pending(start_fp)
            self.why[(target, s)] = f"checkpoint {start_fp[:12]} was never available from any peer"
            return False, P.NO_FILE, None                           # checkpoints withheld to the end: fail
        lane = c.get("lane") if info.get("lanes") else None   # part C: replay on the target's lane
        seed = self.ledger.work_seed(e, c["script"], c.get("coin"))
        squeeze = s == len(c["fps"]) - 1 and P.compress_on(e, self.ledger.p, info["phase"])
        if squeeze:                                         # part B: the final is base + Q(replayed - base)
            base_fp = c.get("base", info["base"])
            try:
                base = self._base(base_fp, self.final_wait if final else self.pending_wait)   # cached, read only
            except AssertionError:
                self.why[(target, s)] = f"checkpoint {base_fp[:12]} did not match its fingerprint"
                return False, 0, None
            except LookupError:
                if not final:
                    raise Pending(base_fp)
                self.why[(target, s)] = f"checkpoint {base_fp[:12]} was never available from any peer"
                return False, P.NO_FILE, None
        reveal, end = self._replay(model, seed, s, v2, info["phase"], cheat=mode == "collude", e=e, lane=lane)
        if squeeze:
            end = ptrain.compress(base, model, f"{seed}:q").fingerprint()
        ok = end == c["fps"][s] and (not v2 or P.witness(reveal) == c["wits"][s])
        if not ok:
            self.why[(target, s)] = "replay did not match the committed result"

        score = 0
        # Fair checks: whether the final checkpoint was shared is the final slice's question (first and second check alike);
        # someone checking another slice can still pass it, without a score.
        fair, last_slice = P.fair_on(info["epoch"], self.ledger.p), s == len(c["fps"]) - 1
        if ok and (score_it or (fair and last_slice)):
            try:
                last = self._get(c["fps"][-1], wait=self.final_wait if final else self.pending_wait)
            except LookupError:
                if not final:
                    raise Pending(c["fps"][-1])
                # Withheld to the end: FAIL. The next model averages every accepted commit, so an accepted commit whose
                # final checkpoint nobody can get leaves every other trainer unable to start the next round (main,
                # round 107: 2 of round 106's 10 finals were never shared and only their trainer could go on).
                if fair and not last_slice:
                    return True, 0, reveal
                self.why[(target, s)] = f"final checkpoint {c['fps'][-1][:12]} was never available from any peer"
                return False, P.NO_FILE, None
            if score_it:
                score = ptrain.score(last, self.backend, self.data(info["phase"], info["epoch"], lane)[1], f"{info['mid_hash']}:heldout",
                                     self.ledger.p["HELDOUT"])
        return ok, score, reveal if ok else None

    def check(self, e, final=True):
        """Do our assigned checks for round e (call during its check window), and v3 jury duty on disputed commits
        of round e-1 (fair checks: its slices we are drawn to repeat). Returns [(target, slice, ok, score)]; self.why[(target, slice)] says why a job failed.
        final=False: returns None (and sends nothing) while any starting checkpoint is still missing; jobs already
        replayed are kept, so calling again later only fetches and replays what is left. Call with final=True near
        the end of the check window: a checkpoint still missing then counts as withheld (FAIL)."""
        mine = self.commits.get(e)
        info = self.ledger.round(e)
        jobs = [(t, s) for t, js in info["assign"].items() for c, s in js if c == mine]
        jury = [(t, s) for t, js in info["jury"].items() for c, s in js if c == mine]
        jury += [(t, s) for (t, s), part in info["parts"].items() if mine in part["jury"]]
        if not jobs and not jury:
            return []
        v2 = info["version"] >= 2
        prev = self.ledger.round(e - 1) if jury else None
        cache = self._checked.setdefault(e, {})
        todo = [(e, info, t, s, v2, True, "job") for t, s in jobs] + [(e - 1, prev, t, s, True, False, "jury") for t, s in jury]
        missing = []
        for ee, inf, t, s, vv, score_it, kind in todo:
            if (kind, t, s) in cache:
                continue
            try:
                cache[(kind, t, s)] = self._check_one(ee, inf, t, s, vv, score_it=score_it, final=final)
            except Pending as p:
                missing.append(p.fp)
        if missing:
            self.missing = missing
            return None
        done = [(t, s) + cache[(kind, t, s)] for _, _, t, s, _, _, kind in todo]
        if v2:
            payload = P.encode_verdicts(e, [(t, s, ok, score, rv) for t, s, ok, score, rv in done], info["version"])
        else:
            t, s, ok, score, _ = done[0]
            payload = P.encode_verdict(e, t, s, ok, score)
        self.rpc("lockunspent", True, [{"txid": mine, "vout": 1}], True)
        self._send([{"txid": mine, "vout": 1}], [{"data": payload.hex()}], 1)
        return [(t, s, ok, score) for t, s, ok, score, _ in done]

    def dispute(self, e, target, slice_=None):
        """v3: dispute commit `target` of round e (call in the commit window of round e+1). Posts the bond. With fair checks
        slice_ is the slice that is false."""
        p = self.ledger.p
        payload = P.encode_dispute(e, target, slice_)
        raw = unfunded_tx([(0, b"\x6a" + _push(payload)), (p["BOND"], bytes.fromhex(P.DEPOSIT_SCRIPT)),
                           (P.MIN_TICKET, bytes.fromhex(self._script(f"shbeeb-dispute-{e}")))])
        txid = self._send(None, None, 3, raw)
        self.disputes[target] = txid
        return txid

    def watch(self, e):
        """v3, in the commit window of round e+1: appeal our own commit of round e if it was wrongly failed (not needed with
        fair checks: every FAIL is checked again by others), and
        spot-check one random slice of round e's winner (and up to `audit` other accepted commits); dispute any
        that don't replay. Returns [(target, why)] for the disputes posted."""
        info = self.ledger.round(e)
        if info["version"] < 3 or P.version_for(e + 1, self.ledger.p) < 3:
            return []
        out = []
        mine = self.commits.get(e)
        fair, bad = P.fair_on(e, self.ledger.p), {}          # bad: target -> the slice that didn't replay
        if self.appeal and not fair and mine in info["commits"] and mine not in info["passed"] and mine in info["assign"]:
            out.append((mine, "appeal"))
        winner = next((t for t in info["accepted"] if info["commits"][t]["fps"][-1] == info["canonical"]), None)
        others = [t for t in info["accepted"] if t not in (winner, mine)]
        rng = random.Random(f"{self.name}:{e}")
        targets = ([winner] if winner and winner != mine else []) + rng.sample(others, min(self.audit, len(others)))
        nslices = self.ledger.p["STEPS"] // self.ledger.p["SLICE"]
        for t in targets:
            if getattr(self.store, "out_of_time", lambda: False)():
                break                                        # the check window comes first: audit the rest never
            s = rng.choice(P.audit_slices(info["end_hash"], t, nslices))   # the slices nodes fetch for audits
            c = info["commits"][t]
            start_fp = c.get("base", info["base"]) if s == 0 else c["fps"][s - 1]
            try:
                self.model(start_fp)                         # not shared (yet): skip it, don't dispute
            except (LookupError, AssertionError):
                continue
            ok, score, _ = self._check_one(e, info, t, s, True, score_it=False)
            if not ok and score != P.NO_FILE:                # a file that is only late proves nothing: no dispute, no bond
                out.append((t, "fake"))
                bad[t] = s
        if out:
            now = self.ledger.round(e + 1)
            taken = {(c["target"], c["slice"]) for c in now["claims"]} if fair else now["disputes"]   # only the first counts
            for t, _ in out:
                if t not in self.disputes and ((t, bad[t]) if fair else t) not in taken:
                    self.dispute(e, t, bad[t] if fair else None)
        return out
