#!/usr/bin/env python3
"""One public port for both Shbeeb nodes and web browsers.

Peers start a connection by sending the 4-byte network ID; browsers send "GET ". The first bytes decide:
node traffic is piped to the local node unchanged, anything else gets a small read-only status page and
the installer downloads. Standard library only.

  shbeeb-front.py --listen 0.0.0.0:8090 --datadir ~/.shbeeb --downloads ~/shbeeb-downloads
"""
import argparse
import asyncio
import contextvars
import base64
import hashlib
import html
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

NETWORKS = {  # network ID bytes -> (name, local P2P port, RPC port, data subfolder)
    bytes.fromhex("d3c8c2b1"): ("main", 9733, 9732, ""),  # listed first on the status page
    bytes.fromhex("d3c8c2f4"): ("test", 19733, 19732, "testnet4"),
}
MAX_CLIENTS = 300
HTTP_LIMIT = 8192
# Models are not stored here: this page serves the main node's own copy of the shared training files
# (<datadir>/trainingfiles, named by SHA256 = model fingerprint), which nodes fetch from each other.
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
                                             "accepted": len(t["accepted"]), "model": t["base_model"],
                                             "schedule": t.get("schedule"), "rule": t.get("schedule_rule")}
            except Exception:
                pass
        except Exception:
            stats.pop(net[0], None)


async def refresher():
    while True:
        await asyncio.to_thread(refresh)
        await asyncio.sleep(20)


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
CSS = """:root{--paper:#f4f1ea;--ink:#16140f;--soft:#5f5a4f;--rule:#d9d3c4;--accent:#c2410c}
*{box-sizing:border-box}
body{margin:0;background:var(--paper);color:var(--ink);font:17px/1.6 "Iowan Old Style","Palatino Linotype",Palatino,Georgia,serif}
.wrap{max-width:980px;margin:0 auto;padding:0 28px}
header{border-bottom:1px solid var(--ink);padding:18px 0;font:600 13px/1 ui-sans-serif,system-ui,sans-serif;
  letter-spacing:.08em;text-transform:uppercase;display:flex;justify-content:space-between;align-items:center}
header nav a{margin-left:22px;color:var(--ink);text-decoration:none} header nav a:hover{color:var(--accent)}
.brand{display:flex;align-items:center;gap:10px} .brand .mark{width:26px;height:26px}
.hero{display:grid;grid-template-columns:1.35fr 1fr;gap:48px;align-items:center;padding:64px 0 44px}
h1{font-size:clamp(44px,7vw,82px);line-height:.95;margin:0 0 22px;font-weight:600;letter-spacing:-.02em}
h1 em{font-style:italic;color:var(--accent);font-weight:500}
.lede{font-size:21px;color:var(--soft);max-width:34em;margin:0}
.hero .mark{width:100%;max-width:300px;color:var(--ink);justify-self:center}
.figs{display:grid;grid-template-columns:repeat(4,1fr);border-top:1px solid var(--ink);border-bottom:1px solid var(--ink)}
.figs div{padding:18px 16px;border-left:1px solid var(--rule)} .figs div:first-child{border-left:0;padding-left:0}
.figs b{display:block;font:500 30px/1.1 ui-monospace,"SF Mono",Menlo,monospace;letter-spacing:-.02em}
.figs span{font:12px/1 ui-sans-serif,system-ui,sans-serif;color:var(--soft);text-transform:uppercase;letter-spacing:.07em}
section{padding:56px 0 8px}
h2{font-size:13px;font:600 13px/1 ui-sans-serif,system-ui,sans-serif;letter-spacing:.1em;text-transform:uppercase;
  color:var(--accent);margin:0 0 18px}
h3{font-size:30px;line-height:1.15;margin:0 0 16px;font-weight:600;letter-spacing:-.01em;max-width:22em}
.cols{display:grid;grid-template-columns:1fr 1fr;gap:40px}
p{margin:0 0 14px}
dl.spec{display:grid;grid-template-columns:auto 1fr;margin:0;border-top:1px solid var(--rule)}
dl.spec dt,dl.spec dd{padding:9px 0;border-bottom:1px solid var(--rule);margin:0}
dl.spec dt{color:var(--soft);padding-right:24px} dl.spec dd{font-family:ui-monospace,"SF Mono",Menlo,monospace;font-size:15px}
ol.steps{counter-reset:s;list-style:none;padding:0;margin:0;display:grid;grid-template-columns:repeat(3,1fr);gap:28px}
ol.steps li{counter-increment:s;border-top:2px solid var(--ink);padding-top:12px}
ol.steps li:before{content:counter(s);font:500 14px ui-monospace,monospace;color:var(--accent);display:block;margin-bottom:6px}
.dls{display:grid;grid-template-columns:repeat(3,1fr);gap:0;margin:28px 0 10px;border:1px solid var(--ink)}
a.dl{display:block;padding:18px 20px;color:var(--ink);text-decoration:none;border-left:1px solid var(--ink)}
a.dl:first-child{border-left:0} a.dl:hover{background:var(--ink);color:var(--paper)}
a.dl b{display:block;font-size:22px} a.dl span{font:13px ui-sans-serif,system-ui,sans-serif;opacity:.7}
code,.mono{font-family:ui-monospace,"SF Mono",Menlo,monospace;font-size:14px}
code{background:#e9e4d8;padding:2px 6px}
.nets{display:grid;grid-template-columns:1fr 1fr;gap:40px}
table.net{width:100%;border-collapse:collapse;font-size:15px}
table.net caption{text-align:left;font-weight:600;font-size:20px;padding-bottom:8px}
table.net th{text-align:left;font-weight:400;color:var(--soft);padding:7px 16px 7px 0;border-top:1px solid var(--rule);white-space:nowrap;vertical-align:top}
table.net td{padding:7px 0;border-top:1px solid var(--rule);word-break:break-all}
.note{color:var(--soft);font-style:italic}
footer{margin-top:72px;border-top:1px solid var(--ink);padding:22px 0 40px;font:13px/1.6 ui-sans-serif,system-ui,sans-serif;color:var(--soft)}
a{color:var(--accent)}
@media (max-width:760px){.hero,.cols,.nets{grid-template-columns:1fr} .hero .mark{max-width:160px;justify-self:start;order:-1}
  .figs{grid-template-columns:1fr 1fr} .figs div:nth-child(3){border-left:0;padding-left:0}
  ol.steps,.dls{grid-template-columns:1fr} a.dl{border-left:0;border-top:1px solid var(--ink)} a.dl:first-child{border-top:0}
  header nav{display:none}}
.crumbs{margin:34px 0 6px;font:13px ui-sans-serif,system-ui,sans-serif;color:var(--soft)}
.crumbs a{color:var(--soft)}
h1.page{font-size:clamp(30px,4.5vw,46px);line-height:1.1;margin:0 0 24px;word-break:break-all}
table.list{width:100%;border-collapse:collapse;font-size:15px;margin:8px 0 28px}
table.list th{text-align:left;font:600 12px ui-sans-serif,system-ui,sans-serif;letter-spacing:.06em;text-transform:uppercase;
  color:var(--soft);padding:8px 14px 8px 0;border-bottom:1px solid var(--ink)}
table.list td{padding:8px 14px 8px 0;border-bottom:1px solid var(--rule);vertical-align:top}
table.list td.num,table.list th.num{text-align:right}
.mono a,.mono{word-break:break-all}
.tag{display:inline-block;font:600 11px ui-sans-serif,system-ui,sans-serif;letter-spacing:.05em;text-transform:uppercase;
  padding:2px 7px;border:1px solid currentColor;margin-left:6px;color:var(--accent)}
.tag.ok{color:#3f6212}.tag.bad{color:#991b1b}.tag.dim{color:var(--soft)}
form.search{display:flex;gap:0;margin:0 0 8px;max-width:640px}
form.search input{flex:1;font:15px ui-monospace,"SF Mono",Menlo,monospace;padding:10px 12px;border:1px solid var(--ink);
  background:#fbfaf6;color:var(--ink);border-right:0;min-width:0}
form.search button{font:600 13px ui-sans-serif,system-ui,sans-serif;letter-spacing:.06em;text-transform:uppercase;
  padding:0 18px;border:1px solid var(--ink);background:var(--ink);color:var(--paper);cursor:pointer}
a.btn{display:inline-block;font:600 13px ui-sans-serif,system-ui,sans-serif;letter-spacing:.06em;text-transform:uppercase;
  padding:12px 18px;background:var(--ink);color:var(--paper);text-decoration:none;margin:6px 0 10px}
a.btn:hover{background:var(--accent)}
.model{border:1px solid var(--ink);padding:18px 20px;margin:28px 0 0}
.model h4{margin:0 0 6px;font-size:20px}
.pager{display:flex;justify-content:space-between;font:14px ui-sans-serif,system-ui,sans-serif;margin:0 0 20px}
"""
DOWNLOAD_NAMES = [("macos", "macOS", "Apple silicon"), ("windows", "Windows", "10 and 11, x64"),
                  ("linux", "Linux", "x86-64, systemd")]


