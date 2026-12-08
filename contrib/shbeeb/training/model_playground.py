#!/usr/bin/env python3
"""Model playground: try the chain's shared model in a browser, on this computer only.

    python3 model_playground.py            then open http://127.0.0.1:8765

Reads the current shared model from your own node (shbeeb-cli), so it shows exactly what the network has
trained so far. Type some text and the model continues it, one byte at a time. Nothing leaves this computer.

    --port 8765         page port (listens on 127.0.0.1 only)
    --cli PATH          shbeeb-cli to ask (default ~/shbeeb-node/bin/shbeeb-cli, or shbeeb-cli on PATH)
    --cli-arg ARG       extra argument for shbeeb-cli, e.g. --cli-arg=-testnet4 (repeatable)
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ptrain      # noqa: E402
import protocol    # noqa: E402

CLI = []
LOCK = threading.RLock()
MODELS = {}        # fingerprint -> ptrain.Model
HELD = {}          # phase -> held-out bytes
PARTS = {}         # merge id -> the checkpoints it averages (from gettraininginfo)


def rpc(method, *params):
    out = subprocess.run(CLI + [method] + [str(p) for p in params], capture_output=True, text=True, timeout=60)
    if out.returncode:
        raise RuntimeError((out.stderr or out.stdout).strip() or f"{method} failed")
    s = out.stdout.strip()
    try:
        return json.loads(s)
    except ValueError:
        return s


def model(fp):
    with LOCK:
        if fp not in MODELS:
            m = protocol.init_model(fp)
            if m is None and fp in PARTS:          # the network's merged model: average the parts ourselves
                m = ptrain.merge((model(x) for x in PARTS[fp]), len(PARTS[fp]))
            if m is None:
                info = rpc("gettrainingfile", fp)
                if not info.get("have"):
                    raise LookupError("your node doesn't have this model file yet")
                data = open(info["path"], "rb").read()
                if len(data) < 64 * 36 and len(data) % 36 == 0:   # a big model's piece index: join its pieces
                    paths = [rpc("gettrainingfile", h) for h, _ in ptrain.parse_index(data)]
                    if not all(p.get("have") for p in paths):
                        raise LookupError("your node doesn't have all of this model's pieces yet")
                    data = b"".join(open(p["path"], "rb").read() for p in paths)
                m = ptrain.from_bytes(data)
                assert m.fingerprint() == fp, "model file doesn't match its fingerprint"
            MODELS[fp] = m
        return MODELS[fp]


def logits(m, ctx_bytes):
    """Next-byte logits (natural-log units) for one context, the same integer maths the network trains with."""
    a = ptrain.ARCHS[m.arch]
    n = a["CTX"]
    ctx = (b" " * n + ctx_bytes)[-n:]
    x = m.w("E")[np.frombuffer(ctx, dtype=np.uint8)].reshape(1, n * a["EMB"])
    for i, sf in enumerate(a["SF"]):
        x = np.clip(ptrain.rshift(ptrain.mm(ptrain.CPU(), x, m.w(f"W{i + 1}")), sf), 0, 127)
    z = ptrain.rshift(ptrain.mm(ptrain.CPU(), x, m.w(f"W{len(a['HID']) + 1}")), a["S2"])[0]
    return z.astype(np.float64) / 8 * np.log(2)        # z is in units of 1/8 bit


def show(b):
    return {10: "⏎", 9: "⇥", 32: "␣"}.get(b, bytes([b]).decode("latin-1") if 32 < b < 127 else f"\\x{b:02x}")


def generate_tokens(m, prompt, n, temp, seed):
    """Word-token models: sample whole tokens with the network's exact integer forward pass."""
    rng = np.random.default_rng(seed)
    toks = list(ptrain.encode(prompt.encode("utf-8"))) or [10]
    pieces = ptrain.tokenizer(ptrain.ARCHS[m.arch]["TOK"])[0]
    out, first = [], None
    for i in range(n):
        p = ptrain.tf_next(m, ptrain.CPU(), toks + out).astype(np.float64)
        z = np.log2(np.maximum(p, 1e-9) / p.sum())
        pr = p / p.sum()
        if i == 0:
            first = [{"byte": pieces[int(t)].decode("utf-8", "replace").replace("\n", "⏎").replace(" ", "␣"),
                      "p": round(float(pr[t]) * 100, 1)} for t in np.argsort(-pr)[:8]]
        if temp <= 0:
            t = int(np.argmax(pr))
        else:
            q = np.exp2((z - z.max()) / temp)
            t = int(rng.choice(len(q), p=q / q.sum()))
        out.append(t)
    ctx = ptrain.ARCHS[m.arch]["CTX"]
    sees = ptrain.decode(toks[-ctx:])
    return {"text": ptrain.decode(out).decode("utf-8", errors="replace"), "next": first,
            "sees": "".join(show(b) for b in sees[-200:]), "ctx": ctx, "arch": m.arch}


