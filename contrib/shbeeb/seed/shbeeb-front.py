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
import math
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


MAIN = next(n for n in NETWORKS.values() if n[0] == "main")
HISTORY = 720                 # recent blocks shown in the charts (one day at two minutes a block)
SPEED_WIN = 60                # blocks per network-speed average, everywhere (the pool uses the same)
chain = {}                    # height -> {hash, time, diff, ntx, size, work, miner}; replaced whole, never mutated
rounds = {}                   # training round -> {commits, accepted, complete}


def block_summary(h):
    bh = rpc(MAIN, "getblockhash", h)
    b = rpc(MAIN, "getblock", bh, 2)
    outs = [o for o in b["tx"][0]["vout"] if o["value"] > 0]
    best = max(outs, key=lambda o: o["value"]) if outs else None
    return {"hash": bh, "time": b["time"], "diff": b["difficulty"], "ntx": len(b["tx"]), "size": b["size"],
            "work": int(b["chainwork"], 16), "miner": best["scriptPubKey"].get("address") if best else None,
            "reward": sum(o["value"] for o in outs)}


def refresh_chain(tip):
    global chain
    new = {}
    for h in range(tip, max(-1, tip - HISTORY - SPEED_WIN - 1), -1):   # extra blocks so every chart point has its history
        old = chain.get(h)
        if old and tip - h >= 6:
            new[h] = old
            continue
        if old and old["hash"] == rpc(MAIN, "getblockhash", h):
            new[h] = old
            continue
        new[h] = block_summary(h)
    chain = new


def refresh_rounds(cur):
    global rounds
    new = {}
    for e in range(cur, max(-1, cur - 30), -1):
        old = rounds.get(e)
        if old and old["complete"]:
            new[e] = old
            continue
        try:
            t = rpc(MAIN, "gettraininginfo", e)
        except Exception:
            continue
        new[e] = {"commits": len(t["commits"]), "accepted": len(t["accepted"]), "complete": t["complete"]}
    rounds = new


