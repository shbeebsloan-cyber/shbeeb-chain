"""A proof-of-training participant: trains, shares checkpoints, checks other trainers, posts on chain.

No servers: checkpoints and training text are files named by their SHA256 (a checkpoint's is its fingerprint) that
the trainer's own node shares with its peers (importtrainingfile). Every node fetches the files the chain points to
from peers by itself; a trainer just asks its node where a file is (gettrainingfile) and waits until it's there.
"""
import os
import time

import protocol as P
import ptrain

P2P_URL = "p2p"     # the commit's url field: checkpoints travel between nodes, not from a web address


class Store:
    """Checkpoints through the local node's shared training files."""

    def __init__(self, folder, rpc, wait=900):
        self.dir, self.rpc, self.wait = folder, rpc, wait
        os.makedirs(folder, exist_ok=True)
        self.url = P2P_URL

    def put(self, model, publish=True):
        fp = model.fingerprint()
        path = os.path.join(self.dir, fp + ".bin")
        tmp = path + ".part"
        with open(tmp, "wb") as f:
            f.write(ptrain.to_bytes(model))
        os.replace(tmp, path)
        got = self.rpc("importtrainingfile", os.path.abspath(path))["hash"]
        assert got == fp, (got, fp)
        os.remove(path)                   # the node keeps the copy
        return fp

    def file(self, sha, what="file"):
        """Local path of a shared file, waiting for the node to fetch it from peers."""
        t0 = time.time()
        while True:
            info = self.rpc("gettrainingfile", sha)
            if info["have"]:
                return info["path"]
            if time.time() - t0 > self.wait:
                raise LookupError(f"{what} {sha[:12]} not available from any peer yet")
            time.sleep(3)

    def get(self, fp, urls=()):
        """Model with fingerprint fp (the node fetches it from peers if the chain points to it); verified."""
        m = ptrain.from_bytes(open(self.file(fp, "checkpoint"), "rb").read())
        assert m.fingerprint() == fp
        return m


class Participant:
    """cheat=True skips half of every slice. check_mode (tests only): "honest", "fail_all" (griefs without
    replaying) or "forge_pass" (passes everything without replaying, with made-up reveals)."""

    def __init__(self, name, rpc, store, backend=None, cheat=False, check_mode="honest"):
        self.name, self.rpc, self.store, self.cheat, self.check_mode = name, rpc, store, cheat, check_mode
        self.backend = backend or ptrain.CPU()
        self.ledger = P.Ledger(rpc)
        self._data = {}
        self.commits = {}            # epoch -> our commit txid

    def data(self, phase):
        """(train, held-out, extra lr shift) for a schedule phase; loaded once."""
        if phase not in self._data:
            name = ptrain.PHASES[phase][0]
            self._data[phase] = ptrain.phase_data(phase, self.store.file(ptrain.CORPORA[name][1], "training text"))
        return self._data[phase]

    def _send(self, inputs, outputs, change_pos):
        raw = self.rpc("createrawtransaction", inputs, outputs)
        funded = self.rpc("fundrawtransaction", raw, {"add_inputs": True, "changePosition": change_pos, "fee_rate": 2,
                                                      "lockUnspents": False})
        signed = self.rpc("signrawtransactionwithwallet", funded["hex"])
        assert signed["complete"], signed
        return self.rpc("sendrawtransaction", signed["hex"])

    def _replay(self, start_model, seed, s, v2, phase=0):
        """Replay slice s: returns (fingerprint one step before its end (v2) or None, final fingerprint)."""
        sl = self.ledger.p["SLICE"]
        data, _, lr = self.data(phase)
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
        if phase >= P.COMPLETE:
            return None
        v2 = P.version_for(e, p) == 2
        base_fp = self.ledger.model_for(e)
        model = self.store.get(base_fp) if base_fp != self.ledger.genesis_fp() else ptrain.Model(P.GENESIS_MODEL_SEED)
        self.store.put(model)
        ticket_addr = self.rpc("getnewaddress", f"shbeeb-training-{e}")
        script = self.rpc("getaddressinfo", ticket_addr)["scriptPubKey"]
        seed = f"{self.ledger.epoch_seed(e)}:{script}"
        fps, wits = [], []
        for s in range(p["STEPS"] // p["SLICE"]):
            if self.cheat:                                  # skips half of every slice
                data, _, lr = self.data(phase)
                ptrain.train(model, self.backend, data, seed, s * p["SLICE"], p["SLICE"] // 2, lr_extra=lr)
                reveal = model.fingerprint()
            else:
                reveal, _ = self._replay(model, seed, s, True, phase)
            fps.append(self.store.put(model))
            wits.append(P.witness(reveal))                  # the reveal itself is never published
        payload = P.encode_commit(e, base_fp, fps, self.store.url, wits if v2 else None)
        txid = self._send([], [{"data": payload.hex()}, {ticket_addr: P.MIN_TICKET / P.COIN}], 2)
        # keep the ticket for our verdict: the wallet must not spend it on anything else
        self.rpc("lockunspent", False, [{"txid": txid, "vout": 1}], True)
        self.commits[e] = txid
        return txid

    def _check_one(self, e, info, target, s, v2):
        """(ok, score, reveal) for one job."""
        c = info["commits"][target]
        if self.check_mode == "fail_all":
            return False, 0, None
        if self.check_mode == "forge_pass":
            return True, 1, os.urandom(32).hex()
        start_fp = info["base"] if s == 0 else c["fps"][s - 1]
        try:
            model = self.store.get(start_fp)
        except LookupError:
            return False, 0, None                           # checkpoints withheld: fail
        reveal, end = self._replay(model, f"{self.ledger.epoch_seed(e)}:{c['script']}", s, v2, info["phase"])
        ok = end == c["fps"][s] and (not v2 or P.witness(reveal) == c["wits"][s])
        score = 0
        if ok:
            final = self.store.get(c["fps"][-1])
            score = ptrain.score(final, self.backend, self.data(info["phase"])[1], f"{info['mid_hash']}:heldout",
                                 self.ledger.p["HELDOUT"])
        return ok, score, reveal if ok else None

    def check(self, e):
        """Do our assigned checks for round e (call during its check window). Returns [(target, slice, ok, score)]."""
        mine = self.commits.get(e)
        info = self.ledger.round(e)
        jobs = [(t, s) for t, js in info["assign"].items() for c, s in js if c == mine]
        if not jobs:
            return []
        v2 = info["version"] == 2
        done = [(t, s) + self._check_one(e, info, t, s, v2) for t, s in jobs]
        if v2:
            payload = P.encode_verdicts(e, [(t, s, ok, score, rv) for t, s, ok, score, rv in done])
        else:
            t, s, ok, score, _ = done[0]
            payload = P.encode_verdict(e, t, s, ok, score)
        self.rpc("lockunspent", True, [{"txid": mine, "vout": 1}], True)
        self._send([{"txid": mine, "vout": 1}], [{"data": payload.hex()}], 1)
        return [(t, s, ok, score) for t, s, ok, score, _ in done]