def model_path(fp):
    return os.path.join(ARGS.datadir, "trainingfiles", fp)


def model_file(fp):
    """Size in bytes of the main node's copy of model fp, or None."""
    if not fp or not re.fullmatch(r"[0-9a-f]{64}", fp):
        return None
    try:
        return os.path.getsize(model_path(fp))
    except OSError:
        return None


def model_download(fp, label="Download"):
    size = model_file(fp)
    if size is None:
        return '<span class=note>no node here has this one any more (nodes keep the last two rounds)</span>'
    return f'<a class=btn href="/model/{fp}.bin" download="shbeeb-model-{fp[:12]}.bin">{label} &middot; {size / 1e6:.1f} MB</a>'


def model_box():
    t = stats.get("main", {}).get("training")
    if not t:
        return ""
    fp = t["model"]
    return (f'<div class=model id=model><h4>Current model</h4>'
            f'<p>The shared model every trainer starts from in round {t["round"]:,}. Anyone can download it; '
            f'its fingerprint is recorded on chain, so you can check your copy is the network\'s.</p>'
            f'<p class=mono>{fp}</p>{model_download(fp, "Download current model")}'
            f'<p class=note>Raw integer weights (tiny byte-level text model, ~410k parameters); its SHA256 is the fingerprint '
            f'above. Load it with <code>ptrain.from_bytes()</code> from the <code>trainer</code> folder in any download '
            f'package. Every node keeps a copy and passes it to its peers; this page just shows this node&rsquo;s. '
            f'<a href="/round/{t["round"]}">This round&rsquo;s trainers</a></p></div>')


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


WALLET_DOWNLOADS = [("shbeeb-wallet-mac", "Mac", "Apple silicon"), ("shbeeb-wallet-win", "Windows", "10 and 11, x64")]


def wallet_links():
    """The desktop wallet app (shbeeb-wallet-mac*.zip, shbeeb-wallet-win*.zip in the downloads folder)."""
    files = downloads()
    out = ['<a class=dl href="/wallet/"><b>Web wallet</b><span>in your browser, nothing to install</span></a>']
    for key, name, sub in WALLET_DOWNLOADS:
        f = next((f for f in reversed(files) if f.startswith(key)), None)
        if f:
            size = os.path.getsize(os.path.join(ARGS.downloads, f)) / 1e6
            out.append(f'<a class=dl href="/downloads/{html.escape(f)}"><b>{name} app</b><span>{sub} &middot; {size:.0f} MB</span></a>')
    return "".join(out)


