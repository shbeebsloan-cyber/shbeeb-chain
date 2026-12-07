#!/usr/bin/env python3
"""One public port for both Shbeeb nodes and web browsers.

Peers start a connection by sending the 4-byte network ID; browsers send "GET ". The first bytes decide:
node traffic is piped to the local node unchanged, anything else gets a small read-only status page and
the installer downloads. Standard library only.

  shbeeb-front.py --listen 0.0.0.0:8090 --datadir ~/.shbeeb --downloads ~/shbeeb-downloads
"""
import argparse
import ast
import asyncio
import base64
import hashlib
import html
import io
import json
import os
import re
import time
import urllib.request
import zipfile

NETWORKS = {  # network ID bytes -> (name, local P2P port, RPC port, data subfolder)
    bytes.fromhex("d3c8c2b1"): ("main", 9733, 9732, ""),  # listed first on the status page
    bytes.fromhex("d3c8c2f4"): ("test", 19733, 19732, "testnet4"),
}
MAX_CLIENTS = 300
HTTP_LIMIT = 8192
# Proof-of-training checkpoints (contrib/shbeeb/training): content-addressed by fingerprint, so a copy here is as
# good as the trainer's own. Uploads are checked, capped, rate-limited and pruned.
CKPT_SHAPES = {"E": (256, 64), "W1": (512, 512), "W2": (512, 256)}
CKPT_MAX_BYTES = 4 << 20
CKPT_STORE_CAP = 3 << 30
CKPT_KEEP_SECONDS = 24 * 3600
UPLOADS_PER_HOUR = 600
uploads = {}         # ip -> [timestamps]
stats = {}           # network name -> latest numbers
active = 0


def rpc(net, method, *params):
    _, _, port, sub = net
    cookie = open(os.path.join(ARGS.datadir, sub, ".cookie")).read().strip()
    req = urllib.request.Request(f"http://127.0.0.1:{port}/", data=json.dumps(
        {"jsonrpc": "1.0", "id": 0, "method": method, "params": list(params)}).encode(),
        headers={"Authorization": "Basic " + base64.b64encode(cookie.encode()).decode()})
    return json.load(urllib.request.urlopen(req, timeout=5))["result"]


def refresh():
    for net in NETWORKS.values():
        try:
            info = rpc(net, "getblockchaininfo")
            tip = rpc(net, "getblockheader", info["bestblockhash"])
            stats[net[0]] = {
                "height": info["blocks"], "tip": info["bestblockhash"], "tip_time": tip["time"],
                "difficulty": info["difficulty"], "peers": rpc(net, "getconnectioncount"),
                "guesses_per_s": rpc(net, "getnetworkhashps", 120), "updated": int(time.time()),
            }
            try:
                t = rpc(net, "gettraininginfo")
                stats[net[0]]["training"] = {"round": t["epoch"], "first_height": t["first_height"],
                                             "length": t["length"], "commits": len(t["commits"]),
                                             "accepted": len(t["accepted"]), "model": t["base_model"]}
            except Exception:
                pass
        except Exception:
            stats.pop(net[0], None)


async def refresher():
    while True:
        await asyncio.to_thread(refresh)
        await asyncio.sleep(20)


def ckpt_fingerprint(blob):
    """Fingerprint of a checkpoint .npz (same as ptrain.Model.fingerprint), using only the standard library."""
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        if sorted(z.namelist()) != sorted(k + ".npy" for k in CKPT_SHAPES):
            raise ValueError("unexpected arrays")
        h = hashlib.sha256()
        for k in sorted(CKPT_SHAPES):
            raw = z.read(k + ".npy")
            if raw[:6] != b"\x93NUMPY" or raw[6] not in (1, 2):
                raise ValueError("not an npy array")
            hl, off = (int.from_bytes(raw[8:10], "little"), 10) if raw[6] == 1 else (int.from_bytes(raw[8:12], "little"), 12)
            head = ast.literal_eval(raw[off:off + hl].decode("latin-1"))
            shape = CKPT_SHAPES[k]
            data = raw[off + hl:]
            if head != {"descr": "<i4", "fortran_order": False, "shape": shape} or len(data) != shape[0] * shape[1] * 4:
                raise ValueError("wrong array layout")
            h.update(k.encode())
            h.update(data)
        return h.hexdigest()