def generate(fp, prompt, n, temp, seed):
    m = model(fp)
    if ptrain.ARCHS[m.arch].get("KIND") == "tf":
        return generate_tokens(m, prompt, max(1, n // 3), temp, seed)
    rng = np.random.default_rng(seed)
    text = prompt.encode("utf-8")
    out = bytearray()
    first = None
    for i in range(n):
        z = logits(m, text + bytes(out))
        p = np.exp(z - z.max())
        p /= p.sum()
        if i == 0:
            top = np.argsort(-p)[:8]
            first = [{"byte": show(int(b)), "p": round(float(p[b]) * 100, 1)} for b in top]
        if temp <= 0:
            b = int(np.argmax(z))
        else:
            q = np.exp((z - z.max()) / temp)
            b = int(rng.choice(256, p=q / q.sum()))
        out.append(b)
    ctx = ptrain.ARCHS[m.arch]["CTX"]
    sees = (b" " * ctx + text)[-ctx:]
    return {"text": bytes(out).decode("utf-8", errors="replace"), "next": first,
            "sees": "".join(show(b) for b in sees), "ctx": ctx, "arch": m.arch}


def bits_per_byte(fp, phase):
    """Average surprise on text the model never trains on (lower is better; 8 = knows nothing)."""
    m = model(fp)
    if phase not in HELD:
        HELD[phase] = ptrain.phase_data(phase)[1]
    if ptrain.ARCHS[m.arch].get("KIND") == "tf":         # word tokens: bits per token / bytes per token
        a = ptrain.ARCHS[m.arch]
        held = HELD[phase]
        npos = a["B"] * a["CTX"]
        tok, tgt = ptrain.tf_batch(held, "playground", 0, a)
        nbytes = len(ptrain.decode(tgt.reshape(-1)))
        p = ptrain._masked_softmax(ptrain.tf_forward(m, ptrain.CPU(), tok), None)[np.arange(npos), tgt.reshape(-1)]
        return round(float(np.sum(-np.log2(np.maximum(p, 1) / (1 << 15)))) / nbytes, 3)
    held, ctx = HELD[phase], ptrain.ARCHS[m.arch]["CTX"]
    total, count = 0.0, 0
    for n in range(4):
        c, t = ptrain.batch(held, "playground", n, ctx)
        p = ptrain._softmax(ptrain._forward(m, ptrain.CPU(), c)[1])[np.arange(ptrain.BATCH), t]
        total += float(np.sum(-np.log2(np.maximum(p, 1) / (1 << 15))))
        count += len(t)
    return round(total / count, 3)


def info():
    cur = rpc("gettraininginfo")
    if cur.get("base_merged_from"):
        PARTS[cur["base_model"]] = cur["base_merged_from"]
    e, phase = cur["epoch"], cur["schedule"]["phase"]
    arch = protocol.model_of(phase) if hasattr(protocol, "model_of") else None
    rows, seen = [], set()
    for k in range(e, -1, -1):                     # newest first: the model each round trained from
        r = cur if k == e else rpc("gettraininginfo", k)
        fp = r["base_model"]
        if r.get("base_merged_from"):
            PARTS[fp] = r["base_merged_from"]
        if fp in seen:
            continue
        seen.add(fp)
        fresh = protocol.init_model(fp) is not None
        have = fresh or (all(rpc("gettrainingfile", x).get("have", False) for x in PARTS[fp]) if fp in PARTS
                         else rpc("gettrainingfile", fp).get("have", False))
        rows.append({"fp": fp, "round": k, "fresh": fresh, "have": have, "merged": len(PARTS.get(fp, []))})
    out = {"epoch": e, "phase": cur["schedule"]["name"], "scored_rounds": cur["schedule"]["scored_rounds"],
           "models": [r for r in rows if r["have"]], "latest": cur["base_model"], "arch": arch}
    for r in out["models"][:1] + [r for r in out["models"] if r["fresh"]][:1]:
        r["bpb"] = bits_per_byte(r["fp"], phase)
    return out


PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>Shbeeb model playground</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{color-scheme:light dark;--bg:#fff;--fg:#1b1b1b;--mut:#6b6b6b;--line:#e3e3e3;--box:#f6f6f6;--acc:#2f6fdf;--onacc:#fff}
@media(prefers-color-scheme:dark){:root{--bg:#161616;--fg:#ececec;--mut:#9a9a9a;--line:#2e2e2e;--box:#1f1f1f;--acc:#7aa7ff;--onacc:#0b1a33}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,sans-serif}
main{max-width:760px;margin:0 auto;padding:24px 16px}h1{font-size:20px;margin:0 0 4px}
.mut{color:var(--mut);font-size:13px}.row{display:flex;gap:12px;flex-wrap:wrap;align-items:end;margin:12px 0}
label{font-size:13px;color:var(--mut);display:flex;flex-direction:column;gap:4px}
textarea,select,input,button{font:inherit;color:inherit;background:var(--box);border:1px solid var(--line);border-radius:8px;padding:8px 10px}
textarea{width:100%;min-height:90px;resize:vertical;font-family:ui-monospace,Menlo,monospace}
button{background:var(--acc);color:var(--onacc);border:0;cursor:pointer;padding:9px 18px}button:disabled{opacity:.5}
.out{white-space:pre-wrap;font-family:ui-monospace,Menlo,monospace;background:var(--box);border:1px solid var(--line);border-radius:8px;padding:12px;min-height:80px;word-break:break-word}
.out b{font-weight:400;color:var(--mut)}.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:8px;margin:14px 0}
.stat{border:1px solid var(--line);border-radius:8px;padding:8px 10px}.stat div:first-child{font-size:12px;color:var(--mut)}.stat div:last-child{font-size:17px}
.bars{display:grid;grid-template-columns:auto 1fr auto;gap:4px 8px;align-items:center;font-size:13px;margin-top:8px}
.bar{height:8px;border-radius:4px;background:var(--acc)}code{font-family:ui-monospace,Menlo,monospace}
</style></head><body><main>
<h1>Shbeeb model playground</h1>
<div class="mut">The model the network has trained so far, loaded from your own node. It only predicts the next byte from the last few bytes, so expect word-ish noise early on, not answers.</div>
<div class="stats" id="stats"><div class="stat"><div>Loading</div><div>…</div></div></div>
<div class="row">
<label>Model<select id="fp"></select></label>
<label>Length<input id="n" type="number" value="300" min="1" max="2000" style="width:90px"></label>
<label>Randomness<input id="temp" type="number" value="0.8" min="0" max="3" step="0.1" style="width:90px"></label>
</div>
<textarea id="prompt">The block chain is </textarea>
<div class="row"><button id="go">Continue the text</button><span class="mut" id="msg"></span></div>
<div class="out" id="out"></div>
<div class="mut" style="margin-top:6px">Surprise = how many bits it needs per letter of text it never trained on. Blind guessing is 8.</div>
<div id="next"></div>
<script src="/app.js"></script></main></body></html>"""

APP = """const $=id=>document.getElementById(id);
function esc(s){return s.replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]))}
async function load(){
  const r=await fetch('/api/info');const d=await r.json();
  if(d.error){$('stats').innerHTML='<div class="stat"><div>Node</div><div>'+esc(d.error)+'</div></div>';return}
  const cur=d.models[0],fresh=d.models.find(m=>m.fresh);
  const s=[['Stage',d.phase],['Round now',d.epoch],['Scored rounds',d.scored_rounds],
    ['Surprise now (lower is better)',cur&&cur.bpb!=null?cur.bpb+' bits/byte':'-'],['Untrained model',fresh&&fresh.bpb!=null?fresh.bpb+' bits/byte':'-']];
  $('stats').innerHTML=s.map(x=>'<div class="stat"><div>'+x[0]+'</div><div>'+esc(String(x[1]))+'</div></div>').join('');
  $('fp').innerHTML=d.models.map((m,i)=>'<option value="'+m.fp+'">'+(m.fresh?'Untrained (start)':'Round '+m.round+(i==0?' (latest)':'')+(m.merged?' · average of '+m.merged:''))+' · '+m.fp.slice(0,10)+'</option>').join('');
}
$('go').onclick=async()=>{
  $('go').disabled=true;$('msg').textContent='thinking…';
  try{
    const r=await fetch('/api/generate',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({fp:$('fp').value,prompt:$('prompt').value,n:+$('n').value,temp:+$('temp').value})});
    const d=await r.json();if(d.error)throw new Error(d.error);
    $('out').innerHTML='<b>'+esc($('prompt').value)+'</b>'+esc(d.text);
    $('msg').textContent=d.arch+' looks at the last '+d.ctx+' bytes: "'+d.sees+'"';
    $('next').innerHTML='<div class="mut" style="margin-top:14px">What it expected right after your text</div><div class="bars">'+
      d.next.map(x=>'<code>'+esc(x.byte)+'</code><div class="bar" style="width:'+Math.max(2,x.p)+'%"></div><span>'+x.p+'%</span>').join('')+'</div>';
  }catch(e){$('msg').textContent=e.message}
  $('go').disabled=false;
};
load();"""


class Handler(BaseHTTPRequestHandler):
    def send(self, code, body, ctype):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def json(self, obj, code=200):
        self.send(code, json.dumps(obj), "application/json")

    def do_GET(self):
        if self.path == "/":
            self.send(200, PAGE, "text/html; charset=utf-8")
        elif self.path == "/app.js":
            self.send(200, APP, "text/javascript")
        elif self.path == "/api/info":
            try:
                self.json(info())
            except Exception as e:
                self.json({"error": f"can't read the node: {e}"})
        else:
            self.send(404, "not found", "text/plain")

    def do_POST(self):
        if self.path != "/api/generate":
            return self.send(404, "not found", "text/plain")
        try:
            req = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 100_000)))
            fp = str(req["fp"])
            if len(fp) != 64 or any(c not in "0123456789abcdef" for c in fp):
                raise ValueError("bad model id")
            n = max(1, min(2000, int(req.get("n", 300))))
            temp = max(0.0, min(3.0, float(req.get("temp", 0.8))))
            self.json(generate(fp, str(req.get("prompt", ""))[:5000], n, temp, None))
        except Exception as e:
            self.json({"error": str(e)})

    def log_message(self, *a):
        pass


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--cli", default=None)
    ap.add_argument("--cli-arg", action="append", default=[])
    a = ap.parse_args()
    cli = a.cli or next((p for p in [os.path.expanduser("~/shbeeb-node/bin/shbeeb-cli"),
                                     shutil.which("shbeeb-cli")] if p and os.path.exists(p)), None)
    if not cli:
        raise SystemExit("can't find shbeeb-cli; pass --cli /path/to/shbeeb-cli")
    CLI.extend([cli] + a.cli_arg)
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    print(f"model playground: http://127.0.0.1:{a.port}  (Ctrl+C to stop)", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