def schedule_text(t):
    sc, rule = t["schedule"], t.get("rule") or {}
    if sc["name"] == "complete":
        return "complete &middot; waiting for the next model"
    return (f'{html.escape(sc["name"])} &middot; {sc["scored_rounds"]} scored round{"s" if sc["scored_rounds"] != 1 else ""}, '
            f'{sc["rounds_without_progress"]} without progress (moves on after {rule.get("min_rounds", "?")}+ rounds and '
            f'{rule.get("patience", "?")} in a row without progress)')


def network_block(name, s):
    t = s.get("training")
    train = ""
    if t:
        into = s["height"] - t["first_height"] + 1
        phase = "trainers committing" if into <= t["length"] // 2 else "checkers verifying"
        train = (f"<tr><th>Training round</th><td>{t['round']:,} &middot; block {min(into, t['length'])} of "
                 f"{t['length']}, {phase}</td></tr>"
                 + (f"<tr><th>Training phase</th><td>{schedule_text(t)}</td></tr>" if t.get("schedule") else "")
                 + f"<tr><th>Commits this round</th><td>{t['commits']}</td></tr>"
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
{CSS}</style></head><body>
<div class=wrap>
<header><span class=brand>{COIN_SVG.format(cells=COIN_CELLS)}Shbeeb Coin</span>
<nav><a href="#coin">The coin</a><a href="#training">Training</a><a href="#mine">Mine</a><a href="#wallet">Wallet</a><a href="/explorer">Explorer</a></nav></header>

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
<p><b>It moves on by itself.</b> Every node measures each round&rsquo;s verified score. When the model stops
improving, the network switches from pretraining to fine-tuning (same weights, a focused text set, half the
learning rate), and when that levels off it moves on to the next model in the schedule. No vote or developer
key is involved: every node reaches the same answer from the chain.</p>
<p><b>From block 1,800: deposits and disputes.</b> Each training commit puts down a 10 SHBC deposit, and a
round&rsquo;s pay arrives two rounds later instead of one. In between, anyone can dispute a commit for a 1 SHBC
bond; a jury of the next round&rsquo;s trainers replays it. Honest trainers get their deposit back with their
pay. A cheater loses theirs to whoever caught them; a trainer failed unfairly can appeal and still be paid; a
dispute that turns out wrong loses its bond. The trainer app does all of this on its own.</p>
<p class=note>Checkers must reveal a value they can only get by redoing the training, each trainer gets up to
three checkers, and checkers who fake or grief go unpaid.</p></div></div>{model_box()}</section>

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
<p class=note>Rather share blocks with others? Point the miner at the
<a href="https://shbeebpool.com/coin/">Shbeeb Coin pool</a> and pick solo or public mode.
More of my projects, including the Shbeeb AI desktop app and web chat, are at
<a href="https://sloan-shbeeb.tail4a894c.ts.net/projects.html">sloan-shbeeb</a>.</p>
</section>

<section id=wallet><h2>Wallet &amp; exchange</h2>
<h3>Hold SHBC, BTC, ETH, BNB, TRX and SOL, and trade SHBC with other people.</h3>
<p>The Shbeeb Wallet keeps your keys on your own device, made from one 12-word recovery phrase. Its exchange uses
atomic swaps: both sides lock coins under the same secret, so either both payments happen or both get refunded.
Offers live on the Shbeeb chain itself; nobody runs an order book or holds anyone&rsquo;s coins.</p>
<div class=dls>{wallet_links()}</div>
<p class=note>SHBC/BTC trading is open now. ETH, BNB and TRX open when their swap contracts are deployed; SOL swaps
come later (SOL already works for holding and sending). Keep the wallet open while your offers are up.</p>
</section>

<section id=network><h2>Network</h2><div class=nets>{nets}</div></section>

<footer>Shbeeb Coin is experimental software and has not had a security review. SHBC has no promised value;
mine it because it's interesting. This page is served by a seed node: an ordinary Shbeeb node that new
nodes contact first. Numbers refresh every minute. <a href="/api/status">JSON</a></footer>
</div></body></html>"""


# ---------------------------------------------------------------- block explorer (main network)
COIN = 100_000_000
EXPLORER_PER_MIN = 90                 # requests per IP per minute
explorer_hits = {}                    # ip -> [timestamps]
WALLET_PER_MIN = 240                  # wallet API requests per IP per minute (an open wallet polls)
wallet_hits = {}
WALLET_BODY_LIMIT = 400_000           # raw transaction hex
WALLET_FILES = {"index.html": "text/html; charset=utf-8", "wallet.js": "text/javascript; charset=utf-8",
                "wallet.css": "text/css; charset=utf-8"}
# The wallet page runs its own code (keys never leave the browser) and talks to public RPC servers of other chains.
WALLET_CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src *; "
              "form-action 'none'; frame-ancestors 'none'; base-uri 'none'")
_wallet_api = None


def wallet_api():
    """The /api/w/ handler (wallet_api.py next to this file), reading the main network node."""
    global _wallet_api
    if _wallet_api is None:
        import sys
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import wallet_api as w
        _wallet_api = w.Api(w.Node(9732, ARGS.datadir, ""))
    return _wallet_api


def limited(hits, ip, per_min):
    now = time.time()
    recent = [t for t in hits.get(ip, []) if now - t < 60]
    if len(recent) >= per_min:
        return True
    hits[ip] = recent + [now]
    if len(hits) > 5000:
        hits.clear()
    return False
block_cache = {}                      # block hash -> verbose block (blocks deep enough not to change)
scan_lock = threading.Lock()          # scantxoutset runs one at a time
scan_cache = {}                       # address -> (time, result)


MINED_TAG = ' <span class="tag dim">mined</span>'


class NotFound(Exception):
    pass


def main_rpc(method, *params):
    net = next(n for n in NETWORKS.values() if n[0] == "main")
    try:
        return rpc(net, method, *params)
    except urllib.error.HTTPError as e:
        try:
            msg = json.load(e)["error"]["message"]
        except Exception:
            msg = str(e)
        raise NotFound(msg)


def shell(title, body, crumbs=""):
    return f"""<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>{html.escape(title)} · Shbeeb Coin</title>
<style>{CSS}</style></head><body><div class=wrap>
<header><a class=brand href="/" style="color:inherit;text-decoration:none">{COIN_SVG.format(cells=COIN_CELLS)}Shbeeb Coin</a>
<nav><a href="/">Home</a><a href="/explorer">Explorer</a><a href="/wallet/">Wallet</a><a href="/#mine">Mine</a></nav></header>
<p class=crumbs><a href="/explorer">Explorer</a>{crumbs}</p>
{body}
<footer>Main network explorer, read straight from this seed's own node. <a href="/api/status">JSON</a></footer>
</div></body></html>"""


def search_form(q=""):
    return (f'<form class=search action="/search" method=get><input name=q value="{html.escape(q)}" '
            f'placeholder="Block height, block hash, transaction ID or address" aria-label=Search '
            f'autocomplete=off spellcheck=false><button>Search</button></form>')


def amt(sats):
    whole, frac = divmod(int(sats), COIN)
    return f"{whole:,}.{frac:08d}".rstrip("0").rstrip(".") + " SHBC"


def sats(v):
    return int(round(v * COIN))


def when(t):
    return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(t))


def block_verbose(h):
    tip = main_rpc("getblockcount")
    if h in block_cache:
        return block_cache[h]
    b = main_rpc("getblock", h, 2)
    if tip - b["height"] >= 6:
        if len(block_cache) > 300:
            block_cache.pop(next(iter(block_cache)))
        block_cache[h] = b
    return b


def describe_data(hexdata):
    """Plain words for an OP_RETURN payload, especially proof-of-training ones."""
    d = bytes.fromhex(hexdata)
    if d[:4] == b"SHBT" and len(d) >= 10:
        epoch = int.from_bytes(d[6:10], "little")
        kind = {b"C": "commit", b"V": "verdict", b"D": "dispute"}.get(d[5:6], "message")
        if kind == "dispute" and len(d) >= 42:
            return (f'Training dispute against commit <a class=mono href="/tx/{d[10:42].hex()}">{d[10:42].hex()[:16]}…</a> '
                    f'of <a href="/round/{epoch}">round {epoch}</a>, judged in <a href="/round/{epoch + 1}">round {epoch + 1}</a>', epoch)
        return (f'Training {kind} for <a href="/round/{epoch}">round {epoch}</a> (rules v{d[4]})', epoch)
    if d == b"SHBD":
        return ("Burned deposit or dispute bond (proof of training v3; returned by a later block reward if the trainer "
                "ends in good standing or the dispute wins)", None)
    return (f"Data: <span class=mono>{html.escape(hexdata[:120])}{'…' if len(hexdata) > 120 else ''}</span>", None)


def op_return_hex(spk):
    a = spk.get("asm", "")
    if not a.startswith("OP_RETURN"):
        return None
    parts = a.split()
    return parts[1] if len(parts) == 2 and re.fullmatch(r"[0-9a-f]+", parts[1]) else ""


def tx_kind(tx):
    if "coinbase" in tx["vin"][0]:
        return '<span class="tag dim">coinbase</span>'
    for o in tx["vout"]:
        hx = op_return_hex(o["scriptPubKey"])
        if hx and hx.startswith("53484254"):
            return f'<span class=tag>training {({"43": "commit", "44": "dispute"}).get(hx[10:12], "verdict")}</span>'
    return ""


def final_of(e):
    """v3: (round e's final result from round e+1, or None while round e+1 is still running)."""
    try:
        n = main_rpc("gettraininginfo", e + 1)
    except NotFound:
        return None
    return n.get("final_prev") if n.get("complete") else None


def addr_of(spk):
    return spk.get("address")


def addr_link(a):
    return f'<a class=mono href="/address/{html.escape(a)}">{html.escape(a)}</a>'


def page_explorer():
    tip = main_rpc("getblockcount")
    rows = []
    for h in range(tip, max(-1, tip - 20), -1):
        b = block_verbose(main_rpc("getblockhash", h))
        cb = b["tx"][0]
        paid = sum(sats(o["value"]) for o in cb["vout"])
        rows.append(f'<tr><td><a href="/block/{h}">{h:,}</a></td><td>{ago(b["time"])} ago</td>'
                    f'<td class=num>{len(b["tx"])}</td><td class=num>{b["size"]:,} B</td>'
                    f'<td class=num>{amt(paid)}</td></tr>')
    L = stats.get("main", {}).get("training", {}).get("length", 60)
    cur = tip // L
    rounds = []
    for e in range(cur, max(-1, cur - 6), -1):
        try:
            t = main_rpc("gettraininginfo", e)
        except NotFound:
            continue
        if not t["complete"]:
            state = "in progress"
        elif t.get("version", 1) >= 3:
            fin = final_of(e)
            state = f'{len(fin["paid"])} paid' if fin else f'{len(t["accepted"])} accepted, final after round {e + 1}'
        else:
            state = f'{len(t["accepted"])} paid'
        rounds.append(f'<tr><td><a href="/round/{e}">Round {e}</a></td><td>{t["first_height"]:,}–{t["first_height"] + L - 1:,}</td>'
                      f'<td class=num>{len(t["commits"])}</td><td>{state}</td>'
                      f'<td class=mono>{t["next_model"][:16]}…</td></tr>')
    body = (f'<h1 class=page>Explorer</h1>{search_form()}'
            f'<section><h2>Latest blocks</h2><table class=list><tr><th>Height</th><th>Mined</th>'
            f'<th class=num>Txs</th><th class=num>Size</th><th class=num>Coinbase pays</th></tr>{"".join(rows)}</table></section>'
            f'<section><h2>Training rounds</h2><p class=note>Every {L} blocks trainers improve the shared model and '
            f'check each other\'s work.</p><table class=list><tr><th>Round</th><th>Blocks</th><th class=num>Commits</th>'
            f'<th>Result</th><th>Model after</th></tr>{"".join(rounds)}</table></section>')
    return shell("Explorer", body)


def page_block(ref):
    h = main_rpc("getblockhash", int(ref)) if re.fullmatch(r"\d{1,9}", ref) else ref
    if not re.fullmatch(r"[0-9a-f]{64}", h):
        raise NotFound("not a block")
    b = block_verbose(h)
    tip = main_rpc("getblockcount")
    prev = f'<a href="/block/{b["height"] - 1}">&larr; {b["height"] - 1:,}</a>' if b["height"] > 0 else "<span></span>"
    nxt = f'<a href="/block/{b["height"] + 1}">{b["height"] + 1:,} &rarr;</a>' if b["height"] < tip else "<span></span>"
    txrows = []
    for tx in b["tx"]:
        out = sum(sats(o["value"]) for o in tx["vout"])
        txrows.append(f'<tr><td class=mono><a href="/tx/{tx["txid"]}?b={h}">{tx["txid"]}</a>{tx_kind(tx)}</td>'
                      f'<td class=num>{amt(out)}</td></tr>')
    L = stats.get("main", {}).get("training", {}).get("length", 60)
    body = (f'<h1 class=page>Block {b["height"]:,}</h1><div class=pager>{prev}{nxt}</div>'
            f'<table class=net><tr><th>Hash</th><td class=mono>{h}</td></tr>'
            f'<tr><th>Mined</th><td>{when(b["time"])} ({ago(b["time"])} ago)</td></tr>'
            f'<tr><th>Confirmations</th><td>{b["confirmations"]:,}</td></tr>'
            f'<tr><th>Training round</th><td><a href="/round/{b["height"] // L}">{b["height"] // L}</a></td></tr>'
            f'<tr><th>Difficulty</th><td>{b["difficulty"]:.6g}</td></tr>'
            f'<tr><th>Bits / nonce</th><td class=mono>{b["bits"]} / {b["nonce"]}</td></tr>'
            f'<tr><th>Merkle root</th><td class=mono>{b["merkleroot"]}</td></tr>'
            f'<tr><th>Size</th><td>{b["size"]:,} bytes, {b["weight"]:,} weight</td></tr></table>'
            f'<section><h2>{len(b["tx"])} transaction{"s" if len(b["tx"]) != 1 else ""}</h2><table class=list>'
            f'<tr><th>Transaction</th><th class=num>Output total</th></tr>{"".join(txrows)}</table></section>')
    return shell(f"Block {b['height']}", body, f' / Block {b["height"]:,}')


def page_tx(txid, blockhash=None):
    if not re.fullmatch(r"[0-9a-f]{64}", txid) or (blockhash and not re.fullmatch(r"[0-9a-f]{64}", blockhash)):
        raise NotFound("not a transaction ID")
    tx = main_rpc("getrawtransaction", txid, 2, *([blockhash] if blockhash else []))
    ins = []
    for i in tx["vin"]:
        if "coinbase" in i:
            ins.append('<tr><td>New coins (block reward and fees)</td><td class=num></td></tr>')
            continue
        po = i.get("prevout", {})
        who = addr_link(addr_of(po["scriptPubKey"])) if po and addr_of(po["scriptPubKey"]) else ""
        ins.append(f'<tr><td class=mono><a href="/tx/{i["txid"]}">{i["txid"][:16]}…:{i["vout"]}</a> {who}</td>'
                   f'<td class=num>{amt(sats(po["value"])) if po else ""}</td></tr>')
    outs = []
    for o in tx["vout"]:
        spk = o["scriptPubKey"]
        hx = op_return_hex(spk)
        what = describe_data(hx)[0] if hx is not None else (addr_link(addr_of(spk)) if addr_of(spk) else
                                                            f'<span class=mono>{html.escape(spk.get("type", ""))}</span>')
        outs.append(f'<tr><td class=num>{o["n"]}</td><td>{what}</td><td class=num>{amt(sats(o["value"]))}</td></tr>')
    bh = tx.get("blockhash")
    where = (f'<a href="/block/{bh}">block {block_verbose(bh)["height"]:,}</a>, {tx.get("confirmations", 0):,} confirmations'
             if bh else "waiting in the mempool")
    fee = f'<tr><th>Fee</th><td>{amt(sats(tx["fee"]))}</td></tr>' if "fee" in tx else ""
    body = (f'<h1 class=page>Transaction</h1><table class=net><tr><th>ID</th><td class=mono>{txid}</td></tr>'
            f'<tr><th>Status</th><td>{where}</td></tr>{fee}'
            f'<tr><th>Size</th><td>{tx["size"]:,} bytes ({tx["vsize"]:,} vbytes)</td></tr></table>'
            f'<section><h2>From</h2><table class=list>{"".join(ins)}</table></section>'
            f'<section><h2>To</h2><table class=list><tr><th class=num>#</th><th>Destination</th><th class=num>Amount</th></tr>'
            f'{"".join(outs)}</table></section>')
    return shell("Transaction", body, " / Transaction")


def address_scan(a):
    """scantxoutset result for one address, cached for a minute."""
    if not re.fullmatch(r"[A-Za-z0-9]{20,90}", a) or not main_rpc("validateaddress", a).get("isvalid"):
        raise NotFound("not a Shbeeb address")
    hit = scan_cache.get(a)
    if not hit or time.time() - hit[0] > 60:
        if not scan_lock.acquire(timeout=20):
            raise NotFound("the explorer is busy; try again in a moment")
        try:
            res = main_rpc("scantxoutset", "start", [f"addr({a})"])
        finally:
            scan_lock.release()
        scan_cache[a] = hit = (time.time(), res)
        if len(scan_cache) > 500:
            scan_cache.pop(next(iter(scan_cache)))
    return hit[1]


def api_address(a):
    """JSON balance of one address (watch-only wallets, e.g. the Shbeeb AI phone app)."""
    res = address_scan(a)
    return {"address": a, "height": res["height"], "balance": sats(res["total_amount"]),
            "utxos": [{"txid": u["txid"], "vout": u["vout"], "height": u["height"], "amount": sats(u["amount"]),
                       "coinbase": bool(u.get("coinbase"))} for u in sorted(res["unspents"], key=lambda u: -u["height"])[:100]]}


def page_address(a):
    res = address_scan(a)
    utxos = sorted(res["unspents"], key=lambda u: -u["height"])
    rows = "".join(f'<tr><td class=mono><a href="/tx/{u["txid"]}?b={u["blockhash"]}">{u["txid"][:24]}…:{u["vout"]}</a>'
                   f'{MINED_TAG if u.get("coinbase") else ""}</td>'
                   f'<td><a href="/block/{u["height"]}">{u["height"]:,}</a></td><td class=num>{amt(sats(u["amount"]))}</td></tr>'
                   for u in utxos[:200])
    more = f'<p class=note>Showing the newest 200 of {len(utxos):,}.</p>' if len(utxos) > 200 else ""
    body = (f'<h1 class=page>{html.escape(a)}</h1><table class=net><tr><th>Balance</th><td>{amt(sats(res["total_amount"]))}</td></tr>'
            f'<tr><th>Unspent outputs</th><td>{len(utxos):,}</td></tr></table>'
            f'<section><h2>Unspent outputs</h2><table class=list><tr><th>Output</th><th>Block</th><th class=num>Amount</th></tr>'
            f'{rows}</table>{more}<p class=note>Mined coins can be spent 100 blocks after the block that made them.</p></section>')
    return shell("Address", body, " / Address")


def disputes_html(t, e, short):
    """v3: disputes posted in round e against round e-1's commits, with each jury's checks."""
    if not t.get("disputes"):
        return ""
    fin = t.get("final_prev") if t["complete"] else None    # this round made round e-1 final
    rows = []
    for d in t["disputes"]:
        jury = " ".join(f'<span class="tag {"ok" if st == "pass" else "bad" if st in ("fail", "forged") else "dim"}">'
                        f'{short.get(j[0], "?")} {st}</span>' for j, st in zip(d["jury"], d["jury_checks"]))
        decision = ("" if "good" not in d else "honest" if d["good"] else "fake")
        outcome = fin["outcomes"].get(d["target"], "") if fin else ""
        rows.append(f'<tr><td><a class=mono href="/tx/{d["target"]}">{d["target"][:16]}…</a> '
                    f'<span class=note>(round {e - 1})</span></td><td>{jury or "<span class=note>no jury</span>"}</td>'
                    f'<td>{decision}{f" &middot; dispute {outcome}" if outcome else ""}</td>'
                    f'<td class=num>{amt(d["bond"])}</td></tr>')
    return (f'<section><h2>Disputes judged this round</h2><table class=list><tr><th>Disputed commit</th>'
            f'<th>Jury (trainers of this round)</th><th>Decision</th><th class=num>Bond</th></tr>{"".join(rows)}</table>'
            f'<p class=note>A dispute says a commit of round {e - 1} was fake (or, for one that was failed, that it was '
            f'honest). Jurors replay slices of it; most passes means honest. A winning dispute gets its bond back, plus the '
            f'cheater\'s deposit if the commit had been accepted; a losing one loses its bond.</p></section>')


def page_round(e):
    t = main_rpc("gettraininginfo", e)
    L = t["length"]
    accepted = set(t["accepted"])
    v3 = t.get("version", 1) >= 3
    fin = final_of(e) if v3 and t["complete"] else None
    paid_set = set(fin["paid"]) if fin else (set() if v3 else accepted)
    short = {c["txid"]: f'T{i + 1}' for i, c in enumerate(t["commits"])}
    rows = []
    for c in t["commits"]:
        checks = " ".join(
            f'<span class="tag {"ok" if k["status"] == "pass" else "bad" if k["status"] in ("fail", "forged") else "dim"}">'
            f'{short.get(k["checker"], "?")} {k["status"]}</span>' for k in c.get("checks", []))
        paid = ('<span class="tag ok">paid</span>' if c["txid"] in paid_set else
                '<span class="tag dim">accepted</span>' if v3 and not fin and c["txid"] in accepted else "")
        if fin and c["txid"] in fin.get("outcomes", {}):
            oc, was = fin["outcomes"][c["txid"]], c["txid"] in accepted
            label = {("won", True): ("bad", "found fake"), ("lost", True): ("ok", "dispute failed"),
                     ("won", False): ("ok", "appeal won"), ("lost", False): ("bad", "appeal lost")}.get((oc, was), ("dim", "no jury"))
            paid += f'<span class="tag {label[0]}">{label[1]}</span>'
        if v3 and c.get("deposit"):
            paid += f'<span class="tag dim">deposit {amt(c["deposit"])}</span>'
        rows.append(f'<tr><td><b>{short[c["txid"]]}</b> <a class=mono href="/tx/{c["txid"]}">{c["txid"][:16]}…</a>{paid}</td>'
                    f'<td>{checks or "<span class=note>no checks assigned</span>"}</td>'
                    f'<td class=num>{c.get("score", 0) or ""}</td></tr>')
    half = L // 2
    phase = ("finished" if t["complete"] else "commit window: trainers are training and committing"
             if stats.get("main", {}).get("height", 0) < t["first_height"] + half else
             "check window: trainers are replaying each other's work")
    body = (f'<h1 class=page>Training round {e}</h1><div class=pager>'
            f'{f"<a href=/round/{e - 1}>&larr; Round {e - 1}</a>" if e > 0 else "<span></span>"}'
            f'{f"<a href=/round/{e + 1}>Round {e + 1} &rarr;</a>" if t["complete"] else "<span></span>"}</div>'
            f'<table class=net><tr><th>Blocks</th><td><a href="/block/{t["first_height"]}">{t["first_height"]:,}</a>–'
            f'{t["first_height"] + L - 1:,}</td></tr><tr><th>Status</th><td>{phase}</td></tr>'
            f'<tr><th>Rules</th><td>v{t.get("version", 1)}</td></tr>'
            + (f'<tr><th>Phase</th><td>{html.escape(t["schedule"]["name"])}'
               + (f' &rarr; next round: {html.escape(t["schedule_after"]["name"])}'
                  if t["complete"] and t["schedule_after"]["phase"] != t["schedule"]["phase"] else "")
               + '</td></tr>' if t.get("schedule") else "") +
            f'<tr><th>Trained from</th><td class=mono>{t["base_model"]}</td></tr>'
            f'<tr><th>Model after</th><td class=mono>{t["next_model"]}<br>{model_download(t["next_model"])}</td></tr>'
            + (f'<tr><th>Trainers paid</th><td>{len(accepted)} of {len(t["commits"])}'
               f'{" (each gets a share of 25% of every block reward next round)" if accepted else ""}</td></tr></table>'
               if not v3 else
               f'<tr><th>Trainers paid</th><td>'
               + (f'{len(paid_set)} of {len(t["commits"])}, final (each gets a share of 25% of every block reward in '
                  f'round {e + 2}, and its deposit back in that round\'s first block)' if fin else
                  f'{len(accepted)} of {len(t["commits"])} accepted so far; final when round {e + 1} ends '
                  f'(anyone can dispute a commit during round {e + 1}\'s first half)')
               + '</td></tr></table>') +
            disputes_html(t, e, short) +
            f'<section><h2>Trainers</h2><table class=list><tr><th>Commit</th><th>Checks by other trainers</th>'
            f'<th class=num>Score</th></tr>{"".join(rows) or "<tr><td colspan=3 class=note>No trainers committed this round.</td></tr>"}'
            f'</table><p class=note>A pass only counts if the checker revealed a value it could get only by redoing the '
            f'training. A trainer is paid when most of its checkers pass it and it did its own checks honestly.</p></section>')
    return shell(f"Training round {e}", body, f" / Round {e}")


def page_search(q):
    q = q.strip()
    if re.fullmatch(r"\d{1,9}", q):
        return ("302", f"/block/{int(q)}")
    if re.fullmatch(r"[0-9a-fA-F]{64}", q):
        q = q.lower()
        try:
            main_rpc("getblockheader", q)
            return ("302", f"/block/{q}")
        except NotFound:
            return ("302", f"/tx/{q}")
    if re.fullmatch(r"[A-Za-z0-9]{20,90}", q):
        return ("302", f"/address/{q}")
    return ("200", shell("Search", f'<h1 class=page>Nothing found</h1>{search_form(q)}'
                         f'<p>Try a block height, a 64-character block hash or transaction ID, or an address.</p>', " / Search"))


def explore(path, query):
    """(status, body or redirect target) for explorer URLs, or None if the path isn't one."""
    qs = dict(x.split("=", 1) for x in query.split("&") if "=" in x)
    unq = lambda v: urllib.parse.unquote_plus(v)[:200]
    try:
        if path == "/explorer":
            return "200", page_explorer()
        if path == "/search":
            return page_search(unq(qs.get("q", "")))
        m = re.fullmatch(r"/api/address/([A-Za-z0-9]{20,90})", path)
        if m:
            return "json", json.dumps(api_address(m.group(1)))
        m = re.fullmatch(r"/(block|tx|address|round)/([A-Za-z0-9]{1,90})", path)
        if not m:
            return None
        kind, ref = m.groups()
        if kind == "block":
            return "200", page_block(ref.lower())
        if kind == "tx":
            return "200", page_tx(ref.lower(), unq(qs["b"]).lower() if "b" in qs else None)
        if kind == "address":
            return "200", page_address(ref)
        if not ref.isdigit() or len(ref) > 7:
            raise NotFound("not a round")
        return "200", page_round(int(ref))
    except (NotFound, KeyError, ValueError) as e:
        msg = str(e)
        if "No such mempool" in msg:
            msg = "No transaction with that ID. (This node only finds transactions it has an index for; open it from its block instead.)"
        return "404", shell("Not found", f'<h1 class=page>Not found</h1>{search_form()}<p>{html.escape(msg)}</p>', " / Not found")


# The same site is also served under a path prefix (e.g. /coin on the Sloan Shbeeb site, through Tailscale Funnel):
# requests under it are handled as if at the root, and every site-relative link in the page gets the prefix back.
BASES = ("/coin",)
BASE = contextvars.ContextVar("BASE", default="")
LINK = re.compile(rb'((?:href|src|action)=["\']?)/(?!/)')


DEFAULT_CSP = "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'"


def respond(status, body, ctype="text/html; charset=utf-8", extra="", csp=None):
    base = BASE.get()
    if base:
        if ctype.startswith("text/html"):
            body = LINK.sub(lambda m: m.group(1) + base.encode() + b"/", body)
        extra = re.sub(r"(?m)^Location: /(?!/)", f"Location: {base}/", extra)
    head = (f"HTTP/1.1 {status}\r\nContent-Type: {ctype}\r\nContent-Length: {len(body)}\r\nConnection: close\r\n"
            f"X-Content-Type-Options: nosniff\r\nContent-Security-Policy: {csp or DEFAULT_CSP}\r\n"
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
    m = re.fullmatch(r"(GET|HEAD|POST|OPTIONS) (\S+) HTTP/1\.[01]", line)
    if not m:
        writer.write(respond("400 Bad Request", b"bad request\n", "text/plain"))
        return
    method, path = m.groups()
    path, _, query = path.partition("?")
    for base in BASES:
        if path == base or path.startswith(base + "/"):
            BASE.set(base)
            path = path[len(base):] or "/"
    if path.startswith("/api/w/"):
        await serve_wallet_api(method, path, data, reader, writer)
        return
    if path in ("/wallet", "/wallet/") or path[8:] in WALLET_FILES and path.startswith("/wallet/"):
        if path == "/wallet":
            writer.write(respond("301 Moved Permanently", b"", "text/plain", "Location: /wallet/\r\n"))
            return
        name = path[8:] or "index.html"
        fpath = os.path.join(ARGS.wallet, name)
        if method not in ("GET", "HEAD") or not os.path.isfile(fpath):
            writer.write(respond("404 Not Found", b"not found\n", "text/plain"))
            return
        out = respond("200 OK", open(fpath, "rb").read(), WALLET_FILES[name], "Cache-Control: no-cache\r\n", WALLET_CSP)
        writer.write(out if method == "GET" else out.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n")
        return
    ck = re.fullmatch(r"/model/([0-9a-f]{64})\.bin", path)
    if method == "POST" or path.startswith("/ckpt/"):   # the old upload mirror: models travel between nodes now
        writer.write(respond("410 Gone", b"models are shared between nodes now; update your trainer\n", "text/plain"))
        return
    if ck:
        fpath = model_path(ck.group(1))
        if not os.path.isfile(fpath):
            writer.write(respond("404 Not Found", b"not found\n", "text/plain"))
            return
        blob = open(fpath, "rb").read()
        name = f'Content-Disposition: attachment; filename="shbeeb-model-{ck.group(1)[:12]}.bin"\r\n'
        writer.write(respond("200 OK", blob, "application/octet-stream", name) if method == "GET"
                     else respond("200 OK", b"", "application/octet-stream", name))
        return
    if path in ("/explorer", "/search") or re.match(r"/(block|tx|address|round|api/address)/", path):
        ip = writer.get_extra_info("peername")[0]
        now = time.time()
        hits = [t for t in explorer_hits.get(ip, []) if now - t < 60]
        if len(hits) >= EXPLORER_PER_MIN:
            writer.write(respond("429 Too Many Requests", b"slow down\n", "text/plain"))
            return
        explorer_hits[ip] = hits + [now]
        if len(explorer_hits) > 5000:
            explorer_hits.clear()
        res = await asyncio.to_thread(explore, path, query)
        if res is None:
            out = respond("404 Not Found", b"not found\n", "text/plain")
        elif res[0] == "json":
            out = respond("200 OK", res[1].encode(), "application/json", "Access-Control-Allow-Origin: *\r\n")
        elif path.startswith("/api/"):
            out = respond("404 Not Found", json.dumps({"error": "not a Shbeeb address"}).encode(), "application/json",
                          "Access-Control-Allow-Origin: *\r\n")
        elif res[0] == "302":
            out = respond("302 Found", b"", "text/plain", f"Location: {res[1]}\r\n")
        else:
            out = respond("200 OK" if res[0] == "200" else "404 Not Found", res[1].encode())
    elif path == "/":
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


async def serve_wallet_api(method, path, data, reader, writer):
    cors = "Access-Control-Allow-Origin: *\r\n"
    if method == "OPTIONS":
        writer.write(respond("204 No Content", b"", "text/plain", cors + "Access-Control-Allow-Methods: GET, POST\r\n"
                             "Access-Control-Allow-Headers: Content-Type\r\nAccess-Control-Max-Age: 86400\r\n"))
        return
    if limited(wallet_hits, writer.get_extra_info("peername")[0], WALLET_PER_MIN):
        writer.write(respond("429 Too Many Requests", b'{"error": "slow down"}', "application/json", cors))
        return
    body = b""
    if method == "POST":
        head, _, body = data.partition(b"\r\n\r\n")
        n = re.search(rb"(?im)^content-length:\s*(\d+)", head)
        n = int(n.group(1)) if n else 0
        if n > WALLET_BODY_LIMIT:
            writer.write(respond("413 Payload Too Large", b'{"error": "too large"}', "application/json", cors))
            return
        while len(body) < n:
            chunk = await asyncio.wait_for(reader.read(65536), 15)
            if not chunk:
                break
            body += chunk
        body = body[:n]
    try:
        res = await asyncio.to_thread(wallet_api().handle, "GET" if method == "HEAD" else method, path, body)
    except Exception as e:                  # node down or not synced yet
        res = (503, {"error": f"node unavailable: {e}"})
    st, obj = res if res else (404, {"error": "not found"})
    reason = {200: "OK", 400: "Bad Request", 404: "Not Found", 405: "Method Not Allowed", 503: "Service Unavailable"}.get(st, "Error")
    out = respond(f"{st} {reason}", json.dumps(obj).encode(), "application/json", cors)
    writer.write(out if method != "HEAD" else out.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n")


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
    asyncio.create_task(asyncio.to_thread(lambda: wallet_api()._fresh()))   # index swap offers before the first visitor
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--listen", default="0.0.0.0:8090")
    ap.add_argument("--datadir", default=os.path.expanduser("~/.shbeeb"))
    ap.add_argument("--downloads", default=os.path.expanduser("~/shbeeb-downloads"))
    ap.add_argument("--wallet", default=os.path.expanduser("~/shbeeb-wallet-web"), help="built wallet page (wallet/web)")
    ap.add_argument("--checkpoints", help=argparse.SUPPRESS)   # old upload mirror; unused
    ARGS = ap.parse_args()
    asyncio.run(main())