def prune_ckpts():
    files = sorted((os.path.getmtime(p), os.path.getsize(p), p) for p in
                   (os.path.join(ARGS.checkpoints, f) for f in os.listdir(ARGS.checkpoints)) if p.endswith(".npz"))
    total, now = sum(f[1] for f in files), time.time()
    for mtime, size, p in files:
        if now - mtime > CKPT_KEEP_SECONDS or total > CKPT_STORE_CAP:
            os.remove(p)
            total -= size


def ago(t):
    s = max(0, int(time.time() - t))
    return f"{s} s" if s < 120 else f"{s // 60} min" if s < 7200 else f"{s // 3600} h"


def downloads():
    try:
        return sorted(f for f in os.listdir(ARGS.downloads) if re.fullmatch(r"[\w.\-]+\.zip", f))
    except OSError:
        return []


COIN_SVG = """<svg class=mark viewBox="0 0 64 64" aria-hidden=true><circle cx=32 cy=32 r=30 fill=none
stroke=currentColor stroke-width=2.5 /><circle cx=32 cy=32 r=24.5 fill=none stroke=currentColor stroke-width=1 />
<g fill=currentColor>{cells}</g></svg>"""
# A 4x4 matrix of cells, half filled: ShbeebHash is a matrix multiply.
COIN_CELLS = "".join(f'<rect x="{19 + 7 * c}" y="{19 + 7 * r}" width=5 height=5 rx=1 '
                     f'{"" if (r * 5 + c * 3) % 4 < 2 else "fill-opacity=.22"} />'
                     for r in range(4) for c in range(4))
DOWNLOAD_NAMES = [("macos", "macOS", "Apple silicon"), ("windows", "Windows", "10 and 11, x64"),
                  ("linux", "Linux", "x86-64, systemd")]


def fmt_speed(g):
    for unit, n in (("G", 1e9), ("M", 1e6), ("k", 1e3)):
        if g >= n:
            return f"{g / n:.1f}{unit}"
    return f"{g:.0f}"


def download_links():
    """One package per system, in DOWNLOAD_NAMES order; main-network builds win over test-network ones."""
    files = sorted(downloads(), key=lambda f: "mainnet" not in f)
    out = []
    for key, name, sub in DOWNLOAD_NAMES:
        f = next((f for f in files if key in f), None)
        if f:
            size = os.path.getsize(os.path.join(ARGS.downloads, f)) / 1e6
            out.append(f'<a class=dl href="/downloads/{html.escape(f)}"><b>{name}</b>'
                       f'<span>{sub} &middot; {size:.1f} MB</span></a>')
    return "".join(out)


def network_block(name, s):
    t = s.get("training")
    train = ""
    if t:
        into = s["height"] - t["first_height"] + 1
        phase = "trainers committing" if into <= t["length"] // 2 else "checkers verifying"
        train = (f"<tr><th>Training round</th><td>{t['round']:,} &middot; block {min(into, t['length'])} of "
                 f"{t['length']}, {phase}</td></tr>"
                 f"<tr><th>Commits this round</th><td>{t['commits']}</td></tr>"
                 f"<tr><th>Current model</th><td class=mono>{t['model'][:16]}&hellip;</td></tr>")
    return (f"<table class=net><caption>{'Main network' if name == 'main' else 'Test network'}</caption>"
            f"<tr><th>Height</th><td>{s['height']:,}</td></tr>"
            f"<tr><th>Last block</th><td>{ago(s['tip_time'])} ago</td></tr>"
            f"<tr><th>Network speed</th><td>{fmt_speed(s['guesses_per_s'])} guesses/s</td></tr>"
            f"<tr><th>Difficulty</th><td>{s['difficulty']:.6g}</td></tr>"
            f"<tr><th>Seed peers</th><td>{s['peers']}</td></tr>{train}"
            f"<tr><th>Tip</th><td class=mono>{html.escape(s['tip'])}</td></tr></table>")


