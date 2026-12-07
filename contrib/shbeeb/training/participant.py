"""A proof-of-training participant: trains, shares checkpoints, checks another trainer, posts on chain.

Checkpoints are content-addressed by fingerprint and served over plain HTTP; whoever downloads one checks the
fingerprint, so any copy from anyone is as good as the original (peer-to-peer friendly).
"""
import http.server
import os
import threading
import urllib.request

import protocol as P
import ptrain


class Store:
    """Checkpoints on disk, optionally served on a local port and copied to public mirrors (e.g. the seed node)."""

    def __init__(self, folder, port=None, host="127.0.0.1", mirrors=()):
        self.dir = folder
        os.makedirs(folder, exist_ok=True)
        self.mirrors = [m.rstrip("/") for m in mirrors]
        self.url = self.mirrors[0] if self.mirrors else f"http://{host}:{port}"
        if port is None:
            return
        store = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                name = self.path.strip("/")
                path = os.path.join(store.dir, name)
                if len(name) != 68 or not name.endswith(".npz") or not os.path.isfile(path):
                    self.send_error(404)
                    return
                body = open(path, "rb").read()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", port), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def path(self, fp):
        return os.path.join(self.dir, fp + ".npz")

    def put(self, model, publish=False):
        fp = model.fingerprint()
        if not os.path.exists(self.path(fp)):
            ptrain.save(model, self.path(fp))
        if publish:
            body = open(self.path(fp), "rb").read()
            for m in self.mirrors:
                req = urllib.request.Request(f"{m}/{fp}.npz", data=body, method="POST",
                                             headers={"Content-Type": "application/octet-stream"})
                urllib.request.urlopen(req, timeout=60).read()
        return fp

    def get(self, fp, urls=()):
        """Model with fingerprint fp, from disk or any URL; verified."""
        if not os.path.exists(self.path(fp)):
            for url in list(urls) + self.mirrors:
                try:
                    data = urllib.request.urlopen(f"{url}/{fp}.npz", timeout=30).read()
                except OSError:
                    continue
                tmp = self.path(fp) + ".part"
                open(tmp, "wb").write(data)
                try:
                    ok = ptrain.load(tmp).fingerprint() == fp
                except Exception:
                    ok = False
                if ok:
                    os.replace(tmp, self.path(fp))
                    break
                os.remove(tmp)
            else:
                raise LookupError(f"checkpoint {fp[:12]} not available")
        m = ptrain.load(self.path(fp))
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
            self._data[phase] = ptrain.phase_data(phase)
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
        if e > 0:   # the shared model came from one of last round's commits; any of their copies will do
            peers_urls = list(peers_urls) + [c["url"] for c in self.ledger.round(e - 1)["commits"].values()]
        model = self.store.get(base_fp, peers_urls) if base_fp != self.ledger.genesis_fp() else ptrain.Model(P.GENESIS_MODEL_SEED)
        self.store.put(model, publish=True)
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
            fps.append(self.store.put(model, publish=True))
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
            model = self.store.get(start_fp, [c["url"]])
        except LookupError:
            return False, 0, None                           # checkpoints withheld: fail
        reveal, end = self._replay(model, f"{self.ledger.epoch_seed(e)}:{c['script']}", s, v2, info["phase"])
        ok = end == c["fps"][s] and (not v2 or P.witness(reveal) == c["wits"][s])
        score = 0
        if ok:
            final = self.store.get(c["fps"][-1], [c["url"]])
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
