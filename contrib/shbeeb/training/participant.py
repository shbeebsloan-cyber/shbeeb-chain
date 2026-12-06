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
    def __init__(self, folder, port, host="127.0.0.1"):
        self.dir = folder
        os.makedirs(folder, exist_ok=True)
        self.url = f"http://{host}:{port}"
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

    def put(self, model):
        fp = model.fingerprint()
        if not os.path.exists(self.path(fp)):
            ptrain.save(model, self.path(fp))
        return fp

    def get(self, fp, urls=()):
        """Model with fingerprint fp, from disk or any URL; verified."""
        if not os.path.exists(self.path(fp)):
            for url in urls:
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
    def __init__(self, name, rpc, store, backend=None, cheat=False):
        self.name, self.rpc, self.store, self.cheat = name, rpc, store, cheat
        self.backend = backend or ptrain.CPU()
        self.ledger = P.Ledger(rpc)
        self.train_data, self.held_data = ptrain.split_corpus(ptrain.load_corpus())
        self.commits = {}            # epoch -> our commit txid

    def _send(self, inputs, outputs, change_pos):
        raw = self.rpc("createrawtransaction", inputs, outputs)
        funded = self.rpc("fundrawtransaction", raw, {"add_inputs": True, "changePosition": change_pos})
        signed = self.rpc("signrawtransactionwithwallet", funded["hex"])
        assert signed["complete"], signed
        return self.rpc("sendrawtransaction", signed["hex"])

    def train_and_commit(self, e, peers_urls=()):
        p = self.ledger.p
        base_fp = self.ledger.model_for(e)
        model = self.store.get(base_fp, peers_urls) if base_fp != self.ledger.genesis_fp() else ptrain.Model(P.GENESIS_MODEL_SEED)
        self.store.put(model)
        ticket_addr = self.rpc("getnewaddress", f"shbeeb-training-{e}")
        script = self.rpc("getaddressinfo", ticket_addr)["scriptPubKey"]
        seed = f"{self.ledger.epoch_seed(e)}:{script}"
        fps = []
        for s in range(p["STEPS"] // p["SLICE"]):
            steps = p["SLICE"] // 2 if self.cheat else p["SLICE"]    # the cheater skips half of every slice
            ptrain.train(model, self.backend, self.train_data, seed, s * p["SLICE"], steps)
            fps.append(self.store.put(model))
        payload = P.encode_commit(e, base_fp, fps, self.store.url)
        txid = self._send([], [{"data": payload.hex()}, {ticket_addr: P.MIN_TICKET / P.COIN}], 2)
        self.commits[e] = txid
        return txid

    def check(self, e):
        """Do our assigned check for round e (call during its check window). Returns (target, ok, score) or None."""
        mine = self.commits.get(e)
        info = self.ledger.round(e)
        job = [(t, s) for t, (c, s) in info["assign"].items() if c == mine]
        if not job:
            return None
        target, s = job[0]
        c = info["commits"][target]
        p = self.ledger.p
        start_fp = info["base"] if s == 0 else c["fps"][s - 1]
        model = self.store.get(start_fp, [c["url"]])
        seed = f"{self.ledger.epoch_seed(e)}:{c['script']}"
        ptrain.train(model, self.backend, self.train_data, seed, s * p["SLICE"], p["SLICE"])
        ok = model.fingerprint() == c["fps"][s]
        score = 0
        if ok:
            final = self.store.get(c["fps"][-1], [c["url"]])
            score = ptrain.score(final, self.backend, self.held_data, f"{info['mid_hash']}:heldout", p["HELDOUT"])
        payload = P.encode_verdict(e, target, s, ok, score)
        self._send([{"txid": mine, "vout": 1}], [{"data": payload.hex()}], 1)
        return target, ok, score