def page():
    m = stats.get("main")
    if m:
        issued = m["height"] * 10   # 10 SHBC a block; the genesis output can't be spent
        hero = (f"<div class=figs>"
                f"<div><b>{m['height']:,}</b><span>blocks</span></div>"
                f"<div><b>{issued:,}</b><span>SHBC issued</span></div>"
                f"<div><b>{fmt_speed(m['guesses_per_s'])}</b><span>guesses / sec</span></div>"
                f"<div><b>{ago(m['tip_time'])}</b><span>since last block</span></div></div>")
    else:
        hero = "<p class=note>The node is starting up; live numbers appear in a moment.</p>"
    nets = "".join(network_block(n, s) for n, s in stats.items()) or "<p class=note>Starting up.</p>"
    links = download_links() or "<p class=note>Downloads are being rebuilt; check back shortly.</p>"
    return f"""<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>Shbeeb Coin (SHBC)</title>
<meta name=description content="Shbeeb Coin: a Bitcoin-style currency whose miners train an open AI model.">
<meta http-equiv=refresh content=60><style>
:root{{--paper:#f4f1ea;--ink:#16140f;--soft:#5f5a4f;--rule:#d9d3c4;--accent:#c2410c}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--paper);color:var(--ink);font:17px/1.6 "Iowan Old Style","Palatino Linotype",Palatino,Georgia,serif}}
.wrap{{max-width:980px;margin:0 auto;padding:0 28px}}
header{{border-bottom:1px solid var(--ink);padding:18px 0;font:600 13px/1 ui-sans-serif,system-ui,sans-serif;
  letter-spacing:.08em;text-transform:uppercase;display:flex;justify-content:space-between;align-items:center}}
header nav a{{margin-left:22px;color:var(--ink);text-decoration:none}} header nav a:hover{{color:var(--accent)}}
.brand{{display:flex;align-items:center;gap:10px}} .brand .mark{{width:26px;height:26px}}
.hero{{display:grid;grid-template-columns:1.35fr 1fr;gap:48px;align-items:center;padding:64px 0 44px}}
h1{{font-size:clamp(44px,7vw,82px);line-height:.95;margin:0 0 22px;font-weight:600;letter-spacing:-.02em}}
h1 em{{font-style:italic;color:var(--accent);font-weight:500}}
.lede{{font-size:21px;color:var(--soft);max-width:34em;margin:0}}
.hero .mark{{width:100%;max-width:300px;color:var(--ink);justify-self:center}}
.figs{{display:grid;grid-template-columns:repeat(4,1fr);border-top:1px solid var(--ink);border-bottom:1px solid var(--ink)}}
.figs div{{padding:18px 16px;border-left:1px solid var(--rule)}} .figs div:first-child{{border-left:0;padding-left:0}}
.figs b{{display:block;font:500 30px/1.1 ui-monospace,"SF Mono",Menlo,monospace;letter-spacing:-.02em}}
.figs span{{font:12px/1 ui-sans-serif,system-ui,sans-serif;color:var(--soft);text-transform:uppercase;letter-spacing:.07em}}
section{{padding:56px 0 8px}}
h2{{font-size:13px;font:600 13px/1 ui-sans-serif,system-ui,sans-serif;letter-spacing:.1em;text-transform:uppercase;
  color:var(--accent);margin:0 0 18px}}
h3{{font-size:30px;line-height:1.15;margin:0 0 16px;font-weight:600;letter-spacing:-.01em;max-width:22em}}
.cols{{display:grid;grid-template-columns:1fr 1fr;gap:40px}}
p{{margin:0 0 14px}}
dl.spec{{display:grid;grid-template-columns:auto 1fr;margin:0;border-top:1px solid var(--rule)}}
dl.spec dt,dl.spec dd{{padding:9px 0;border-bottom:1px solid var(--rule);margin:0}}
dl.spec dt{{color:var(--soft);padding-right:24px}} dl.spec dd{{font-family:ui-monospace,"SF Mono",Menlo,monospace;font-size:15px}}
ol.steps{{counter-reset:s;list-style:none;padding:0;margin:0;display:grid;grid-template-columns:repeat(3,1fr);gap:28px}}
ol.steps li{{counter-increment:s;border-top:2px solid var(--ink);padding-top:12px}}
ol.steps li:before{{content:counter(s);font:500 14px ui-monospace,monospace;color:var(--accent);display:block;margin-bottom:6px}}
.dls{{display:grid;grid-template-columns:repeat(3,1fr);gap:0;margin:28px 0 10px;border:1px solid var(--ink)}}
a.dl{{display:block;padding:18px 20px;color:var(--ink);text-decoration:none;border-left:1px solid var(--ink)}}
a.dl:first-child{{border-left:0}} a.dl:hover{{background:var(--ink);color:var(--paper)}}
a.dl b{{display:block;font-size:22px}} a.dl span{{font:13px ui-sans-serif,system-ui,sans-serif;opacity:.7}}
code,.mono{{font-family:ui-monospace,"SF Mono",Menlo,monospace;font-size:14px}}
code{{background:#e9e4d8;padding:2px 6px}}
.nets{{display:grid;grid-template-columns:1fr 1fr;gap:40px}}
table.net{{width:100%;border-collapse:collapse;font-size:15px}}
table.net caption{{text-align:left;font-weight:600;font-size:20px;padding-bottom:8px}}
table.net th{{text-align:left;font-weight:400;color:var(--soft);padding:7px 16px 7px 0;border-top:1px solid var(--rule);white-space:nowrap;vertical-align:top}}
table.net td{{padding:7px 0;border-top:1px solid var(--rule);word-break:break-all}}
.note{{color:var(--soft);font-style:italic}}
footer{{margin-top:72px;border-top:1px solid var(--ink);padding:22px 0 40px;font:13px/1.6 ui-sans-serif,system-ui,sans-serif;color:var(--soft)}}
a{{color:var(--accent)}}
@media (max-width:760px){{.hero,.cols,.nets{{grid-template-columns:1fr}} .hero .mark{{max-width:160px;justify-self:start;order:-1}}
  .figs{{grid-template-columns:1fr 1fr}} .figs div:nth-child(3){{border-left:0;padding-left:0}}
  ol.steps,.dls{{grid-template-columns:1fr}} a.dl{{border-left:0;border-top:1px solid var(--ink)}} a.dl:first-child{{border-top:0}}
  header nav{{display:none}}}}
</style></head><body>
<div class=wrap>
<header><span class=brand>{COIN_SVG.format(cells=COIN_CELLS)}Shbeeb Coin</span>
<nav><a href="#coin">The coin</a><a href="#training">Training</a><a href="#mine">Mine</a><a href="#network">Network</a></nav></header>

<div class=hero><div>
<h1>Mining that <em>teaches</em>.</h1>
<p class=lede>Shbeeb Coin (SHBC) is a Bitcoin-style currency mined on ordinary graphics cards. The work that
secures it is the same matrix math AI models run on, and part of every block reward goes to people who
train the network's shared model.</p></div>
{COIN_SVG.format(cells=COIN_CELLS)}</div>
{hero}

<section id=coin><h2>The coin</h2><div class=cols><div>
<h3>Bitcoin's rules, a graphics card's work.</h3>
<p>Shbeeb Chain is a fork of Bitcoin Core. Same 21 million cap, same halvings, same wallets and addresses
you'd expect. What changes is the proof of work: <b>ShbeebHash</b>, a large integer matrix multiply that
runs well on NVIDIA, AMD, Intel and Apple GPUs and gives ASICs nothing to grab onto.</p>
<p>Difficulty is retuned every block, so the chain keeps a steady two-minute pace whether ten machines are
mining or ten thousand.</p></div>
<dl class=spec>
<dt>Ticker</dt><dd>SHBC</dd>
<dt>Supply cap</dt><dd>21,000,000</dd>
<dt>Block reward</dt><dd>10 SHBC</dd>
<dt>Halving</dt><dd>every 1,050,000 blocks (~4 yr)</dd>
<dt>Block time</dt><dd>2 minutes</dd>
<dt>Proof of work</dt><dd>ShbeebHash (GPU)</dd>
<dt>Difficulty</dt><dd>ASERT, every block</dd>
<dt>Addresses</dt><dd>shb1&hellip;</dd>
<dt>Launched</dt><dd>7 December 2026</dd>
</dl></div></section>

<section id=training><h2>Proof of training</h2><div class=cols><div>
<h3>A quarter of each reward pays for real training.</h3>
<p>Every 60 blocks is a training round. Trainers take the current model, run an exact, reproducible training
pass on their GPU or CPU, and commit a fingerprint of the result on chain. Other trainers are then randomly
paired to re-run a slice of that work and check it.</p></div><div>
<p>Trainers whose work checks out split 25% of the next round's block rewards, and the best-scoring model
becomes the starting point for the next round. Because training is done in integers, a Mac, a Windows
PC and a Linux server produce bit-for-bit identical results.</p>
<p class=note>This is version 1: there are no deposits or penalties yet, and checkpoints are hosted on this
seed node.</p></div></div></section>

<section id=mine><h2>Start mining</h2>
<h3>One download, a few minutes.</h3>
<ol class=steps>
<li>Download the package for your computer and unzip it.</li>
<li>Run the installer inside. It starts a node in the background and creates your wallet.</li>
<li>Copy the mining command it prints. Optionally start the trainer too.</li>
</ol>
<div class=dls>{links}</div>
<p class=note>Your node finds the network on its own through this seed. To add it by hand:
<code>addnode=3.144.30.100:80</code></p>
</section>

<section id=network><h2>Network</h2><div class=nets>{nets}</div></section>

<footer>Shbeeb Coin is experimental software and has not had a security review. SHBC has no promised value;
mine it because it's interesting. This page is served by a seed node: an ordinary Shbeeb node that new
nodes contact first. Numbers refresh every minute. <a href="/api/status">JSON</a></footer>
</div></body></html>"""