def refresh():
    """Main network only: the test network's peers are still piped through, but the site doesn't show it."""
    net = MAIN
    try:
        info = rpc(net, "getblockchaininfo")
        tip = rpc(net, "getblockheader", info["bestblockhash"])
        s = {
            "height": info["blocks"], "tip": info["bestblockhash"], "tip_time": tip["time"],
            "difficulty": info["difficulty"], "peers": rpc(net, "getconnectioncount"),
            "guesses_per_s": rpc(net, "getnetworkhashps", SPEED_WIN), "updated": int(time.time()),
            "size_on_disk": info.get("size_on_disk"), "chainwork": info.get("chainwork"),
        }
        try:
            mp = rpc(net, "getmempoolinfo")
            s["mempool"] = {"txs": mp["size"], "bytes": mp["bytes"]}
            s["txcount"] = rpc(net, "getchaintxstats").get("txcount")
            ni = rpc(net, "getnetworkinfo")
            s["version"] = ni.get("subversion")
        except Exception:
            pass
        try:
            t = rpc(net, "gettraininginfo")
            s["training"] = {"round": t["epoch"], "first_height": t["first_height"],
                             "length": t["length"], "commits": len(t["commits"]),
                             "accepted": len(t["accepted"]), "model": t["base_model"],
                             "model_parts": t.get("base_merged_from"),
                             "schedule": t.get("schedule"), "rule": t.get("schedule_rule"),
                             "version": t.get("version", 1)}
        except Exception:
            pass
        stats["main"] = s
    except Exception:
        stats.pop("main", None)
        return
    try:
        refresh_chain(s["height"])
        if s.get("training"):
            refresh_rounds(s["training"]["round"])
    except Exception:
        pass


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
header nav a{margin-left:18px;color:var(--ink);text-decoration:none} header nav a:hover{color:var(--accent)}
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
  .cards{grid-template-columns:1fr} .fcols{grid-template-columns:1fr}}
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
.txf{border-top:1px solid var(--rule);padding:14px 0 6px}
.txh{display:flex;flex-wrap:wrap;gap:10px;align-items:baseline;margin-bottom:6px} .txh .note{margin-left:auto;font-style:normal}
.flow{display:grid;grid-template-columns:1fr 28px 1fr;gap:10px;font-size:14px}
.flow h5{margin:0 0 4px;font:600 11px ui-sans-serif,system-ui,sans-serif;letter-spacing:.07em;text-transform:uppercase;color:var(--soft)}
.flow>div{min-width:0} .flow ul{list-style:none;margin:0;padding:0} .flow li{display:flex;justify-content:space-between;gap:12px;padding:2px 0} .flow li span{min-width:0;overflow-wrap:anywhere}
.flow li b{font:500 13px ui-monospace,monospace;white-space:nowrap} .flow .arrow{color:var(--soft);padding-top:18px}
@media (max-width:760px){.flow{grid-template-columns:1fr} .flow .arrow{display:none}}
td.pos{color:#3f6212} td.neg{color:#991b1b} .nowrap{white-space:nowrap} .scrollx{overflow-x:auto}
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
header nav a.on{color:var(--accent);box-shadow:inset 0 -2px 0 var(--accent);padding-bottom:4px}
a.brand{color:inherit;text-decoration:none}
section.first{padding-top:8px}
.figs+.figs{border-top:0}
h4.sub{font:600 13px/1 ui-sans-serif,system-ui,sans-serif;letter-spacing:.1em;text-transform:uppercase;color:var(--soft);margin:0 0 12px}
.cards{display:grid;grid-template-columns:repeat(3,1fr);border-top:1px solid var(--ink);border-left:1px solid var(--rule)}
a.card{display:block;padding:18px 20px 20px;border-right:1px solid var(--rule);border-bottom:1px solid var(--rule);color:var(--ink);text-decoration:none}
a.card:hover{background:#ebe6da} a.card b{display:block;font-size:22px;margin-bottom:4px}
a.card span{display:block;color:var(--soft);font-size:15px} a.card em{display:block;margin-top:10px;font:13px ui-monospace,"SF Mono",Menlo,monospace;color:var(--accent);font-style:normal}
figure.chartbox{margin:0 0 28px;min-width:0}
figure.chartbox figcaption{display:flex;flex-wrap:wrap;align-items:baseline;gap:4px 12px;margin-bottom:6px}
figure.chartbox figcaption b{font-size:19px} figure.chartbox figcaption span{color:var(--soft);font:13px ui-sans-serif,system-ui,sans-serif}
svg.chart{width:100%;height:auto;display:block}
svg.chart .grid{stroke:var(--rule);stroke-width:1} svg.chart .ax{font:11px ui-sans-serif,system-ui,sans-serif;fill:var(--soft)}
svg.chart .bar{fill:var(--accent)} svg.chart .bar2{fill:#b9b09c}
svg.chart .hitbox{fill:transparent} svg.chart .hit:hover .bar{fill:#7c2d12} svg.chart .hit:hover .hitbox{fill:rgba(22,20,15,.05)}
svg.chart .line{fill:none;stroke:var(--accent);stroke-width:2;stroke-linejoin:round}
svg.chart .area{fill:var(--accent);fill-opacity:.08}
svg.chart .dot{fill:var(--accent);stroke:var(--paper);stroke-width:2;opacity:0} svg.chart .hit:hover .dot{opacity:1}
svg.chart .ref{stroke:var(--ink);stroke-width:1;stroke-dasharray:4 3} svg.chart .refl{fill:var(--ink)}
svg.chart .now{fill:var(--ink);stroke:var(--paper);stroke-width:2}
.legend{font:13px ui-sans-serif,system-ui,sans-serif;color:var(--soft)} .legend i{display:inline-block;width:10px;height:10px;border-radius:2px;margin:0 4px 0 10px;vertical-align:-1px}
.legend i.k1{background:var(--accent)} .legend i.k2{background:#b9b09c}
details{font:13px ui-sans-serif,system-ui,sans-serif;margin-top:6px} details summary{cursor:pointer;color:var(--soft)}
.tscroll{max-height:280px;overflow:auto;margin-top:6px}
.progress{position:relative;height:10px;background:#e4ded0;margin:14px 0 10px;border-radius:5px}
.progress i{position:absolute;left:0;top:0;bottom:0;background:var(--accent);border-radius:5px}
.progress b{position:absolute;top:-4px;bottom:-4px;width:2px;background:var(--ink)}
.share{display:inline-block;width:120px;height:8px;background:#e4ded0;border-radius:4px;margin-right:10px;vertical-align:0;overflow:hidden}
.share i{display:block;height:100%;background:var(--accent)} td.sharecell{white-space:nowrap}
.fcols{display:grid;grid-template-columns:1fr 1.4fr 1.4fr;gap:28px} footer b{color:var(--ink)}
footer a{color:var(--soft)}
.pager{display:flex;justify-content:space-between;font:14px ui-sans-serif,system-ui,sans-serif;margin:0 0 20px}
#menu{position:absolute;opacity:0;width:1px;height:1px;pointer-events:none}
.burger{display:none;cursor:pointer;padding:8px;margin:-8px -8px -8px 0;line-height:0}
.burger svg{width:24px;height:24px;stroke:var(--ink);stroke-width:2;stroke-linecap:round}
.burger .x{display:none} #menu:checked~.burger .bars{display:none} #menu:checked~.burger .x{display:inline}
#menu:focus-visible~.burger{outline:2px solid var(--accent);outline-offset:2px}
@media (max-width:1040px){header{flex-wrap:wrap} .burger{display:block}
  header nav{display:none;width:100%;flex-direction:column;margin-top:14px;border-top:1px solid var(--rule)}
  #menu:checked~nav{display:flex}
  header nav a{margin:0;padding:15px 2px;border-bottom:1px solid var(--rule);font-size:14px}
  header nav a:last-child{border-bottom:0}
  header nav a.on{box-shadow:inset 3px 0 0 var(--accent);padding:15px 2px 15px 12px}}
@media (max-width:760px){.cards,.fcols{grid-template-columns:1fr}}
@media (min-width:761px) and (max-width:980px){.cards{grid-template-columns:1fr 1fr}}
div.cmd{background:var(--ink);color:var(--paper);margin:8px 0 18px}
div.cmd .bar{display:flex;justify-content:flex-end;padding:6px 6px 0}
pre.cmd{margin:0;padding:12px 16px 14px;overflow-x:auto;font:14px/1.55 ui-monospace,"SF Mono",Menlo,monospace;white-space:pre}
div.cmd .bar + pre.cmd{padding-top:2px}
pre.cmd code{background:none;padding:0;color:inherit}
button.copy{font:600 12px/1 ui-sans-serif,system-ui,sans-serif;letter-spacing:.05em;text-transform:uppercase;
  background:var(--paper);color:var(--ink);border:0;padding:7px 10px;cursor:pointer}
button.copy:hover{background:var(--accent);color:var(--paper)}
.guide h3{margin-top:8px} .guide h4{font:600 15px ui-sans-serif,system-ui,sans-serif;margin:26px 0 4px}
.guide h4 span{color:var(--accent);font-family:ui-monospace,monospace;margin-right:8px}
.oslinks{display:flex;flex-wrap:wrap;gap:0;border:1px solid var(--ink);margin:22px 0 0}
.oslinks a{flex:1;min-width:140px;padding:12px 16px;color:var(--ink);text-decoration:none;border-left:1px solid var(--ink);
  font:600 14px ui-sans-serif,system-ui,sans-serif} .oslinks a:first-child{border-left:0}
.oslinks a:hover{background:var(--ink);color:var(--paper)} .oslinks a span{display:block;font-weight:400;opacity:.7;font-size:12px}
table.trouble td{vertical-align:top} table.trouble td:first-child{width:38%}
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


def model_pieces(fp):
    """[(piece hash, size)] if file fp is a piece index (checkpoints over 100 MiB, e.g. tok-t2), else None."""
    size = model_file(fp)
    if not size or size % 36 or size > 64 * 36:
        return None
    idx = open(model_path(fp), "rb").read()
    return [(idx[i:i + 32].hex(), int.from_bytes(idx[i + 32:i + 36], "little")) for i in range(0, len(idx), 36)]


def model_download(fp, label="Download", parts=None):
    pieces = model_pieces(fp)
    if pieces:     # a big checkpoint: its pieces, joined in order, are the checkpoint
        links = " ".join(model_download(h, f"Piece {i + 1}") for i, (h, _) in enumerate(pieces))
        return (f'<span class=note>{sum(n for _, n in pieces) / 1e6:.0f} MB in {len(pieces)} pieces; join them in '
                f'order (<code>cat</code>) to get the checkpoint. The fingerprint is the SHA256 of the piece list '
                f'(<code>ptrain.index_bytes</code>).</span><br>{links}')
    if parts:      # a merged model: the exact average of these checkpoints (trainers build it themselves)
        links = " ".join(model_download(x, f"Part {i + 1}") for i, x in enumerate(parts))
        return (f'<span class=note>The exact average of {len(parts)} trainers&rsquo; checkpoints (merged; this name '
                f'is not a file). Average them with <code>ptrain.merge()</code>.</span><br>{links}')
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
            f'<p class=mono>{fp}</p>{model_download(fp, "Download current model", t.get("model_parts"))}'
            f'<p class=note>Raw integer weights (byte models byte-v1 to byte-v5, ~410k to ~24M weights, then the '
            f'transformers tok-t1, ~17M, and tok-t2, ~126M); its SHA256 is the fingerprint '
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
    if sc.get("active") is False:
        ph = sc.get("phase", 0)
        h = rule.get("model2_height" if ph < 4 else "ladder_height" if ph < 7 else "transformer_height" if ph < 8
                     else "tokt2_height")
        return (f'{html.escape(sc["name"])} &middot; the last model is done; the next one starts training at block '
                f'{h:,}' if h else f'{html.escape(sc["name"])} &middot; waiting for its upgrade to activate')
    return (f'{html.escape(sc["name"])} &middot; {sc["scored_rounds"]} scored round{"s" if sc["scored_rounds"] != 1 else ""}, '
            f'{sc["rounds_without_progress"]} without progress (moves on after {rule.get("min_rounds", "?")}+ rounds and '
            f'{rule.get("patience", "?")} in a row without progress)')


# ---------------------------------------------------------------- site pages (main network only)
NAV = [("/", "Home"), ("/about", "The coin"), ("/training", "Training"), ("/mine", "Mine"), ("/network", "Network"),
       ("/explorer", "Explorer"), ("/trade", "Trade"), ("/get-wallet", "Wallet"), ("/api", "API")]
PAGES = {}                    # path -> function returning the page HTML
HALVING = 1_050_000
REWARD = 10
TARGET = 120                  # seconds a block


def layout(title, body, active="", refresh=False, wide_title=None, script=False):
    nav = "".join(f'<a href="{u}"{" class=on" if u == active else ""}>{n}</a>' for u, n in NAV)
    meta = "<meta http-equiv=refresh content=60>" if refresh else ""
    return f"""<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>{html.escape(wide_title or title + " · Shbeeb Coin")}</title>
<meta name=description content="Shbeeb Coin (SHBC): a GPU-mined, Bitcoin-style currency whose miners also train an open AI model together. Wallets, explorer, mining guide.">{meta}
<link rel=canonical href="{COIN_SITE}{PAGE_PATH.get()}"><meta property=og:type content=website><meta property=og:site_name content="Shbeeb Coin">
<meta property=og:title content="{html.escape(wide_title or title + " · Shbeeb Coin")}"><meta property=og:url content="{COIN_SITE}{PAGE_PATH.get()}">
<meta property=og:description content="A GPU-mined currency whose miners train an open AI model together."><meta name=twitter:card content=summary_large_image>
<meta property=og:image content="{COIN_SITE}/og.png"><meta property=og:image:width content=1200><meta property=og:image:height content=630>
<meta property=og:image:alt content="Shbeeb Coin: GPU mining that trains an open AI model"><link rel=icon type=image/png href="/favicon.png"><link rel=apple-touch-icon href="/apple-touch-icon.png">{JSONLD if PAGE_PATH.get() == "/" else ""}
<style>{CSS}</style></head><body><div class=wrap>
<header><a class=brand href="/">{COIN_SVG.format(cells=COIN_CELLS)}Shbeeb Coin</a><input type=checkbox id=menu aria-label="Open menu"><label for=menu class=burger aria-hidden=true><svg class=bars viewBox="0 0 24 24"><path d="M3 6h18M3 12h18M3 18h18"/></svg><svg class=x viewBox="0 0 24 24"><path d="M5 5l14 14M19 5L5 19"/></svg></label><nav>{nav}</nav></header>
{body}
<footer><div class=fcols><div><b>Shbeeb Coin</b><br>Experimental software without a security review. SHBC has no
promised value; mine it because it's interesting.</div><div><b>Site</b><br>{" &middot; ".join(f'<a href="{u}">{n}</a>' for u, n in NAV)}</div>
<div><b>This server</b><br>A seed node: an ordinary Shbeeb node that new nodes contact first. Main network only.
Numbers update every 20 seconds. <a href="/api/status">JSON</a></div>
<div><b>Also from Shbeeb</b><br><a href="https://sloanshbeeb.com/ai.html">Shbeeb AI</a> (spend SHBC on AI credits) &middot;
<a href="https://shbeebpool.com/">Shbeeb Pool</a> (Bitcoin mining) &middot; <a href="https://github.com/shbeebsloan-cyber/shbeeb-chain">Source code</a><br><br><b>Community</b><br><a href="https://discord.gg/hmAFEsrgeq">Join the Shbeeb Coin Discord</a>: mining and training help, live blocks, an AI helper &middot; <a href="https://x.com/shbeeb_coin">Follow @shbeeb_coin on X</a> &middot; <a href="https://bitcointalk.org/index.php?topic=5602609.0">Bitcointalk [ANN] thread</a></div></div></footer>
</div>{'<script src="/copy.js?v=2" defer></script>' if script else ""}</body></html>"""


def page_route(path, active=None, refresh=False):
    def deco(fn):
        PAGES[path] = (fn, active or path, refresh)
        return fn
    return deco


# ---- numbers

def blocks_asc():
    return sorted(chain)


def intervals(n):
    """[(height, seconds since the previous block)] for the newest n blocks, oldest first."""
    c = chain
    hs = [h for h in sorted(c)[-n:] if h - 1 in c]
    return [(h, c[h]["time"] - c[h - 1]["time"]) for h in hs]


def rolling_speed(win=SPEED_WIN):
    c = chain
    out = []
    for h in sorted(c)[-HISTORY:]:
        if h - win in c:
            dt = max(1, c[h]["time"] - c[h - win]["time"])
            out.append((h, (c[h]["work"] - c[h - win]["work"]) / dt))
    return out


def avg_interval(n):
    iv = intervals(n)
    if len(iv) < 2:
        return None
    hs = [h for h, _ in iv]
    c = chain
    return (c[hs[-1]]["time"] - c[hs[0] - 1]["time"]) / len(iv)


_since = {"key": None, "v": None}


def blocks_since(seconds):
    """Blocks mined in the last `seconds`. The cached chain only reaches back HISTORY blocks, so when blocks come
    faster than two minutes the answer is found on the node: the first height whose time is inside the window."""
    now = time.time()
    c = dict(chain)
    if not c:
        return 0
    tip = max(c)
    if c[min(c)]["time"] < now - seconds:
        return sum(1 for v in c.values() if now - v["time"] <= seconds)
    key = (tip, int(now // 60))
    if _since["key"] == key:
        return _since["v"]
    t = lambda h: c[h]["time"] if h in c else rpc(MAIN, "getblockheader", rpc(MAIN, "getblockhash", h))["time"]
    lo, hi = 0, min(c)
    try:
        return _since_search(t, lo, hi, now, seconds, tip, key)
    except Exception:
        return None


def _since_search(t, lo, hi, now, seconds, tip, key):
    """Binary search for the first block inside the window. Block times aren't strictly ordered, so this finds a
    boundary good to a block or two."""
    while lo < hi:
        mid = (lo + hi) // 2
        if now - t(mid) <= seconds:
            hi = mid
        else:
            lo = mid + 1
    _since.update(key=key, v=tip - lo + 1)
    return tip - lo + 1


def issued_sats(height):
    """Coins created by blocks 1..height (the genesis output can't be spent)."""
    total, h, era = 0, height, 0
    start = 1
    while start <= h and era < 64:
        end = min(h, (era + 1) * HALVING - 1)
        total += (end - start + 1) * ((REWARD * COIN) >> era)
        start, era = (era + 1) * HALVING, era + 1
    return total


def cap_sats():
    return issued_sats(64 * HALVING)


def subsidy(height):
    return (REWARD * COIN) >> (height // HALVING)


# ---------------------------------------------------------------- supply (plain numbers for CoinGecko / CoinMarketCap)
SUPPLY_TTL = 300                      # seconds an answer is cached
_supply = {"t": 0, "v": None}
_supply_lock = threading.Lock()


def sats_str(sats):
    """Whole coins as a bare decimal number, no trailing zeros: 32990, 20999989.8635."""
    whole, frac = divmod(int(sats), COIN)
    return f"{whole}.{frac:08d}".rstrip("0").rstrip(".")


def supply_info():
    """Circulating = value of every unspent coin per the node (unclaimed trainer pay and the unspendable genesis
    output aren't in the UTXO set). Falls back to the issuance schedule if the node can't answer."""
    with _supply_lock:
        if _supply["v"] and time.time() - _supply["t"] < SUPPLY_TTL:
            return _supply["v"]
        try:
            u = rpc(MAIN, "gettxoutsetinfo", "none")
            sats, height, how = round(u["total_amount"] * COIN), u["height"], "utxo set (gettxoutsetinfo)"
        except Exception:
            height = stats.get("main", {}).get("height") or max(chain, default=0)
            sats, how = issued_sats(height), "issuance schedule (node unavailable)"
        v = {"height": height, "circulating": sats_str(sats), "total": sats_str(sats), "max": sats_str(cap_sats()),
             "unit": "SHBC", "method": how, "updated": int(time.time())}
        _supply.update(t=time.time(), v=v)
        return v


def circ_sats(height):
    """Coins that exist right now, per the node's UTXO set (cached; refreshed in the background so pages never wait).
    Differs from the schedule: training deposits leave circulation until refunded, and unclaimed trainer pay is never
    created. Falls back to the schedule until the first answer arrives."""
    v = _supply["v"]
    if not v or time.time() - _supply["t"] >= SUPPLY_TTL:
        if not _supply_lock.locked():
            threading.Thread(target=supply_info, daemon=True).start()
    if v and v["method"].startswith("utxo"):
        return int(round(float(v["circulating"]) * COIN))
    return issued_sats(height)


GENESIS_TIME = 1796603400            # mainnet genesis block time; ASERT keeps block N near GENESIS_TIME + N * TARGET


def sched_note(h, tip_time):
    """How far the chain is from its two-minute schedule, in words."""
    if not tip_time:
        return ''
    ahead = GENESIS_TIME + h * TARGET - tip_time
    if abs(ahead) < 3600:
        return 'Right now it is on schedule.'
    if ahead > 0:
        return (f'Right now the chain is {dur(ahead)} ahead of schedule because hash power grew fast; '
                'difficulty keeps rising until blocks slow down and it is back on schedule.')
    return f'Right now the chain is {dur(-ahead)} behind schedule; difficulty keeps falling until it catches up.'


def dur(s):
    s = int(s)
    if s < 120:
        return f"{s} s"
    if s < 7200:
        return f"{s // 60} min"
    if s < 172800:
        return f"{s / 3600:.1f} h"
    if s < 2 * 365 * 86400:
        return f"{s / 86400:,.0f} days"
    return f"{s / 31557600:.1f} years"


def short_addr(a):
    return (a[:10] + "…" + a[-6:]) if a and len(a) > 20 else (a or "?")


# ---- charts: server-drawn SVG (pages run no scripts). Hover shows each mark's <title>; every chart has a table view.

def nice(v):
    if v <= 0:
        return 1
    e = 10 ** math.floor(math.log10(v))
    for m in (1, 2, 2.5, 5, 10):
        if v <= m * e:
            return m * e
    return 10 * e


W, H, PL, PR, PT, PB = 640, 210, 52, 8, 10, 22


def axes(top, fmt, xlabels):
    out = []
    for f in (0, .5, 1):
        y = PT + (H - PT - PB) * (1 - f)
        out.append(f'<line class=grid x1={PL} x2={W - PR} y1="{y:.1f}" y2="{y:.1f}"/>'
                   f'<text class=ax x={PL - 6} y="{y + 4:.1f}" text-anchor=end>{html.escape(fmt(top * f))}</text>')
    for frac, label in xlabels:
        x = PL + (W - PL - PR) * frac
        anchor = "start" if frac < .05 else "end" if frac > .95 else "middle"
        out.append(f'<text class=ax x="{x:.1f}" y={H - 5} text-anchor={anchor}>{html.escape(label)}</text>')
    return "".join(out)


def svg_bars(vals, tips, fmt, xlabels, ref=None, ref_label="", stack=None):
    """Bars oldest-first. stack: optional second list drawn as the bottom part of each bar (e.g. accepted of commits)."""
    if not vals:
        return '<p class=note>Not enough blocks yet.</p>'
    top = nice(max(max(vals), ref or 0))
    n = len(vals)
    pw, ph = W - PL - PR, H - PT - PB
    bw = pw / n
    gap = 2 if bw > 6 else .6
    out = [axes(top, fmt, xlabels)]
    for i, v in enumerate(vals):
        x = PL + i * bw
        parts = [(stack[i], "bar"), (v - stack[i], "bar2")] if stack else [(v, "bar")]
        y0 = PT + ph
        rects = []
        for part, cls in parts:
            hh = ph * min(part, top) / top
            if hh <= 0:
                continue
            rects.append(f'<rect class={cls} x="{x + gap / 2:.1f}" y="{y0 - hh:.1f}" width="{max(bw - gap, .6):.1f}" '
                         f'height="{hh:.1f}" rx="{min(2, bw / 4):.1f}"/>')
            y0 -= hh + (1 if stack else 0)
        out.append(f'<g class=hit><title>{html.escape(tips[i])}</title><rect class=hitbox x="{x:.1f}" y={PT} '
                   f'width="{bw:.1f}" height="{ph}"/>{"".join(rects)}</g>')
    if ref:
        y = PT + ph * (1 - ref / top)
        out.append(f'<line class=ref x1={PL} x2={W - PR} y1="{y:.1f}" y2="{y:.1f}"/>'
                   f'<text class="ax refl" x={W - PR - 4} y="{y - 5:.1f}" text-anchor=end>{html.escape(ref_label)}</text>')
    return f'<svg class=chart viewBox="0 0 {W} {H}" role=img>{"".join(out)}</svg>'


def svg_line(vals, tips, fmt, xlabels, mark=None, floor0=True):
    if len(vals) < 2:
        return '<p class=note>Not enough blocks yet.</p>'
    top = nice(max(vals))
    n = len(vals)
    pw, ph = W - PL - PR, H - PT - PB
    pts = [(PL + pw * i / (n - 1), PT + ph * (1 - min(v, top) / top)) for i, v in enumerate(vals)]
    line = " ".join(f"{x:.1f},{y:.1f}" for x, y in pts)
    area = f"{PL},{PT + ph} {line} {W - PR},{PT + ph}"
    out = [axes(top, fmt, xlabels), f'<polygon class=area points="{area}"/><polyline class=line points="{line}"/>']
    step = pw / (n - 1)
    for i, (x, y) in enumerate(pts):
        out.append(f'<g class=hit><title>{html.escape(tips[i])}</title><rect class=hitbox x="{x - step / 2:.1f}" y={PT} '
                   f'width="{step:.1f}" height="{ph}"/><circle class=dot cx="{x:.1f}" cy="{y:.1f}" r="4"/></g>')
    if mark is not None:
        x, y = pts[mark]
        out.append(f'<circle class=now cx="{x:.1f}" cy="{y:.1f}" r="5"/><text class="ax refl" x="{x + 10:.1f}" '
                   f'y="{y + 4:.1f}">now</text>' if mark == 0 else
                   f'<circle class=now cx="{x:.1f}" cy="{y:.1f}" r="5"/><text class="ax refl" x="{x + 8:.1f}" '
                   f'y="{y - 8:.1f}">now</text>')
    return f'<svg class=chart viewBox="0 0 {W} {H}" role=img>{"".join(out)}</svg>'


def downsample(rows, n=180):
    """Average consecutive rows down to at most n points: [(label_row, value)]."""
    if len(rows) <= n:
        return rows
    k = math.ceil(len(rows) / n)
    return [(rows[i + len(rows[i:i + k]) - 1][0], sum(v for _, v in rows[i:i + k]) / len(rows[i:i + k]))
            for i in range(0, len(rows), k)]


def figure(title, sub, svg, head, rows, legend=""):
    table = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return (f'<figure class=chartbox><figcaption><b>{title}</b><span>{sub}</span>{legend}</figcaption>{svg}'
            f'<details><summary>Show as table</summary><div class=tscroll><table class=list><tr>'
            f'{"".join(f"<th>{h}</th>" for h in head)}</tr>{table}</table></div></details></figure>')


def ago_label(t):
    return "now" if time.time() - t < 90 else ago(t) + " ago"


def fmt_secs(v):
    return f"{v / 60:.0f} min" if v >= 600 else f"{v:.0f} s"


def chart_intervals(n=120):
    iv = intervals(n)
    if not iv:
        return figure("Time between blocks", "waiting for blocks", "", [], [])
    c = chain
    vals = [s for _, s in iv]
    tips = [f"Block {h:,}: {fmt_secs(s)} after the one before" for h, s in iv]
    xl = [(0, f"#{iv[0][0]:,}"), (1, f"#{iv[-1][0]:,}")]
    avg = sum(vals) / len(vals)
    svg = svg_bars(vals, tips, fmt_secs, xl, ref=TARGET, ref_label="target 2 min")
    return figure("Time between blocks", f"last {len(iv)} blocks &middot; average {fmt_secs(avg)}", svg,
                  ["Block", "Seconds", "Mined"], [(f'<a href="/block/{h}">{h:,}</a>', s, ago_label(c[h]["time"]))
                                                  for h, s in reversed(iv)])


def chart_speed():
    rs = downsample(rolling_speed())
    if len(rs) < 2:
        return figure("Network speed", "waiting for blocks", "", [], [])
    c = chain
    vals = [v for _, v in rs]
    tips = [f"Up to block {h:,}: {fmt_speed(v)} guesses/s" for h, v in rs]
    xl = [(0, ago_label(c[rs[0][0]]["time"])), (1, "now")]
    return figure("Network speed", f"guesses per second, averaged over {SPEED_WIN} blocks", svg_line(vals, tips, fmt_speed, xl),
                  ["Up to block", "Guesses/s"], [(f"{h:,}", fmt_speed(v)) for h, v in reversed(rs)])


def chart_difficulty():
    c = chain
    rows = downsample([(h, c[h]["diff"]) for h in sorted(c)[-HISTORY:]])
    if len(rows) < 2:
        return figure("Difficulty", "waiting for blocks", "", [], [])
    vals = [v for _, v in rows]
    tips = [f"Block {h:,}: difficulty {v:.6g}" for h, v in rows]
    xl = [(0, ago_label(c[rows[0][0]]["time"])), (1, "now")]
    return figure("Difficulty", "retuned every block (ASERT)", svg_line(vals, tips, lambda v: f"{v:.3g}", xl),
                  ["Block", "Difficulty"], [(f"{h:,}", f"{v:.6g}") for h, v in reversed(rows)])


def chart_txs(n=120):
    c = chain
    hs = sorted(c)[-n:]
    if not hs:
        return figure("Transactions per block", "waiting for blocks", "", [], [])
    vals = [c[h]["ntx"] - 1 for h in hs]
    tips = [f"Block {h:,}: {c[h]['ntx'] - 1} transaction{'s' if c[h]['ntx'] != 2 else ''} besides the reward, {c[h]['size']:,} bytes"
            for h in hs]
    xl = [(0, f"#{hs[0]:,}"), (1, f"#{hs[-1]:,}")]
    return figure("Transactions per block", f"last {len(hs)} blocks &middot; {sum(vals):,} besides block rewards",
                  svg_bars(vals, tips, lambda v: f"{v:.0f}", xl),
                  ["Block", "Transactions", "Bytes"], [(f'<a href="/block/{h}">{h:,}</a>', c[h]["ntx"] - 1, f'{c[h]["size"]:,}')
                                                       for h in reversed(hs)])


def chart_supply(height):
    years = [i / 4 for i in range(0, 4 * 40 + 1)]
    blocks_per_year = 31557600 / TARGET
    vals = [issued_sats(int(y * blocks_per_year)) / COIN for y in years]
    now_y = height / blocks_per_year
    mark = min(range(len(years)), key=lambda i: abs(years[i] - now_y))
    tips = [f"{2026 + y:.0f} (year {y:g}): {v:,.0f} SHBC" for y, v in zip(years, vals)]
    xl = [(0, "2026"), (.25, "2036"), (.5, "2046"), (.75, "2056"), (1, "2066")]
    fmt = lambda v: f"{v / 1e6:.0f}M" if v >= 1e6 else f"{v:,.0f}"
    return figure("Supply over time", "coins in existence, if blocks keep a two-minute pace",
                  svg_line(vals, tips, fmt, xl, mark=mark), ["Year", "SHBC"],
                  [(f"{2026 + y:.0f}", f"{v:,.0f}") for y, v in zip(years[::4], vals[::4])])


def chart_rounds():
    rs = sorted(rounds)
    if not rs:
        return figure("Trainers per round", "no rounds yet", "", [], [])
    vals = [rounds[e]["commits"] for e in rs]
    acc = [min(rounds[e]["accepted"], rounds[e]["commits"]) for e in rs]
    tips = [f"Round {e}: {rounds[e]['commits']} committed, {rounds[e]['accepted']} accepted"
            f"{'' if rounds[e]['complete'] else ' (in progress)'}" for e in rs]
    xl = [(0, f"round {rs[0]}"), (1, f"round {rs[-1]}")]
    legend = ('<span class=legend><i class=k1></i>accepted <i class=k2></i>not accepted</span>')
    return figure("Trainers per round", f"last {len(rs)} rounds", svg_bars(vals, tips, lambda v: f"{v:.0f}", xl, stack=acc),
                  ["Round", "Committed", "Accepted", "State"],
                  [(f'<a href="/round/{e}">{e}</a>', rounds[e]["commits"], rounds[e]["accepted"],
                    "finished" if rounds[e]["complete"] else "in progress") for e in reversed(rs)], legend)


def top_miners(n=10):
    c = chain
    hs = [h for h in sorted(c)[-HISTORY:] if h > 0]      # the genesis block pays no one
    counts = {}
    for h in hs:
        a = c[h]["miner"]
        counts[a] = counts.get(a, 0) + 1
    total = len(hs) or 1
    rows = []
    for i, (a, k) in enumerate(sorted(counts.items(), key=lambda kv: -kv[1])[:n]):
        who = f'<a class=mono href="/address/{html.escape(a)}">{html.escape(short_addr(a))}</a>' if a else "unknown"
        rows.append(f'<tr><td class=num>{i + 1}</td><td>{who}</td><td class=num>{k:,}</td>'
                    f'<td class=sharecell><span class=share><i style="width:{100 * k / total:.1f}%"></i></span>'
                    f'{100 * k / total:.1f}%</td></tr>')
    return (f'<table class=list><tr><th class=num>#</th><th>Paid to</th><th class=num>Blocks</th><th>Share</th></tr>'
            f'{"".join(rows) or "<tr><td colspan=4 class=note>No blocks yet.</td></tr>"}</table>'
            f'<p class=note>Last {len(hs):,} blocks, grouped by the address that got the largest coinbase output '
            f'(a pool shows up as one address).</p>')


def figs(items):
    return "<div class=figs>" + "".join(f"<div><b>{v}</b><span>{k}</span></div>" for v, k in items) + "</div>"


def latest_blocks(n=8):
    c = chain
    hs = sorted(c)[-n:][::-1]
    who = lambda a: f'<a href="/address/{html.escape(a)}">{html.escape(short_addr(a))}</a>' if a else "?"
    rows = "".join(f'<tr><td><a href="/block/{h}">{h:,}</a></td><td>{ago_label(c[h]["time"])}</td>'
                   f'<td class=num>{c[h]["ntx"]}</td><td class=mono>{who(c[h]["miner"])}</td></tr>'
                   for h in hs)
    return (f'<table class=list><tr><th>Block</th><th>Mined</th><th class=num>Txs</th><th>Paid to</th></tr>{rows}</table>'
            f'<p><a href="/explorer">All blocks in the explorer &rarr;</a></p>')


STARTING = "<p class=note>The node is starting up; live numbers appear in a moment.</p>"


# ---- pages

@page_route("/", refresh=True)
def page_home():
    m = stats.get("main")
    if m:
        hero = figs([(f"{m['height']:,}", "blocks"), (f"{circ_sats(m['height']) // COIN:,}", "SHBC in circulation"),
                     (fmt_speed(m["guesses_per_s"]), f"guesses / sec, last {SPEED_WIN} blocks"), (ago(m["tip_time"]), "since last block")])
        t = m.get("training")
        tr = (f"Round {t['round']:,}: {t['commits']} trainer{'s' if t['commits'] != 1 else ''} so far" if t else "Every 60 blocks")
        avg = avg_interval(60)
        cards = [("/about", "The coin", "Rules, supply and the halving schedule.",
                  f"{circ_sats(m['height']) / cap_sats() * 100:.3f}% of all SHBC in circulation"),
                 ("/training", "Proof of training", "How miners pay for an open AI model.", tr),
                 ("/mine", "Start mining", "One download for Mac, Windows or Linux.", f"difficulty {m['difficulty']:.4g}"),
                 ("/network", "Network", "Charts of speed, difficulty and block times.",
                  f"average block {fmt_secs(avg)} lately" if avg else "live charts"),
                 ("/explorer", "Explorer", "Every block, transaction and address.", f"tip {m['tip'][:12]}…"),
                 ("/get-wallet", "Wallet &amp; exchange", "Hold six coins; swap SHBC peer to peer.", "web, Mac and Windows")]
        live = (f'<section><h2>Live</h2><div class=cols>{chart_intervals(60)}<div><h4 class=sub>Latest blocks</h4>'
                f'{latest_blocks(6)}</div></div></section>')
    else:
        hero, cards, live = STARTING, [], ""
    grid = "".join(f'<a class=card href="{u}"><b>{t}</b><span>{d}</span><em>{x}</em></a>' for u, t, d, x in cards)
    links = download_links() or "<p class=note>Downloads are being rebuilt; check back shortly.</p>"
    body = f"""<div class=hero><div>
<h1>Mining that <em>teaches</em>.</h1>
<p class=lede>Shbeeb Coin (SHBC) is a Bitcoin-style currency mined on ordinary graphics cards. The work that
secures it is the same matrix math AI models run on, and part of every block reward goes to people who
train the network's shared model.</p></div>
{COIN_SVG.format(cells=COIN_CELLS)}</div>
{hero}
{live}
<section><h2>Explore</h2><div class=cards>{grid}</div></section>
<section id=mine><h2>Start mining</h2><h3>One download, a few minutes.</h3><div class=dls>{links}</div>
<p class=note>Step by step, hardware and the pool: <a href="/mine">the mining page</a>.</p></section>
<section id=wallet><h2>Wallet &amp; exchange</h2><div class=dls>{wallet_links()}</div>
<p class=note>What it holds and how swaps work: <a href="/get-wallet">the wallet page</a>.</p></section>"""
    return layout("Shbeeb Coin (SHBC)", body, "/", True, "Shbeeb Coin (SHBC)")


@page_route("/about")
def page_about():
    m = stats.get("main") or {}
    h = m.get("height", 0)
    nxt = (h // HALVING + 1) * HALVING
    left = nxt - h
    issued = circ_sats(h)
    supply = (figs([(f"{issued // COIN:,}", "SHBC in circulation"), (f"{issued / cap_sats() * 100:.3f}%", "of the 21M cap"),
                    (f"{subsidy(h) / COIN:g}", "SHBC a block now"), (f"{left:,}", "blocks to next halving")])
              + f'<div class=progress title="{issued / cap_sats() * 100:.3f}% issued"><i style="width:{max(.4, issued / cap_sats() * 100):.2f}%"></i></div>'
              + f'<p class=note>The next halving, at block {nxt:,}, is due around '
                f'{time.strftime("%B %Y", time.gmtime(GENESIS_TIME + nxt * TARGET))}; the reward then drops to {subsidy(nxt) / COIN:g} SHBC. '
                f'Difficulty adjusts every block (ASERT) to keep blocks on a two-minute schedule counted from launch, '
                f'so the halving lands near that date however fast hash power grows. {sched_note(h, m.get("tip_time"))} '
                f'“In circulation” is the node’s count of every unspent coin: training deposits are out of circulation until '
                f'refunded, and trainer pay nobody earned is never created, so it trails the schedule slightly.</p>')
    eras = "".join(f'<tr><td>{e + 1}</td><td>{e * HALVING:,}–{(e + 1) * HALVING - 1:,}</td><td class=num>{(REWARD * COIN >> e) / COIN:g}</td>'
                   f'<td class=num>{issued_sats((e + 1) * HALVING - 1) / COIN:,.0f}</td><td>{2026 + 4 * e}–{2030 + 4 * e}</td></tr>'
                   for e in range(6))
    body = f"""<h1 class=page>The coin</h1>
<section class=first><div class=cols><div>
<h3>Bitcoin's rules, a graphics card's work.</h3>
<p>Shbeeb Chain is a fork of Bitcoin Core. Same 21 million cap, same halvings, same wallets and addresses
you'd expect. What changes is the proof of work: <b>ShbeebHash</b>, a large integer matrix multiply that
runs well on NVIDIA, AMD, Intel and Apple GPUs and gives ASICs nothing to grab onto.</p>
<p>Difficulty is retuned every block, so the chain keeps a steady two-minute pace whether ten machines are
mining or ten thousand.</p>
<p>A quarter of every block reward goes to <a href="/training">trainers</a>, the people improving the network&rsquo;s
shared AI model, and the rest to the miner who found the block.</p></div>
<dl class=spec>
<dt>Ticker</dt><dd>SHBC</dd>
<dt>Supply cap</dt><dd>21,000,000</dd>
<dt>Block reward</dt><dd>{subsidy(h) / COIN:g} SHBC (a quarter pays trainers)</dd>
<dt>Halving</dt><dd>every {HALVING:,} blocks (~4 yr)</dd>
<dt>Block time</dt><dd>2 minutes</dd>
<dt>Proof of work</dt><dd>ShbeebHash (GPU)</dd>
<dt>Difficulty</dt><dd>ASERT, every block</dd>
<dt>Coinbase maturity</dt><dd>100 blocks</dd>
<dt>Addresses</dt><dd>shb1&hellip;</dd>
<dt>Launched</dt><dd>7 December 2026</dd>
</dl></div></section>
<section><h2>Supply</h2>{supply}{chart_supply(h)}
<table class=list><tr><th>Era</th><th>Blocks</th><th class=num>SHBC a block</th><th class=num>Issued by the end</th><th>About</th></tr>{eras}</table></section>
<section><h2>How a block is made</h2><ol class=steps>
<li>Miners take a block template from their node and run ShbeebHash: multiply big integer matrices built from the
header, then hash the result. A low enough hash wins.</li>
<li>The winning block pays its finder and the trainers of a recent round, and every node checks the work for itself.</li>
<li>The next block&rsquo;s difficulty moves up if blocks came faster than two minutes, down if slower.</li></ol></section>"""
    return layout("The coin", body, "/about")


@page_route("/training")
def page_training():
    m = stats.get("main") or {}
    t = m.get("training")
    status = ""
    if t:
        into = min(m["height"] - t["first_height"] + 1, t["length"])
        phase = "trainers committing" if into <= t["length"] // 2 else "checkers verifying"
        status = (figs([(f"{t['round']:,}", "current round"), (f"{into} / {t['length']}", "blocks in"),
                        (f"{t['commits']}", "commits so far"), (phase, "phase")])
                  + f'<div class=progress title="{into} of {t["length"]} blocks"><i style="width:{100 * into / t["length"]:.1f}%"></i>'
                    f'<b style="left:50%"></b></div><p class=note>The mark is the halfway point: commits close there and '
                    f'checking starts. '
                  + (f'Training phase: {schedule_text(t)}.' if t.get("schedule") else "")
                  + f' <a href="/round/{t["round"]}">This round in the explorer &rarr;</a></p>')
    body = f"""<h1 class=page>Proof of training</h1>
<section class=first><h2>Now</h2>{status or STARTING}{model_box()}</section>
<section>{chart_rounds()}</section>
<section><h2>How it works</h2><div class=cols><div>
<h3>A quarter of each reward pays for real training.</h3>
<p>Every 60 blocks is a training round. Trainers take the current model, run an exact, reproducible training
pass on their GPU or CPU, and commit a fingerprint of the result on chain. Other trainers are then randomly
paired to re-run a slice of that work and check it.</p>
<p>Trainers whose work checks out split 25% of the next round's block rewards, and the best-scoring model
becomes the starting point for the next round. Because training is done in integers, a Mac, a Windows
PC and a Linux server produce bit-for-bit identical results.</p></div><div>
<p><b>It moves on by itself.</b> Every node measures each round&rsquo;s verified score. When the model stops
improving, the network switches from pretraining to fine-tuning (same weights, a focused text set, half the
learning rate), and when that levels off it moves on to the next model in the schedule. No vote or developer
key is involved: every node reaches the same answer from the chain.</p>
<p><b>The models.</b> First <i>byte-v1</i> (about 410 thousand weights, trained on Bitcoin Core&rsquo;s
documentation), then <i>byte-v2</i>: about 2.4 million weights, two hidden layers and twice the context, trained
on Bitcoin Core&rsquo;s C++ source (8 MB) and then fine-tuned like byte-v1. byte-v2 starts from fresh weights and
can train from block 2,400 on; if byte-v1 finishes earlier the network waits for that block. From block 2,700
the ladder continues with byte-v3, byte-v4 and byte-v5 (up to about 24 million weights) on 40 public-domain books
and Python&rsquo;s own code. From block 4,800 comes <i>tok-t1</i>, the first transformer: about 17 million weights
reading 128 whole-word tokens at a time, trained on the same text. From block 6,000 comes <i>tok-t2</i>, about
126 million weights (the size of GPT-2 small) reading 256 tokens at a time, which then trains on forever. From block 3,600 every
accepted trainer&rsquo;s work is averaged into the next model instead of only the best one counting.</p>
<p><b>From block 1,800: deposits and disputes.</b> Each training commit puts down a 10 SHBC deposit, and a
round&rsquo;s pay arrives two rounds later instead of one. In between, anyone can dispute a commit for a 1 SHBC
bond; a jury of the next round&rsquo;s trainers replays it. Honest trainers get their deposit back with their
pay. A cheater loses theirs to whoever caught them; a trainer failed unfairly can appeal and still be paid; a
dispute that turns out wrong loses its bond. The trainer app does all of this on its own.</p>
<p class=note>Checkers must reveal a value they can only get by redoing the training, each trainer gets up to
three checkers, and checkers who fake or grief go unpaid.</p></div></div></section>"""
    return layout("Proof of training", body, "/training")


PUBLIC_URL = "https://shbeebcoin.com"   # the coin site (the seed's own domain; the bare IP still works)
WIN_PY = "& $env:USERPROFILE\\shbeeb-node\\venv\\Scripts\\python.exe"
WIN_HOME = "$env:USERPROFILE\\shbeeb-node"


def cmd(text):
    """A shell command in a box; /copy.js adds the Copy button."""
    return '<div class=cmd><pre class=cmd><code>' + html.escape(text.strip()) + '</code></pre></div>'


def step(n, title, text, *cmds):
    return f'<h4><span>{n}</span>{title}</h4><p>{text}</p>' + "".join(cmd(c) for c in cmds)


def section(anchor, label, title, *parts):
    return f'<section class=guide id={anchor}><h2>{label}</h2><h3>{title}</h3>' + "".join(parts) + '</section>'


def guide_mac():
    z = "shbeeb-mainnet-macos-apple-silicon"
    miner = "~/shbeeb-node/venv/bin/python ~/shbeeb-node/miner/gpu_miner.py --address $(~/shbeeb-node/bin/shbeeb-cli getnewaddress mining)"
    return section("mac", "macOS (Apple silicon)", "Mine on a Mac with an M1, M2, M3 or M4 chip.",
        "<p>Open <b>Terminal</b> (press &#8984; Space, type Terminal, press Return) and paste each box in turn.</p>",
        step(1, "Download and unzip the package", "This puts the node, miner and trainer in your Downloads folder.",
             f"cd ~/Downloads\ncurl -LO {PUBLIC_URL}/downloads/{z}.zip\nunzip -o {z}.zip"),
        step(2, "Run the installer", "It starts the node in the background (and again at every login), creates your "
             "wallet and prints your mining address.", f"cd ~/Downloads/{z}\n./install-mac.sh"),
        step(3, "Check Python", "You need Python 3.10 or newer. If this prints an older version or asks to install "
             "developer tools, get the macOS installer from <a href=\"https://www.python.org/downloads/\">python.org</a> "
             "first.", "python3 --version"),
        step(4, "Install the miner&rsquo;s libraries", "A private Python environment in your shbeeb-node folder, so "
             "nothing else on your Mac changes.",
             "python3 -m venv ~/shbeeb-node/venv\n~/shbeeb-node/venv/bin/pip install --upgrade pip numpy pyopencl"),
        step(5, "Start mining", "Mines on the Mac&rsquo;s GPU and pays a new address in your wallet. Leave the window "
             "open; press Ctrl+C to stop.", miner),
        step(6, "Or keep it mining after you close Terminal", "The first box starts it in the background and shows its "
             "log (Ctrl+C stops watching, not mining). The second box stops it.",
             f"nohup {miner} > ~/shbeeb-node/logs/miner.log 2>&1 &\ntail -f ~/shbeeb-node/logs/miner.log",
             "pkill -f shbeeb-node/miner/gpu_miner.py"))


def guide_windows():
    z = "shbeeb-mainnet-windows"
    return section("windows", "Windows 10 and 11", "Mine on a PC with an NVIDIA, AMD or Intel graphics card.",
        "<p>Open <b>PowerShell</b> (press the Windows key, type PowerShell, press Enter) and paste each box in turn. "
        "No admin rights needed.</p>",
        step(1, "Download and unzip the package", "This puts the node, miner and trainer in your Downloads folder.",
             f"cd $env:USERPROFILE\\Downloads\n$ProgressPreference = 'SilentlyContinue'\n"
             f"Invoke-WebRequest {PUBLIC_URL}/downloads/{z}.zip -OutFile {z}.zip\n"
             f"Expand-Archive {z}.zip -DestinationPath . -Force"),
        step(2, "Run the installer", "It starts the node in the background (and again at every logon), creates your "
             "wallet and prints your mining address.",
             f"powershell -ExecutionPolicy Bypass -File .\\{z}\\install-windows.ps1"),
        step(3, "Install Python", "Skip this if <code>python --version</code> already shows 3.10 or newer. When it "
             "finishes, <b>close PowerShell and open a new one</b>.", "winget install -e --id Python.Python.3.12"),
        step(4, "Install the miner&rsquo;s libraries", "A private Python environment in your shbeeb-node folder. "
             "Everyone runs the first box; then run the second for an NVIDIA card or the third for AMD or Intel.",
             f"python -m venv {WIN_HOME}\\venv\n{WIN_PY} -m pip install --upgrade pip numpy",
             f"{WIN_PY} -m pip install cupy-cuda12x",
             f"{WIN_PY} -m pip install pyopencl"),
        step(5, "Start mining", "Pays a new address in your wallet. Leave the window open; press Ctrl+C to stop.",
             f"$addr = & {WIN_HOME}\\bin\\shbeeb-cli.exe getnewaddress mining\n"
             f"{WIN_PY} {WIN_HOME}\\miner\\gpu_miner.py --address $addr"))


def guide_linux():
    z = "shbeeb-mainnet-linux-x86_64"
    miner = ("~/shbeeb-node/venv/bin/python ~/shbeeb-node/miner/gpu_miner.py --datadir ~/.shbeeb "
             "--address $(~/shbeeb-node/bin/shbeeb-cli -datadir=$HOME/.shbeeb getnewaddress mining)")
    return section("linux", "Linux (x86-64)", "Ubuntu, Debian and other systemd distributions.",
        "<p>Open a terminal and paste each box in turn. The installer asks for your password once, to add the node as "
        "a system service.</p>",
        step(1, "Get the tools", "For Ubuntu and Debian; other distributions have the same packages under similar names.",
             "sudo apt update\nsudo apt install -y curl unzip python3-venv"),
        step(2, "Download, unzip and install", "Starts the node in the background (and again at every boot), creates "
             "your wallet and prints your mining address.",
             f"cd ~\ncurl -LO {PUBLIC_URL}/downloads/{z}.zip\nunzip -o {z}.zip\ncd {z} && ./install-linux.sh"),
        step(3, "Install the miner&rsquo;s libraries", "A private Python environment. Everyone runs the first box; then "
             "the second for an NVIDIA card (needs the NVIDIA driver) or the third for AMD or Intel (needs the card&rsquo;s "
             "OpenCL driver, such as ROCm or <code>intel-opencl-icd</code>).",
             "python3 -m venv ~/shbeeb-node/venv\n~/shbeeb-node/venv/bin/pip install --upgrade pip numpy",
             "~/shbeeb-node/venv/bin/pip install cupy-cuda12x",
             "~/shbeeb-node/venv/bin/pip install pyopencl"),
        step(4, "Start mining", "Pays a new address in your wallet. Press Ctrl+C to stop.", miner),
        step(5, "Or keep it mining in the background", "Survives closing the terminal. The second box watches the log; "
             "the third stops the miner.",
             f"nohup {miner} > ~/shbeeb-node/miner.log 2>&1 &", "tail -f ~/shbeeb-node/miner.log",
             "pkill -f shbeeb-node/miner/gpu_miner.py"))


def guide_pool():
    tail = "--pool https://shbeebpool.com/coin --mode public --address YOUR_SHB1_ADDRESS"
    return section("pool", "Pool mining", "Mine without running a node.",
        '<p>The <a href="https://shbeebpool.com/coin/">Shbeeb Coin pool</a> runs the node for you. You still need the '
        'miner from the package (step 1 for your system), Python and the miner&rsquo;s libraries, and an SHBC address '
        'to be paid at: make one in the <a href="/wallet/">web wallet</a>, or use the one your installer printed.</p>'
        '<p><b>Solo mode:</b> a block you find pays you. <b>Public mode:</b> every block the pool finds is shared by '
        'everyone&rsquo;s work, so pay arrives steadily in small amounts.</p>',
        "<h4><span>Mac &amp; Linux</span></h4>",
        cmd(f"~/shbeeb-node/venv/bin/python ~/shbeeb-node/miner/gpu_miner.py {tail}"),
        "<h4><span>Windows</span></h4>",
        cmd(f"{WIN_PY} {WIN_HOME}\\miner\\gpu_miner.py {tail}"),
        "<p class=note>Replace YOUR_SHB1_ADDRESS with your address (it starts with shb1). Use <code>--mode solo</code> "
        "for solo mode, and add <code>--worker NAME</code> to name this computer on the pool&rsquo;s page.</p>")


def guide_check():
    mac = "~/shbeeb-node/bin/shbeeb-cli"
    lin = "~/shbeeb-node/bin/shbeeb-cli -datadir=$HOME/.shbeeb"
    win = f"& {WIN_HOME}\\bin\\shbeeb-cli.exe"
    rows = [("Is the node synced and connected?", "getblockchaininfo",
             "<code>blocks</code> should match the height on the home page."),
            ("How many other nodes it&rsquo;s connected to", "getconnectioncount", "1 or more is fine."),
            ("Spendable balance", "getbalance", "Mined coins count once they are 100 blocks old (about three hours)."),
            ("Balance including coins still maturing", "getbalances", "<code>immature</code> is mined coins still waiting."),
            ("A fresh address to receive SHBC", "getnewaddress", "")]
    out = []
    for q, c, note in rows:
        out.append(f'<h4>{q}</h4>' + cmd(f"{mac} {c}") +
                   f'<p class=note>Linux: <code>{html.escape(lin)} {c}</code><br>Windows: <code>{html.escape(win)} {c}</code>'
                   f'{"<br>" + note if note else ""}</p>')
    return section("check", "Check it&rsquo;s working", "Your node, your balance, your blocks.",
        '<p>The miner prints its speed every few seconds and a line each time it finds a block. You can also look up '
        'your address in the <a href="/explorer">explorer</a>. The box shows the Mac command; Linux and Windows '
        'versions are underneath.</p>', *out)


def guide_trainer():
    return section("train", "Earn by training (optional)", "Get paid from the 25% trainer share.",
        '<p>The trainer trains the network&rsquo;s shared AI model each round (60 blocks) and earns SHBC when other '
        'trainers check its work and agree. It needs about 11 spendable SHBC in your node wallet: a 10 SHBC deposit '
        'you get back after good rounds, a 0.001 SHBC ticket and fees. Mined coins become spendable after 100 '
        'blocks and each deposit is tied up about four rounds, so mine first and keep a little more than 11. '
        'It runs alongside the miner. More on <a href="/training">proof of training</a>.</p>',
        "<h4><span>Mac</span>uses the Mac&rsquo;s GPU</h4>",
        cmd("~/shbeeb-node/venv/bin/pip install torch\n~/shbeeb-node/venv/bin/python ~/shbeeb-node/trainer/shbeeb_trainer.py"),
        "<h4><span>Linux</span></h4>",
        cmd("~/shbeeb-node/venv/bin/python ~/shbeeb-node/trainer/shbeeb_trainer.py --datadir ~/.shbeeb"),
        "<h4><span>Windows</span></h4>",
        cmd(f"{WIN_PY} {WIN_HOME}\\trainer\\shbeeb_trainer.py"))


def guide_trouble():
    rows = [("<code>Could not connect to the server</code> or <code>Connection refused</code>",
             "The node isn&rsquo;t running yet or is still starting. Wait a minute, or run the installer again. Its log: "
             "<code>~/shbeeb-node/logs/node.err</code> (Mac) or <code>journalctl -u shbeebd</code> (Linux)."),
            ("<code>externally-managed-environment</code> from pip",
             "Use the private environment from the steps (<code>python3 -m venv</code> &hellip;) instead of plain "
             "<code>pip</code>."),
            ("No GPU found, or <code>clGetPlatformIDs</code> errors",
             "Install or update your graphics driver, then restart. To test without a GPU, add <code>--device cpu</code>."),
            ("Pick a specific card", "<code>--device cuda</code> (NVIDIA) or <code>--device opencl</code> (any GPU). With "
             "several OpenCL drivers, add <code>--platform AMD</code> or <code>--platform Intel</code>."),
            ("Windows: <code>running scripts is disabled</code>",
             "Use the exact installer line from step 2; it allows the script just this once."),
            ("<code>Multiple wallets are loaded</code>",
             "Name the wallet: put <code>-rpcwallet=main</code> right after <code>shbeeb-cli</code> (or the name "
             "<code>listwallets</code> shows)."),
            ("Mined a block but the balance is 0",
             "Newly mined coins wait 100 blocks. <code>getbalances</code> shows them under immature."),
            ("Remove the node service", "Run the installer again with <code>--uninstall</code> (Mac and Linux) or "
             "<code>-Uninstall</code> (Windows). Your wallet and blocks are kept.")]
    body = "".join(f"<tr><td>{a}</td><td>{b}</td></tr>" for a, b in rows)
    return section("help", "If something goes wrong", "Common problems.",
        f'<table class="list trouble"><tr><th>You see</th><th>Do this</th></tr>{body}</table>'
        '<p class=note>Back up your wallet folder: <code>~/Library/Application Support/Shbeeb/wallets</code> (Mac), '
        '<code>%LOCALAPPDATA%\\Shbeeb\\wallets</code> (Windows) or <code>~/.shbeeb/wallets</code> (Linux). '
        'Anyone with a copy can spend your coins, so keep it private.</p>'
        '<p>Still stuck? Ask in the <a href="https://discord.gg/hmAFEsrgeq">Shbeeb Coin Discord</a> '
        '(<code>#mining-help</code>, <code>#training-help</code> or <code>#wallet-help</code>). Nobody there will ever ask '
        'for your wallet files or recovery phrase.</p>')


@page_route("/mine")
def page_mine():
    m = stats.get("main") or {}
    links = download_links() or "<p class=note>Downloads are being rebuilt; check back shortly.</p>"
    calc = ""
    if m.get("guesses_per_s"):
        net = m["guesses_per_s"]
        rows = []
        for g in (1e3, 1e4, 1e5, 1e6):
            share = g / (net + g)
            per_day = 86400 / TARGET * share
            rows.append(f'<tr><td>{fmt_speed(g)} guesses/s</td><td class=num>{share * 100:.2f}%</td>'
                        f'<td class=num>{dur(TARGET / share)}</td><td class=num>{per_day * subsidy(m["height"]) * .75 / COIN:,.2f} SHBC</td></tr>')
        calc = (f'<section><h2>What to expect</h2><p>The network makes {fmt_speed(net)} guesses a second right now. '
                f'Solo, your share of blocks is your speed over the network&rsquo;s:</p>'
                f'<table class=list><tr><th>Your speed</th><th class=num>Share</th><th class=num>A block every</th>'
                f'<th class=num>Miner pay a day (75%)</th></tr>{"".join(rows)}</table>'
                f'<p class=note>Averages only; luck swings a lot. The miner gets 75% of each block&rsquo;s reward. The miner '
                f'prints your real speed. Numbers update with the network.</p></section>')
    oslinks = ('<div class=oslinks><a href="#mac">macOS<span>Apple silicon</span></a>'
               '<a href="#windows">Windows<span>10 and 11</span></a><a href="#linux">Linux<span>x86-64</span></a>'
               '<a href="#pool">Pool<span>no node needed</span></a><a href="#help">Help<span>common problems</span></a></div>')
    body = f"""<h1 class=page>Start mining</h1>
<section class=first><h3>From nothing to mining in about ten minutes.</h3>
<ol class=steps>
<li>Install the package for your computer. It runs a node in the background and creates your wallet.</li>
<li>Install Python and the miner&rsquo;s libraries for your graphics card.</li>
<li>Start the miner. Rewards go to your own wallet; optionally run the trainer too.</li>
</ol>
<p style="margin-top:28px">Pick your system below and paste the commands one box at a time; each box has a Copy button. Prefer to click? Download here
and run the installer inside the zip:</p>
<div class=dls>{links}</div>
{oslinks}</section>
{guide_mac()}
{guide_windows()}
{guide_linux()}
{guide_pool()}
{guide_check()}
{guide_trainer()}
{calc}
<section><h2>Hardware</h2><div class=cols><div>
<p><b>Any modern graphics card.</b> ShbeebHash is integer matrix math, so NVIDIA, AMD, Intel and Apple GPUs all work.
The CPU path works too, just slower.</p>
<p><b>How fast is my card?</b> See the <a href="/benchmarks">GPU benchmarks</a>: measured speed, SHBC a day and electricity per coin.</p>
<p><b>No special hardware wins.</b> The work changes with every header, so there&rsquo;s nothing to bake into a chip.</p></div><div>
<p><b>Mined coins wait 100 blocks</b> (about three hours) before they can be spent.</p>
<p><b>Training is separate.</b> The trainer earns from the 25% trainer share and runs alongside mining or on its own.
See <a href="/training">proof of training</a>.</p></div></div></section>
{guide_trouble()}
<section><h2>Finding the network</h2>
<p class=note>Your node finds the network on its own through this seed. To add it by hand, put this line in
<code>shbeeb.conf</code>: <code>addnode=16.58.177.144:9733</code></p>
<p class=note>More projects, including the Shbeeb AI desktop app and web chat, are at
<a href="https://sloanshbeeb.com/ai.html">sloanshbeeb.com</a>.</p></section>"""
    return layout("Start mining", body, "/mine", script=True)


# ---- GPU benchmarks: every row measured with the standard miner (CUDA engine on NVIDIA, 60 s, batch 16384)
BENCH = [  # (card, maker, guesses/s, watts, power measured while mining?)
    ("RTX 5090", "NVIDIA", 2_383_920, 557, True),
    ("RTX 4090", "NVIDIA", 1_534_314, 351, True),
    ("RTX A4000", "NVIDIA", 433_337, 138, True),
    ("RTX 3060", "NVIDIA", 300_000, 170, False),
    ("L4", "NVIDIA", 263_000, 72, False),
    ("M4 (10-core GPU)", "Apple", 70_000, 20, False),
    ("RX 580", "AMD", 65_000, 185, False),
]
KWH = (0.10, 0.20)
MINER_RAW = "https://raw.githubusercontent.com/shbeebsloan-cyber/shbeeb-chain/main/contrib/shbeeb/gpu_miner.py"          # electricity prices shown, USD per kWh


# ---- public order book: escrow orders and on-chain swap offers, read-only
TRADE_UNITS = {"shbc": 1e8, "btc": 1e8, "ltc": 1e8, "doge": 1e8, "bch": 1e8, "eth": 1e9, "bnb": 1e9, "pol": 1e9, "tron": 1e6, "sol": 1e9,
               "usdc": 1e6, "usdcpol": 1e6, "usdt": 1e6, "usdttrx": 1e6}
TRADE_SYM = {"shbc": "SHBC", "btc": "BTC", "ltc": "LTC", "doge": "DOGE", "bch": "BCH", "eth": "ETH", "bnb": "BNB", "pol": "POL", "tron": "TRX",
             "sol": "SOL", "usdc": "USDC (ETH)", "usdcpol": "USDC (Polygon)", "usdt": "USDT (ETH)", "usdttrx": "USDT (TRON)"}


def escrow_rows(orders):
    """Open escrow orders of any pair, grouped by market, asks (cheapest first) then bids (highest first)."""
    rows, n = [], 0
    def norm(o):            # the first escrow version only had SHBC pairs: side/coin/shbc/other
        if "market" in o:
            return o["market"], o["type"], int(o["base_amount"]), int(o["quote_amount"]), o["price"], o.get("expires") or 0
        c = o["coin"]
        price = (int(o["other"]) / TRADE_UNITS.get(c, 1e8)) / (int(o["shbc"]) / 1e8)
        return f"shbc/{c}", "ask" if o["side"] == 0 else "bid", int(o["shbc"]), int(o["other"]), price, o.get("expires") or 0
    by = {}
    for o in orders:
        try:
            m, t, b, q, p, e = norm(o)
        except Exception:
            continue
        by.setdefault(m, []).append((t, b, q, p, e))
    for m in sorted(by, key=lambda m: (not m.startswith("shbc/"), m)):
        base, quote = m.split("/")
        lst = sorted(by[m], key=lambda x: (x[0] != "ask", x[3] if x[0] == "ask" else -x[3]))
        for t, b, q, p, e in lst:
            n += 1
            rows.append(f'<tr><td>{html.escape(TRADE_SYM.get(base, base))} / {html.escape(TRADE_SYM.get(quote, quote))}</td>'
                        f'<td class={"down" if t == "ask" else "up"}>{"Selling" if t == "ask" else "Buying"} {html.escape(TRADE_SYM.get(base, base))}</td>'
                        f'<td class=num>{trade_amt(base, b)}</td><td class=num>{f"{p:.10f}".rstrip("0").rstrip(".")} {html.escape(TRADE_SYM.get(quote, quote))}</td>'
                        f'<td class=num>{trade_amt(quote, q)} {html.escape(TRADE_SYM.get(quote, quote))}</td><td class=num>{trade_left(e)}</td></tr>')
    if not rows:
        return "<p class=note>No open escrow offers right now.</p>"
    return ('<div style="overflow-x:auto"><table class=list><tr><th>Market</th><th>Offer</th><th class=num>Amount</th><th class=num>Price</th>'
            '<th class=num>Total</th><th class=num>Expires in</th></tr>' + "".join(rows) + "</table></div>")


def trade_amt(coin, n):
    v = int(n) / TRADE_UNITS.get(coin, 1e8)
    return f"{v:,.8f}".rstrip("0").rstrip(".")


def trade_left(t):
    s = int(t - time.time())
    return "expired" if s <= 0 else f"{s // 86400} d {s % 86400 // 3600} h" if s >= 86400 else f"{s // 3600} h {s % 3600 // 60} min"


def trade_rows(items, kind):
    """items: (coin, side, shbc base units, other base units, expires, extra cell html). side 0 = selling SHBC."""
    rows = []
    for coin, side, shbc, other, exp, extra in sorted(items, key=lambda x: (x[0], x[1], int(x[3]) / max(int(x[2]), 1))):
        sym = TRADE_SYM.get(coin, coin.upper())
        price = (int(other) / TRADE_UNITS.get(coin, 1e8)) / (int(shbc) / 1e8) if int(shbc) else 0
        rows.append(f'<tr><td>{"Selling" if side == 0 else "Buying"} SHBC</td><td class=num>{trade_amt("btc", shbc)} SHBC</td>'
                    f'<td class=num>{trade_amt(coin, other)} {html.escape(sym)}</td><td class=num>{f"{price:.10f}".rstrip("0").rstrip(".")} {html.escape(sym)}</td>'
                    f'<td class=num>{trade_left(exp)}</td><td>{extra}</td></tr>')
    if not rows:
        return f"<p class=note>No open {kind} right now.</p>"
    return ('<div style="overflow-x:auto"><table class=list><tr><th>Offer</th><th class=num>SHBC</th><th class=num>For</th>'
            '<th class=num>Price per SHBC</th><th class=num>Expires in</th><th></th></tr>' + "".join(rows) + "</table></div>")


@page_route("/trade", refresh=True)
def page_trade():
    esc, esc_err, swaps, sw_err, done = [], None, [], None, []
    try:
        req = urllib.request.Request(f"http://{ESCROW_UPSTREAM}/orders", headers={"Connection": "close"})
        esc = json.load(urllib.request.urlopen(req, timeout=5)).get("orders", [])
    except Exception:
        esc_err = "The escrow service didn't answer; try again in a minute."
    try:
        st, obj = wallet_api().handle("GET", "/api/w/offers", b"")
        swaps = obj.get("offers", []) if st == 200 else []
        st, obj = wallet_api().handle("GET", "/api/w/trades", b"")
        done = obj.get("trades", []) if st == 200 else []
    except Exception:
        sw_err = "The node didn't answer; try again in a minute."
    esc_html = escrow_rows([o for o in esc if o.get("status") == "open"])
    sw_items = [(o["chain"], o["side"], o["shbc"], o["other"], o["expires"],
                 f'<a class=mono href="/tx/{html.escape(o["txid"])}">{html.escape(o["txid"][:10])}…</a>'
                 + (" · being taken" if o.get("pending_takes") else "")) for o in swaps]
    recent = []
    for t in sorted(done, key=lambda t: -t.get("height", 0))[:10]:
        sym = TRADE_SYM.get(t["chain"], t["chain"].upper())
        recent.append(f'<tr><td class=num>{t["height"]:,}</td><td>{"Sold" if t["side"] == 0 else "Bought"} SHBC</td>'
                      f'<td class=num>{trade_amt("btc", t["shbc"])} SHBC</td><td class=num>{trade_amt(t["chain"], t["other"])} {html.escape(sym)}</td></tr>')
    recent_html = ('<table class=list><tr><th class=num>Block</th><th>Trade</th><th class=num>SHBC</th><th class=num>For</th></tr>'
                   + "".join(recent) + "</table>") if recent else "<p class=note>No finished swaps yet.</p>"
    body = f"""<h1 class=page>Trade SHBC</h1>
<section class=first><p>Every open offer to buy or sell Shbeeb Coin, read live from the escrow service and the chain. To take one,
or post your own, open the <a href="/wallet/">web wallet</a> and go to <b>Trade</b>. This page is read-only.</p>
<p class=note>Nothing here is a price promise: SHBC is experimental and offers are set by whoever posts them.</p></section>
<section><h2>Escrow offers: any pair</h2><p>Every coin in the wallet trades against every other: SHBC, BTC, LTC, DOGE, BCH, ETH,
BNB, POL, SOL, TRX, and USDT/USDC on Ethereum, Polygon and TRON. The coin site holds both deposits and pays both sides once they
confirm, usually within minutes. You can close the wallet; you trust the site with your coins while an order is open.</p>
{f"<p class=note>{esc_err}</p>" if esc_err else esc_html}</section>
<section><h2>Atomic swap offers</h2><p>Trustless: both sides lock coins with the same secret, so either both payments happen or both
get refunded. Each offer is a transaction on chain. Both wallets have to stay open while a swap runs.</p>
{f"<p class=note>{sw_err}</p>" if sw_err else trade_rows(sw_items, "swap offers")}</section>
<section><h2>Recent finished swaps</h2>{recent_html}</section>
<section><h2>For developers and bots</h2><p>The same data as JSON: <a href="/api/e/markets">/api/e/markets</a>,
<a href="/api/e/book?market=shbc/ltc">/api/e/book?market=shbc/ltc</a>, <a href="/api/e/orders">/api/e/orders</a> (escrow),
<a href="/api/w/offers">/api/w/offers</a> (swap offers), <a href="/api/w/trades">/api/w/trades</a> (finished swaps).
Automatic trading: create an API key in the wallet (Settings &rarr; API keys); see <a href="/api#trading">Trading API</a>.</p></section>"""
    return layout("Trade SHBC: open offers", body, "/trade")


@page_route("/benchmarks", refresh=True)
def page_benchmarks():
    m = stats.get("main") or {}
    net = m.get("guesses_per_s") or 0
    if not net:
        return layout("GPU benchmarks", "<h1 class=page>GPU benchmarks</h1><p>Network numbers are loading; try again in a minute.</p>", "/mine")
    miner_day = 86400 / TARGET * subsidy(m["height"]) * .75 / COIN      # SHBC paid to all miners a day
    rows = []
    for name, maker, g, w, drawn in sorted(BENCH, key=lambda b: -b[2]):
        per_day = g / (net + g) * miner_day
        kwh_day = w * 24 / 1000
        cost = "".join(f'<td class=num>${kwh_day * p / per_day:,.3f}</td>' for p in KWH) if per_day > 0 else "<td>–</td>" * len(KWH)
        rows.append(f'<tr><td><b>{html.escape(name)}</b> <span class=note>{maker}</span></td>'
                    f'<td class=num>{fmt_speed(g)}</td>'
                    f'<td class=num>{w} W{"" if drawn else "*"}</td><td class=num>{per_day:,.2f}</td>{cost}</tr>')
    measure = ("<p><b>Mac or Linux</b></p>" + cmd(f"curl -fsSL {MINER_RAW} -o ~/shbeeb-node/miner/gpu_miner.py")
               + cmd("~/shbeeb-node/venv/bin/python ~/shbeeb-node/miner/gpu_miner.py --bench")
               + "<p><b>Windows</b> (PowerShell)</p>"
               + cmd(f'Invoke-WebRequest {MINER_RAW} -OutFile "{WIN_HOME}\\miner\\gpu_miner.py"')
               + cmd(f"{WIN_PY} {WIN_HOME}\\miner\\gpu_miner.py --bench")
               + "<p class=note>NVIDIA cards report their own power draw. On AMD, Intel and Apple, add the card&rsquo;s "
                 "power yourself (from your monitoring tool, or its rated power).</p>")
    body = f"""<h1 class=page>GPU benchmarks</h1>
<section class=first><p>How fast graphics cards mine ShbeebHash with the standard miner, how many SHBC each
would earn a day at today&rsquo;s network speed, and what the electricity for one SHBC costs. The network makes
<b>{fmt_speed(net)} guesses a second</b> right now (last {SPEED_WIN} blocks); miners share about
<b>{miner_day:,.0f} SHBC a day</b> (75% of each block).</p>
<div style="overflow-x:auto"><table class=list><tr><th>Card</th><th class=num>Guesses/s</th><th class=num>Power</th>
<th class=num>SHBC a day</th>{"".join(f'<th class=num>Power per SHBC at ${p:.2f}/kWh</th>' for p in KWH)}</tr>{"".join(rows)}</table></div>
<p class=note>Every speed here was measured on that card with the standard miner (NVIDIA: CUDA engine, default
settings; AMD and Apple: OpenCL), 60 seconds of hashing after its self-test. Power is the card&rsquo;s own reading while
mining; * marks rated power where no reading was taken (Apple: GPU only, approximate). Cards not listed haven&rsquo;t been
measured yet.
&ldquo;SHBC a day&rdquo; is an average: luck swings a lot, and the number changes with the network&rsquo;s speed.</p></section>
<section><h2>Measure your own card</h2><p>Stop the miner first. Then get the newest miner and run its 60-second
speed test: it needs no node and no pool, and prints one line at the end. Post that line in the
<a href="https://discord.gg/hmAFEsrgeq">Discord</a> and your card goes on this page.</p>
{measure}
<p class=note>Electricity per SHBC is a cost floor for that card, not a price: it leaves out the hardware itself, and
it is not a prediction of what SHBC trades for.</p></section>"""
    return layout("GPU benchmarks", body, "/mine", script=True)


@page_route("/network", refresh=True)
def page_network():
    m = stats.get("main")
    if not m:
        return layout("Network", f"<h1 class=page>Network</h1>{STARTING}", "/network", True)
    a1, a24 = avg_interval(30), avg_interval(HISTORY)
    mp = m.get("mempool") or {}
    top = figs([(f"{m['height']:,}", "height"), (fmt_speed(m["guesses_per_s"]), f"guesses / sec, last {SPEED_WIN} blocks"),
                (f"{m['difficulty']:.4g}", "difficulty"), (ago(m["tip_time"]), "since last block")])
    more = figs([(fmt_secs(a1) if a1 else "–", "avg block, last 30"), (fmt_secs(a24) if a24 else "–", f"avg block, last {min(len(chain), HISTORY)}"),
                 (f"{n24:,}" if (n24 := blocks_since(86400)) is not None else "–", "blocks in 24 h"), (f"{mp.get('txs', 0):,}", "waiting txs (mempool)")])
    more2 = figs([(f"{m['txcount']:,}" if m.get("txcount") else "–", "transactions ever"),
                  (f"{m['size_on_disk'] / 1e6:,.1f} MB" if m.get("size_on_disk") else "–", "chain size"),
                  (f"{m['peers']}", "seed peers"), (f"{circ_sats(m['height']) // COIN:,}", "SHBC in circulation")])
    body = (f'<h1 class=page>Network</h1><section class=first>{top}{more}{more2}</section>'
            f'<section><h2>Blocks</h2><div class=cols>{chart_intervals(120)}{chart_txs(120)}</div></section>'
            f'<section><h2>Mining</h2><div class=cols>{chart_speed()}{chart_difficulty()}</div></section>'
            f'<section><h2>Who&rsquo;s finding blocks</h2>{top_miners()}</section>'
            f'<section><h2>This node</h2><table class=net>'
            f'<tr><th>Software</th><td class=mono>{html.escape(m.get("version") or "?")}</td></tr>'
            f'<tr><th>Tip</th><td class=mono><a href="/block/{m["tip"]}">{m["tip"]}</a></td></tr>'
            f'<tr><th>Tip mined</th><td>{when(m["tip_time"])}</td></tr>'
            f'<tr><th>Mempool</th><td>{mp.get("txs", 0):,} transactions, {mp.get("bytes", 0):,} bytes</td></tr>'
            f'<tr><th>Updated</th><td>{ago(m["updated"])} ago</td></tr></table></section>')
    return layout("Network", body, "/network", True)


@page_route("/get-wallet")
def page_get_wallet():
    try:
        offers = len(wallet_api().index.offers(int(time.time())))
    except Exception:
        offers = None
    coins = [("Shbeeb Coin", "SHBC", "hold, send, swap"), ("Bitcoin", "BTC", "hold, send, swap with SHBC"),
             ("Ethereum", "ETH", "hold, send; swaps when the contract is live"),
             ("BNB Smart Chain", "BNB", "hold, send; swaps when the contract is live"),
             ("TRON", "TRX", "hold, send; swaps when the contract is live"), ("Solana", "SOL", "hold, send; swaps later")]
    rows = "".join(f"<tr><td>{n}</td><td class=mono>{t}</td><td>{w}</td></tr>" for n, t, w in coins)
    body = f"""<h1 class=page>Wallet &amp; exchange</h1>
<section class=first><h3>Hold SHBC, BTC, ETH, BNB, TRX and SOL, and trade SHBC with other people.</h3>
<p>The Shbeeb Wallet keeps your keys on your own device, made from one 12-word recovery phrase. Already mining?
It can also use your node wallet&rsquo;s keys, so your node&rsquo;s first address and its coins show up.</p>
<div class=dls>{wallet_links()}</div>
{figs([(str(offers) if offers is not None else "–", "open swap offers"), ("6", "coins"), ("0", "servers holding your keys"), ("24 h", "longest refund wait")])}
</section>
<section><h2>Coins</h2><table class=list><tr><th>Coin</th><th>Ticker</th><th>In the wallet</th></tr>{rows}</table></section>
<section><h2>How a swap works</h2><ol class=steps>
<li>A maker posts an offer on the Shbeeb chain itself. Nobody runs an order book.</li>
<li>The taker locks their coins under a secret&rsquo;s fingerprint, refundable after 24 hours; the maker locks theirs,
refundable after 8.</li>
<li>Claiming one side reveals the secret, which unlocks the other. Either both payments happen or both are refunded.</li>
</ol><p class=note>Keep the wallet open while your offers are up. SHBC is experimental and has no promised value.</p></section>"""
    return layout("Wallet & exchange", body, "/get-wallet")


@page_route("/api")
def page_api():
    eps = [("GET", "/api/status", "Network numbers: height, tip, difficulty, guesses/s, peers, mempool, training round."),
           ("GET", "/api/supply/circulating", "Circulating supply in SHBC as a bare number (unspent coins, per the node)."),
           ("GET", "/api/supply/total", "Total supply as a bare number (same as circulating; no coins are locked)."),
           ("GET", "/api/supply/max", "Maximum supply as a bare number."),
           ("GET", "/api/supply", "All three as JSON, with the block height and how they were counted."),
           ("GET", "/api/chain", f"The last {HISTORY} blocks: height, time, difficulty, transactions, size, paid-to address."),
           ("GET", "/api/address/&lt;address&gt;", "Balance and up to 100 newest unspent outputs of one address."),
           ("GET", "/api/w/tip", "Height, median time and a suggested fee rate (sat/vB)."),
           ("GET", "/api/w/utxos/&lt;address&gt;", "Unspent outputs of one address, mempool included."),
           ("POST", "/api/w/utxos", "Same for many addresses: body is a JSON list of up to 1,000."),
           ("POST", "/api/w/broadcast", "Send a signed raw transaction (hex body). Returns its txid."),
           ("GET", "/api/w/tx/&lt;txid&gt;", "One transaction, with confirmations."),
           ("GET", "/api/w/offers", "Open swap offers posted on chain."),
           ("GET", "/api/w/swap/&lt;offer txid&gt;", "State of one swap."),
           ("GET", "/api/w/trades", "Finished swaps: pair, side, amounts and block."),
           ("GET", "/api/e/coins", "Coins the escrow trades, with unit, minimum, maximum and confirmations."),
           ("GET", "/api/e/markets", "Every escrow market with open orders: best bid and ask."),
           ("GET", "/api/e/book?market=ltc/btc", "Bid/ask book of one market (the <a href=\"/trade\">order book</a>)."),
           ("GET", "/api/e/orders", "Open escrow orders of every market (optional ?market=)."),
           ("GET", "/api/e/orders/&lt;id&gt;", "One escrow order, its take and payouts."),
           ("GET", "/downloads/&lt;file&gt;", "Node, miner and wallet packages."),
           ("GET", "/model/&lt;fingerprint&gt;.bin", "A shared training model, by its SHA256.")]
    rows = "".join(f'<tr><td class=mono>{m}</td><td class=mono>{p}</td><td>{d}</td></tr>' for m, p, d in eps)
    body = f"""<h1 class=page>API</h1>
<section class=first><p>Everything this site shows is open JSON, read straight from this seed&rsquo;s own main-network node.
No key needed; responses allow any origin. Please stay under about {EXPLORER_PER_MIN} explorer and {WALLET_PER_MIN}
wallet requests a minute.</p>
<table class=list><tr><th>Method</th><th>Path</th><th>Returns</th></tr>{rows}</table>
<p class=note>Example: <code>curl -s https://shbeebcoin.com/api/status</code></p></section>
<section id=trading><h2>Trading API (escrow, for bots)</h2>
<p>Reading the books needs no key. To trade automatically, open the <a href="/wallet/">wallet</a>, go to
<b>Settings &rarr; API keys</b> and create one: it carries your wallet&rsquo;s addresses, so payouts and refunds go back to it.
Send it as <code>Authorization: Bearer shbk_&hellip;</code>. A key places, cancels and takes orders; it can&rsquo;t move coins.
Your program pays each deposit itself (exact amount, to the address the order or take answers with).
Keys allow 600 requests an hour; without one, 30.</p>
<p>Trading fee: each side pays a small percentage of what it receives (<code>trade_fee_bps</code> in <a href="/api/e/coins">/api/e/coins</a>,
<code>fee_bps</code> on every order); refunds are free.</p>
<table class=list><tr><th>Method</th><th>Path</th><th>Does</th></tr>
<tr><td class=mono>POST</td><td class=mono>/api/e/orders</td><td><code>{{"give":"ltc","give_amount":"100000000","get":"btc","get_amount":"120000","hours":24}}</code>
&rarr; order with <code>deposit.address</code> and <code>deposit.amount</code>. Listed once the deposit confirms.
Without a key, also send <code>payout</code> and <code>refund</code> addresses (you then get a <code>token</code> to cancel with).</td></tr>
<tr><td class=mono>POST</td><td class=mono>/api/e/orders/&lt;id&gt;/take</td><td>&rarr; take with a deposit address, amount and a 60-minute deadline.</td></tr>
<tr><td class=mono>POST</td><td class=mono>/api/e/orders/&lt;id&gt;/cancel</td><td>Your own order (by key, or <code>{{"token":"&hellip;"}}</code>) while nobody is paying.</td></tr>
<tr><td class=mono>GET</td><td class=mono>/api/e/me</td><td>Your key&rsquo;s orders and takes with their status and payouts.</td></tr>
<tr><td class=mono>POST</td><td class=mono>/api/e/me/addresses</td><td><code>{{"addresses":{{"btc":"bc1&hellip;"}}}}</code> changes payout/refund addresses.</td></tr>
<tr><td class=mono>POST</td><td class=mono>/api/e/me/revoke</td><td>Turns the key off.</td></tr></table>
<p>Amounts are whole numbers in each coin&rsquo;s smallest unit: satoshis (SHBC, BTC, LTC, DOGE, BCH), gwei (ETH, BNB, POL),
lamports (SOL), sun (TRX), and 6-decimal units for USDT and USDC. Coin ids: <code>shbc btc ltc doge bch eth bnb pol usdc usdt usdcpol sol tron usdttrx</code>.
Prices in books are quote per base: <code>ltc/btc</code> at 0.012 means 1 LTC for 0.012 BTC. Orders fill whole.</p>
<p class=note><code>curl -s "https://shbeebcoin.com/api/e/book?market=shbc/ltc"</code></p></section>"""
    return layout("API", body, "/api")


def api_chain():
    c = chain
    return {"height": stats.get("main", {}).get("height"),
            "blocks": [{"height": h, "hash": c[h]["hash"], "time": c[h]["time"], "difficulty": c[h]["diff"],
                        "txs": c[h]["ntx"], "size": c[h]["size"], "paid_to": c[h]["miner"]} for h in sorted(c, reverse=True)[:HISTORY]]}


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
    return layout(title, f'<p class=crumbs><a href="/explorer">Explorer</a>{crumbs}</p>{body}', "/explorer")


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
    b = main_rpc("getblock", h, 3)                  # 3: inputs carry the output they spend (address, amount)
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


FLOW_MAX = 12                 # lines per side before "+N more"


def flow_side(items):
    """<ul> of (html, amount sats or None) lines, merged by html, capped at FLOW_MAX."""
    merged = {}
    for what, v in items:
        merged[what] = (merged.get(what) or 0) + v if v is not None else merged.get(what)
    lines = [f'<li><span>{w}</span><b>{amt(v) if v is not None else ""}</b></li>' for w, v in list(merged.items())[:FLOW_MAX]]
    if len(merged) > FLOW_MAX:
        lines.append(f'<li class=note>+{len(merged) - FLOW_MAX:,} more</li>')
    return "<ul>" + "".join(lines) + "</ul>"


def short_link(a):
    return f'<a class=mono href="/address/{html.escape(a)}" title="{html.escape(a)}">{html.escape(short_addr(a))}</a>'


def tx_flow(tx, blockhash):
    """A block's transaction: ID, what it is, and which addresses paid which."""
    ins = []
    for i in tx["vin"]:
        if "coinbase" in i:
            ins.append(("New coins (block reward + fees)", None))
            continue
        po = i.get("prevout") or {}
        a = addr_of(po.get("scriptPubKey", {})) if po else None
        ins.append((short_link(a) if a else f'<span class=mono>{i["txid"][:10]}…:{i["vout"]}</span>',
                    sats(po["value"]) if po else None))
    outs = []
    for o in tx["vout"]:
        spk = o["scriptPubKey"]
        hx = op_return_hex(spk)
        if hx is not None:
            text = ("Witness commitment (technical; every block has one)" if hx.startswith("aa21a9ed") else
                    re.sub(r"<[^>]+>", "", describe_data(hx)[0]))          # plain words; links live on the tx page
            outs.append((f'<span class=note>{html.escape(text[:90])}</span>', None if not o["value"] else sats(o["value"])))
        else:
            a = addr_of(spk)
            outs.append((short_link(a) if a else f'<span class=mono>{html.escape(spk.get("type", ""))}</span>', sats(o["value"])))
    total = sum(sats(o["value"]) for o in tx["vout"])
    fee = f' &middot; fee {amt(sats(tx["fee"]))}' if tx.get("fee") else ""
    return (f'<div class=txf><div class=txh><a class=mono href="/tx/{tx["txid"]}?b={blockhash}">{tx["txid"][:20]}…</a>'
            f'{tx_kind(tx)}<span class=note>{amt(total)}{fee}</span></div>'
            f'<div class=flow><div><h5>From</h5>{flow_side(ins)}</div><div class=arrow>&rarr;</div>'
            f'<div><h5>To</h5>{flow_side(outs)}</div></div></div>')


def page_block(ref):
    h = main_rpc("getblockhash", int(ref)) if re.fullmatch(r"\d{1,9}", ref) else ref
    if not re.fullmatch(r"[0-9a-f]{64}", h):
        raise NotFound("not a block")
    b = block_verbose(h)
    tip = main_rpc("getblockcount")
    prev = f'<a href="/block/{b["height"] - 1}">&larr; {b["height"] - 1:,}</a>' if b["height"] > 0 else "<span></span>"
    nxt = f'<a href="/block/{b["height"] + 1}">{b["height"] + 1:,} &rarr;</a>' if b["height"] < tip else "<span></span>"
    txs = "".join(tx_flow(tx, h) for tx in b["tx"][:200])
    more = (f'<p class=note>Showing the first 200 of {len(b["tx"]):,} transactions.</p>' if len(b["tx"]) > 200 else "")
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
            f'<section><h2>{len(b["tx"])} transaction{"s" if len(b["tx"]) != 1 else ""}</h2>{txs}{more}</section>')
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
        who = addr_link(addr_of(po["scriptPubKey"])) if po and addr_of(po["scriptPubKey"]) else "unknown"
        ins.append(f'<tr><td>{who}</td><td class=mono><a href="/tx/{i["txid"]}">{i["txid"][:16]}…:{i["vout"]}</a></td>'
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
            f'<section><h2>From</h2><table class=list><tr><th>Address</th><th>Coins spent</th><th class=num>Amount</th></tr>'
            f'{"".join(ins)}</table></section>'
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
                       "coinbase": bool(u.get("coinbase"))} for u in sorted(res["unspents"], key=lambda u: -u["height"])[:100]],
            "history": address_history_json(a)}


def address_history_json(a):
    """Newest 100 history rows from the node's address index ([] if it has none)."""
    try:
        h = main_rpc("getaddresshistory", a, 100, 0)
    except NotFound:
        return []
    return [{"height": x["height"], "time": x.get("time"), "txid": x["txid"], "received": sats(x["received"]),
             "sent": sats(x["sent"]), "coinbase": x["coinbase"]} for x in h["history"]]


HIST_PAGE = 100


_net = {}          # address -> (index height, txcount, net in, net out) in sats
NET_MAX_TXS = 20000


def net_totals(a, hist):
    """Per-transaction net totals: a transaction that spends from the address and pays change back to it counts only
    the difference, so a wallet moving its own coins doesn't inflate both "received" and "sent". None if too busy."""
    key = (hist["height"], hist["txcount"])
    got = _net.get(a)
    if got and got[0] == key:
        return got[1], got[2]
    if hist["txcount"] > NET_MAX_TXS:
        return None
    inn = out = 0
    for skip in range(0, hist["txcount"], 1000):
        for x in main_rpc("getaddresshistory", a, 1000, skip)["history"]:
            d = sats(x["received"]) - sats(x["sent"])
            inn, out = (inn + d, out) if d > 0 else (inn, out - d)
    if len(_net) > 2000:
        _net.clear()
    _net[a] = (key, inn, out)
    return inn, out


def page_address(a, page=1):
    res = address_scan(a)
    utxos = sorted(res["unspents"], key=lambda u: -u["height"])
    try:
        hist = main_rpc("getaddresshistory", a, HIST_PAGE, (max(1, page) - 1) * HIST_PAGE)
    except NotFound:
        hist = None                                      # this node runs without -addressindex
    total = hist["txcount"] if hist else 0
    pages = max(1, (total + HIST_PAGE - 1) // HIST_PAGE)
    page = min(max(1, page), pages)
    rows = []
    for x in (hist or {}).get("history", []):
        h, t, txid, bh, cb = x["height"], x.get("time", 0), x["txid"], x.get("blockhash", ""), x["coinbase"]
        r, sn = sats(x["received"]), sats(x["sent"])
        net = r - sn
        sign = "+" if net > 0 else "&minus;" if net < 0 else ""
        rows.append(f'<tr><td><a href="/block/{h}">{h:,}</a></td>'
                    f'<td class=nowrap>{time.strftime("%b %-d, %H:%M", time.gmtime(t))}</td>'
                    f'<td class=mono><a href="/tx/{txid}?b={bh}">{txid[:12]}…</a>{MINED_TAG if cb else ""}</td>'
                    f'<td class="num nowrap {"pos" if net > 0 else "neg" if net < 0 else ""}" '
                    f'title="received {amt(r)}, sent {amt(sn)}">{sign}{amt(abs(net))}</td></tr>')
    pager = ""
    if pages > 1:
        q = lambda n: f'/address/{html.escape(a)}?page={n}'
        pager = (f'<div class=pager>{f"<a href={q(page - 1)}>&larr; Newer</a>" if page > 1 else "<span></span>"}'
                 f'<span class=note>Page {page} of {pages}</span>'
                 f'{f"<a href={q(page + 1)}>Older &rarr;</a>" if page < pages else "<span></span>"}</div>')
    tip = (stats.get("main") or {}).get("height", 0)
    building = ('<p class=note>This node keeps no address index, so there is no history to show.</p>' if hist is None else
                f'<p class=note>The node is still building its address index (block {hist["height"]:,} of {tip:,}); '
                f'reload in a moment.</p>' if hist["height"] < tip - 1 else "")
    hist_html = (f'<div class=scrollx><table class=list><tr><th>Block</th><th>When (UTC)</th><th>Transaction</th>'
                 f'<th class=num>Change</th></tr>{"".join(rows)}</table></div>{pager}'
                 if rows else '<p class=note>No confirmed transactions yet.</p>')
    urows = "".join(f'<tr><td class=mono><a href="/tx/{u["txid"]}?b={u["blockhash"]}">{u["txid"][:24]}…:{u["vout"]}</a>'
                    f'{MINED_TAG if u.get("coinbase") else ""}</td>'
                    f'<td><a href="/block/{u["height"]}">{u["height"]:,}</a></td><td class=num>{amt(sats(u["amount"]))}</td></tr>'
                    for u in utxos[:200])
    more = f'<p class=note>Showing the newest 200 of {len(utxos):,}.</p>' if len(utxos) > 200 else ""
    try:
        net = net_totals(a, hist) if hist else None
    except Exception:
        net = None
    got, gone = net if net else ((sats(hist["received"]), sats(hist["sent"])) if hist else (None, None))
    body = (f'<h1 class=page>{html.escape(a)}</h1>'
            + figs([(amt(sats(res["total_amount"])), "balance"),
                    (amt(got) if hist else "–", "received in total"),
                    (amt(gone) if hist else "–", "sent in total"), (f"{total:,}" if hist else "–", "transactions")])
            + ('<p class=note>Totals count each transaction once, by what it changed here: change a wallet pays back to '
               'this address isn\'t counted as both sent and received. Coins sent elsewhere can still belong to the same '
               'wallet, because wallets move change and gather coins between their own addresses.</p>' if hist else "")
            + f'<section><h2>History</h2>{building}{hist_html}</section>'
            f'<section><h2>Unspent outputs ({len(utxos):,})</h2><table class=list><tr><th>Output</th><th>Block</th>'
            f'<th class=num>Amount</th></tr>{urows}</table>{more}'
            f'<p class=note>Mined coins can be spent 100 blocks after the block that made them. Unconfirmed transactions '
            f'show up here once they are in a block.</p></section>')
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
            f'<tr><th>Model after</th><td class=mono>{t["next_model"]}<br>{model_download(t["next_model"], parts=t.get("next_merged_from"))}</td></tr>'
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
            pg = qs.get("page", "1")
            return "200", page_address(ref, int(pg) if pg.isdigit() and len(pg) < 7 else 1)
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
# Public domains. The AI site lives on its own domain; the coin site answers everything else
# (its own domain, the bare IP, the Tailscale address).
AI_HOSTS = ("sloanshbeeb.com", "www.sloanshbeeb.com")
COIN_HOST = "shbeebcoin.com"
TLS_HOSTS = set()        # domains with an HTTPS certificate (filled by tls_context)


def request_host(data):
    m = re.search(rb"\r\nHost:[ \t]*([A-Za-z0-9.-]{1,253})(?::\d+)?[ \t]*\r\n", data, re.I)
    return m.group(1).decode().lower().rstrip(".") if m else ""


async def proxy_to(target, data, reader, writer):
    """Passes the whole HTTP exchange to a local web server (streams both ways, so live updates work)."""
    host, port = target.rsplit(":", 1)
    try:
        up_r, up_w = await asyncio.open_connection(host, int(port))
    except OSError:
        writer.write(respond("502 Bad Gateway", b"the site is restarting, try again in a moment\n", "text/plain"))
        return
    up_w.write(data)
    await asyncio.gather(pipe(reader, up_w), pipe(up_r, writer))
BASE = contextvars.ContextVar("BASE", default="")
PAGE_PATH = contextvars.ContextVar("PAGE_PATH", default="/")
COIN_SITE = "https://shbeebcoin.com"
ESCROW_UPSTREAM = os.environ.get("SHBEEB_ESCROW", "127.0.0.1:8098")
BRAND_FILES = {"/og.png": "og.png", "/favicon.png": "favicon.png", "/favicon.ico": "favicon.png",
               "/apple-touch-icon.png": "apple-touch-icon.png"}
INDEXNOW_KEY = "1389f5978f911cf4136d1183a5351a5e"
# Search-engine description of the site and the software (home page only).
JSONLD = ('<script type="application/ld+json">' + json.dumps({"@context": "https://schema.org", "@graph": [
    {"@type": "WebSite", "name": "Shbeeb Coin", "url": "https://shbeebcoin.com/"},
    {"@type": "SoftwareApplication", "name": "Shbeeb Coin node and GPU miner", "applicationCategory": "FinanceApplication",
     "operatingSystem": "Windows, macOS, Linux", "url": "https://shbeebcoin.com/mine",
     "downloadUrl": "https://github.com/shbeebsloan-cyber/shbeeb-chain/releases",
     "offers": {"@type": "Offer", "price": "0", "priceCurrency": "USD"},
     "description": "A Bitcoin Core fork where GPU mining (ShbeebHash, matrix multiplication) also trains an open AI model.",
     "sameAs": ["https://github.com/shbeebsloan-cyber/shbeeb-chain", "https://discord.gg/hmAFEsrgeq", "https://x.com/shbeeb_coin",
                "https://shbeebpool.com/coin/", "https://bitcointalk.org/index.php?topic=5602609.0"]}]}) + '</script>')
LINK = re.compile(rb'((?:href|src|action)=["\']?)/(?!/)')


DEFAULT_CSP = "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'"
# Pages with copy buttons may run this site's own /copy.js and nothing else.
SCRIPT_CSP = DEFAULT_CSP + "; script-src 'self'"
SCRIPT_PAGES = {"/mine", "/benchmarks"}
COPY_JS = b"""document.querySelectorAll("div.cmd").forEach(function (box) {
  var code = box.querySelector("code"), bar = document.createElement("div"), b = document.createElement("button");
  bar.className = "bar"; bar.appendChild(b);
  b.type = "button"; b.className = "copy"; b.textContent = "Copy";
  function done(ok) {
    b.textContent = ok ? "Copied" : "Select + copy";
    setTimeout(function () { b.textContent = "Copy"; }, 1600);
  }
  function fallback() {
    var r = document.createRange(), sel = window.getSelection(), ok = false;
    r.selectNodeContents(code); sel.removeAllRanges(); sel.addRange(r);
    try { ok = document.execCommand("copy"); } catch (e) {}
    done(ok);
  }
  b.addEventListener("click", function () {
    var text = code.textContent;
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(function () { done(true); }, fallback);
    } else { fallback(); }
  });
  box.insertBefore(bar, box.firstChild);
});
"""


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
    acme = re.fullmatch(r"/\.well-known/acme-challenge/([A-Za-z0-9_-]{1,200})", path)
    if acme and ARGS.acme_dir:            # Let's Encrypt HTTP-01 check (certbot --webroot writes the token here)
        f = os.path.join(ARGS.acme_dir, ".well-known", "acme-challenge", acme.group(1))
        if os.path.isfile(f):
            writer.write(respond("200 OK", open(f, "rb").read(), "text/plain"))
        else:
            writer.write(respond("404 Not Found", b"no such token\n", "text/plain"))
        return
    host = request_host(data)
    secure = writer.get_extra_info("sslcontext") is not None
    canonical = AI_HOSTS[0] if host in AI_HOSTS else COIN_HOST if host in (COIN_HOST, "www." + COIN_HOST) else None
    if canonical and ((host != canonical) or (not secure and canonical in TLS_HOSTS)):
        scheme = "https" if canonical in TLS_HOSTS else "http"
        target = f"{scheme}://{canonical}{path}" + (f"?{query}" if query else "")
        writer.write(respond("301 Moved Permanently", b"", "text/plain", f"Location: {target}\r\n"))
        return
    if canonical == AI_HOSTS[0]:
        await proxy_to(ARGS.ai_upstream, data, reader, writer)
        return
    for base in BASES:
        if path == base or path.startswith(base + "/"):
            BASE.set(base)
            path = path[len(base):] or "/"
    if path.startswith("/api/w/"):
        await serve_wallet_api(method, path, data, reader, writer)
        return
    if path.startswith("/api/e/"):      # escrow trades (wallet/ESCROW.md), a separate service
        await proxy_to(ESCROW_UPSTREAM, data, reader, writer)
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
    elif path in PAGES or (path.endswith("/") and path[:-1] in PAGES):
        key = path if path in PAGES else path[:-1]
        PAGE_PATH.set(key)
        out = respond("200 OK", (await asyncio.to_thread(PAGES[key][0])).encode(),
                      csp=SCRIPT_CSP if key in SCRIPT_PAGES else None)
    elif path == "/robots.txt":
        out = respond("200 OK", f"User-agent: *\nAllow: /api/supply\nDisallow: /api/\nDisallow: /search\nAllow: /\n\nSitemap: {COIN_SITE}/sitemap.xml\n".encode(),
                      "text/plain; charset=utf-8")
    elif path == "/sitemap.xml":
        locs = "".join(f"<url><loc>{COIN_SITE}{p}</loc></url>" for p in sorted(PAGES) + ["/explorer", "/wallet/"])
        out = respond("200 OK", ('<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                                 + locs + "</urlset>").encode(), "application/xml")
    elif path in BRAND_FILES:                 # link-preview image and icons (files beside this script, in brand/)
        f = os.path.join(os.path.dirname(os.path.abspath(__file__)), "brand", BRAND_FILES[path])
        out = (respond("200 OK", open(f, "rb").read(), "image/png", "Cache-Control: public, max-age=86400\r\n")
               if os.path.exists(f) else respond("404 Not Found", b"not found\n", "text/plain"))
    elif path == f"/{INDEXNOW_KEY}.txt":     # proves to Bing/IndexNow that this site may submit its own pages
        out = respond("200 OK", INDEXNOW_KEY.encode(), "text/plain; charset=utf-8")
    elif path == "/copy.js":
        out = respond("200 OK", COPY_JS, "text/javascript; charset=utf-8", "Cache-Control: no-cache\r\n")
    elif path in ("/api/supply", "/api/supply/circulating", "/api/supply/total", "/api/supply/max"):
        sup = await asyncio.to_thread(supply_info)
        hdr = "Access-Control-Allow-Origin: *\r\nCache-Control: public, max-age=300\r\n"
        if path == "/api/supply":
            out = respond("200 OK", json.dumps(sup).encode(), "application/json", hdr)
        else:
            out = respond("200 OK", sup[path.rsplit("/", 1)[1]].encode(), "text/plain; charset=utf-8", hdr)
    elif path == "/api/chain":
        out = respond("200 OK", json.dumps(api_chain()).encode(), "application/json", "Access-Control-Allow-Origin: *\r\n")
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


def tls_context():
    """TLS for --tls-listen: one certificate per domain from --tls-sites/<domain>/ (picked by SNI), plus the
    older single --tls-cert/--tls-key. None until at least one certificate exists."""
    if not ARGS.tls_listen:
        return None
    import ssl

    def make(cert, key):
        c = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        c.minimum_version = ssl.TLSVersion.TLSv1_2
        c.load_cert_chain(cert, key)
        return c
    by_host = {}
    if ARGS.tls_sites and os.path.isdir(ARGS.tls_sites):
        for name in sorted(os.listdir(ARGS.tls_sites)):
            cert, key = (os.path.join(ARGS.tls_sites, name, f) for f in ("fullchain.pem", "privkey.pem"))
            if os.path.isfile(cert) and os.path.isfile(key):
                by_host[name] = by_host["www." + name] = make(cert, key)
                TLS_HOSTS.add(name)
    default = None
    if ARGS.tls_cert and os.path.isfile(ARGS.tls_cert):
        default = make(ARGS.tls_cert, ARGS.tls_key)
        TLS_HOSTS.add(AI_HOSTS[0])          # the older single certificate is sloanshbeeb.com's
    default = default or next(iter(by_host.values()), None)
    if default and by_host:
        def pick(sslobj, server_name, _ctx):
            if server_name and server_name.lower() in by_host:
                sslobj.context = by_host[server_name.lower()]
        for c in {id(c): c for c in [default, *by_host.values()]}.values():
            c.sni_callback = pick
    return default


async def main():
    host, port = ARGS.listen.rsplit(":", 1)
    server = await asyncio.start_server(handle, host, int(port))
    ctx = tls_context()
    if ctx:      # HTTPS: the same site (the TLS port never carries node traffic: the magic bytes can't arrive in clear)
        thost, tport = ARGS.tls_listen.rsplit(":", 1)
        asyncio.create_task((await asyncio.start_server(handle, thost, int(tport), ssl=ctx)).serve_forever())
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
    ap.add_argument("--tls-listen", help="also serve HTTPS here, e.g. 172.26.3.59:8443 (port 443 is redirected to it)")
    ap.add_argument("--tls-cert", help="certificate chain (PEM); HTTPS starts once this file exists")
    ap.add_argument("--tls-key", help="private key (PEM)")
    ap.add_argument("--tls-sites", help="folder with one <domain>/fullchain.pem + privkey.pem per HTTPS domain")
    ap.add_argument("--ai-upstream", default="127.0.0.1:8789", help="local web server for the Shbeeb AI site (sloanshbeeb.com)")
    ap.add_argument("--acme-dir", help="webroot for Let's Encrypt HTTP-01 tokens (certbot --webroot -w DIR)")
    ARGS = ap.parse_args()
    asyncio.run(main())