def respond(status, body, ctype="text/html; charset=utf-8", extra=""):
    head = (f"HTTP/1.1 {status}\r\nContent-Type: {ctype}\r\nContent-Length: {len(body)}\r\nConnection: close\r\n"
            "X-Content-Type-Options: nosniff\r\nContent-Security-Policy: default-src 'none'; style-src 'unsafe-inline'\r\n"
            f"Referrer-Policy: no-referrer\r\n{extra}\r\n")
    return head.encode() + body


async def serve_http(first, reader, writer):
    data = first
    while b"\r\n\r\n" not in data and len(data) < HTTP_LIMIT:
        chunk = await asyncio.wait_for(reader.read(1024), 10)
        if not chunk:
            break
        data += chunk
    line = data.split(b"\r\n", 1)[0].decode("latin-1")
    m = re.fullmatch(r"(GET|HEAD|POST) (\S+) HTTP/1\.[01]", line)
    if not m:
        writer.write(respond("400 Bad Request", b"bad request\n", "text/plain"))
        return
    method, path = m.groups()
    path = path.split("?", 1)[0]
    ck = re.fullmatch(r"/ckpt/([0-9a-f]{64})\.npz", path)
    if method == "POST":
        if not ck:
            writer.write(respond("404 Not Found", b"not found\n", "text/plain"))
            return
        head, _, body = data.partition(b"\r\n\r\n")
        cl = re.search(rb"(?im)^content-length:\s*(\d+)\s*$", head)
        length = int(cl.group(1)) if cl else -1
        ip = writer.get_extra_info("peername")[0]
        now = time.time()
        recent = [t for t in uploads.get(ip, []) if now - t < 3600]
        if length <= 0 or length > CKPT_MAX_BYTES or len(recent) >= UPLOADS_PER_HOUR:
            writer.write(respond("413 Payload Too Large" if length > CKPT_MAX_BYTES else "429 Too Many Requests",
                                 b"refused\n", "text/plain"))
            return
        uploads[ip] = recent + [now]
        while len(body) < length:
            chunk = await asyncio.wait_for(reader.read(min(65536, length - len(body))), 30)
            if not chunk:
                return
            body += chunk
        try:
            ok = ckpt_fingerprint(body[:length]) == ck.group(1)
        except (ValueError, KeyError, SyntaxError, zipfile.BadZipFile):
            ok = False
        if not ok:
            writer.write(respond("422 Unprocessable Entity", b"fingerprint does not match\n", "text/plain"))
            return
        dest = os.path.join(ARGS.checkpoints, ck.group(1) + ".npz")
        if not os.path.exists(dest):
            with open(dest + ".part", "wb") as f:
                f.write(body[:length])
            os.replace(dest + ".part", dest)
            prune_ckpts()
        else:
            os.utime(dest)
        writer.write(respond("201 Created", b"stored\n", "text/plain"))
        return
    if ck:
        fpath = os.path.join(ARGS.checkpoints, ck.group(1) + ".npz")
        if not os.path.isfile(fpath):
            writer.write(respond("404 Not Found", b"not found\n", "text/plain"))
            return
        blob = open(fpath, "rb").read()
        writer.write(respond("200 OK", blob, "application/octet-stream") if method == "GET"
                     else respond("200 OK", b"", "application/octet-stream"))
        return
    if path == "/":
        out = respond("200 OK", page().encode())
    elif path == "/api/status":
        out = respond("200 OK", json.dumps(stats).encode(), "application/json", "Access-Control-Allow-Origin: *\r\n")
    elif path.startswith("/downloads/") and path[11:] in downloads():
        fpath = os.path.join(ARGS.downloads, path[11:])
        size = os.path.getsize(fpath)
        writer.write(f"HTTP/1.1 200 OK\r\nContent-Type: application/zip\r\nContent-Length: {size}\r\n"
                     f"Content-Disposition: attachment\r\nConnection: close\r\n\r\n".encode())
        if method == "GET":
            with open(fpath, "rb") as f:
                while chunk := f.read(65536):
                    writer.write(chunk)
                    await writer.drain()
        return
    else:
        out = respond("404 Not Found", b"not found\n", "text/plain")
    writer.write(out if method == "GET" else out.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n")


async def pipe(src, dst):
    try:
        while chunk := await src.read(65536):
            dst.write(chunk)
            await dst.drain()
    except (ConnectionError, asyncio.CancelledError):
        pass
    finally:
        dst.close()


async def handle(reader, writer):
    global active
    if active >= MAX_CLIENTS:
        writer.close()
        return
    active += 1
    try:
        first = b""
        while len(first) < 4:
            chunk = await asyncio.wait_for(reader.read(4 - len(first)), 15)
            if not chunk:
                return
            first += chunk
        net = NETWORKS.get(first)
        if net:
            try:
                up_r, up_w = await asyncio.open_connection("127.0.0.1", net[1])
            except OSError:
                return
            up_w.write(first)
            await asyncio.gather(pipe(reader, up_w), pipe(up_r, writer))
        else:
            await serve_http(first, reader, writer)
            await writer.drain()
    except (asyncio.TimeoutError, ConnectionError, ValueError):
        pass
    finally:
        active -= 1
        writer.close()


async def main():
    host, port = ARGS.listen.rsplit(":", 1)
    server = await asyncio.start_server(handle, host, int(port))
    asyncio.create_task(refresher())
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--listen", default="0.0.0.0:8090")
    ap.add_argument("--datadir", default=os.path.expanduser("~/.shbeeb"))
    ap.add_argument("--downloads", default=os.path.expanduser("~/shbeeb-downloads"))
    ap.add_argument("--checkpoints", default=os.path.expanduser("~/shbeeb-ckpt"))
    ARGS = ap.parse_args()
    os.makedirs(ARGS.checkpoints, exist_ok=True)
    asyncio.run(main())
