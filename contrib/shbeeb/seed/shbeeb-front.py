#!/usr/bin/env python3
"""One public port for both Shbeeb nodes and web browsers.

Peers start a connection by sending the 4-byte network ID; browsers send "GET ". The first bytes decide:
node traffic is piped to the local node unchanged, anything else gets a small read-only status page and
the installer downloads. Standard library only.

  shbeeb-front.py --listen 0.0.0.0:8090 --datadir ~/.shbeeb --downloads ~/shbeeb-downloads
"""
import faulthandler, signal as _sig
faulthandler.register(_sig.SIGUSR1, all_threads=True)   # kill -USR1 <pid> writes every thread stack to the journal
import argparse
import asyncio
import contextvars
import decimal
import base64
import hashlib
import html
import ipaddress
import json
import math
import os
import re
import shutil
import subprocess
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request

NETWORKS = {  # network ID bytes -> (name, local P2P port, RPC port, data subfolder)
    bytes.fromhex("d3c8c2b1"): ("main", 9733, 9732, ""),  # listed first on the status page
    bytes.fromhex("d3c8c2f4"): ("test", 19733, 19732, "testnet4"),
}
MAX_CLIENTS = 300
HTTP_LIMIT = 8192
SEND_STALL = 60               # seconds a download may make no progress before it is dropped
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


BACKFILL = 40                  # new blocks fetched per refresh on a cold start, so one pass never blocks for minutes

def refresh_chain(tip):
    global chain
    new = {}
    fetched = 0
    for h in range(tip, max(-1, tip - HISTORY - SPEED_WIN - 1), -1):   # extra blocks so every chart point has its history
        old = chain.get(h)
        if old and tip - h >= 6:
            new[h] = old
            continue
        if old and old["hash"] == rpc(MAIN, "getblockhash", h):
            new[h] = old
            continue
        if fetched >= BACKFILL:   # keep older blocks for the next refresh instead of fetching them all at once
            continue
        new[h] = block_summary(h)
        fetched += 1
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


STATS_KEEP = 900              # seconds the last numbers stay up while the node doesn't answer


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
        # A busy node misses a turn now and then: keep showing the last numbers (each page says how old they are)
        # and only call the node down after a while.
        if time.time() - stats.get("main", {}).get("updated", 0) > STATS_KEEP:
            stats.pop("main", None)
        return
    try:
        refresh_chain(s["height"])
        supply_info(refresh=True)
        if s.get("training"):
            refresh_rounds(s["training"]["round"])
            refresh_explorer_rounds(s["height"])
            threading.Thread(target=archive_models, args=(s["training"]["round"],), daemon=True).start()
    except Exception:
        pass


_refresh_lock = threading.Lock()   # the chain refresh runs in its own thread, never the page-render pool

def _refresh_forever():
    while True:
        if _refresh_lock.acquire(blocking=False):
            try:
                refresh()
            except Exception:
                pass
            finally:
                _refresh_lock.release()
        time.sleep(20)

async def refresher():
    threading.Thread(target=_refresh_forever, daemon=True).start()


def ago(t):
    s = max(0, int(time.time() - t))
    return f"{s} s" if s < 120 else f"{s // 60} min" if s < 7200 else f"{s // 3600} h"


def downloads():
    try:
        return sorted(f for f in os.listdir(ARGS.downloads) if re.fullmatch(r"[\w.\-]+\.zip", f))
    except OSError:
        return []


def dl_url(f, full=False):
    """/downloads/<f>?v=<its modification time>: a replaced package gets a new URL, so no cache hands out the old one."""
    try:
        v = int(os.path.getmtime(os.path.join(ARGS.downloads, f)))
    except OSError:
        v = 0
    return f"{PUBLIC_URL if full else ''}/downloads/{f}?v={v}"


COIN_SVG = """<svg class=mark viewBox="0 0 64 64" aria-hidden=true><circle cx=32 cy=32 r=30 fill=none
stroke=currentColor stroke-width=2.5 /><circle cx=32 cy=32 r=24.5 fill=none stroke=currentColor stroke-width=1 />
<g fill=currentColor>{cells}</g></svg>"""
# A 4x4 matrix of cells, half filled: ShbeebHash is a matrix multiply.
COIN_CELLS = "".join(f'<rect x="{19 + 7 * c}" y="{19 + 7 * r}" width=5 height=5 rx=1 '
                     f'{"" if (r * 5 + c * 3) % 4 < 2 else "fill-opacity=.22"} />'
                     for r in range(4) for c in range(4))
# Shown on every page while v0.2.6 is new. v0.2.5 stays valid: only older versions have to update.
UPGRADE_BANNER = ('<p class=upgrade><b>v0.2.6 is out: recommended, not mandatory.</b> '
                  'It keeps nodes from falling behind, especially on small servers. Pool miners don&rsquo;t need to do '
                  'anything. Only nodes older than v0.2.5 have to update to stay on the network. '
                  '<a href="/mine">Download</a> &middot; '
                  '<a href="https://github.com/shbeebsloan-cyber/shbeeb-chain/releases/tag/v0.2.6">Release notes</a></p>')

CSS = """.upgrade{margin:14px 0 0;padding:10px 14px;border:1px solid #c2410c;border-radius:8px;background:#c2410c14;font-size:14px;line-height:1.45}
:root{--paper:#f4f1ea;--ink:#16140f;--soft:#5f5a4f;--rule:#d9d3c4;--accent:#c2410c}
*{box-sizing:border-box}
body{margin:0;background:var(--paper);color:var(--ink);font:17px/1.6 "Iowan Old Style","Palatino Linotype",Palatino,Georgia,serif}
.wrap{max-width:980px;margin:0 auto;padding:0 28px}
header{border-bottom:1px solid var(--ink);padding:18px 0;font:600 13px/1 ui-sans-serif,system-ui,sans-serif;
  letter-spacing:.08em;text-transform:uppercase;display:flex;justify-content:space-between;align-items:center}
header nav a{margin-left:14px;color:var(--ink);text-decoration:none;white-space:nowrap;display:inline-block} header nav a:hover{color:var(--accent)}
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
a.brand{color:inherit;text-decoration:none;white-space:nowrap} @media (min-width:1041px){header nav{font-size:12px;letter-spacing:.05em}}
p.upgrade+h1.page{margin-top:28px} .pfacts code{overflow-wrap:anywhere} .pfacts th{white-space:nowrap}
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
            f'transformers tok-t1, ~17M, tok-t2, ~126M, and tok-t3, ~319M); its SHA256 is the fingerprint '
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
            out.append(f'<a class=dl href="{html.escape(dl_url(f))}"><b>{name}</b>'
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
            out.append(f'<a class=dl href="{html.escape(dl_url(f))}"><b>{name} app</b><span>{sub} &middot; {size:.0f} MB</span></a>')
    return "".join(out)


def schedule_text(t):
    sc, rule = t["schedule"], t.get("rule") or {}
    if sc["name"] == "complete":
        return "complete &middot; waiting for the next model"
    if sc.get("active") is False:
        ph = sc.get("phase", 0)
        if ph >= 10:                       # tok-t3 is done; the chat fine-tune isn't scheduled yet
            return f'{html.escape(sc["name"])} &middot; tok-t3 is done; waiting for the chat fine-tune upgrade'
        h = rule.get("model2_height" if ph < 4 else "ladder_height" if ph < 7 else "transformer_height" if ph < 8
                     else "tokt2_height" if ph < 9 else "tokt3_height")
        return (f'{html.escape(sc["name"])} &middot; the last model is done; the next one starts training at block '
                f'{h:,}' if h else f'{html.escape(sc["name"])} &middot; waiting for its upgrade to activate')
    return (f'{html.escape(sc["name"])} &middot; {sc["scored_rounds"]} scored round{"s" if sc["scored_rounds"] != 1 else ""}, '
            f'{sc["rounds_without_progress"]} without progress (moves on after {rule.get("min_rounds", "?")}+ rounds and '
            f'{rule.get("patience", "?")} in a row without progress)')


# ---------------------------------------------------------------- site pages (main network only)
NAV = [("/", "Home"), ("/about", "The coin"), ("/training", "AI"), ("/mine", "Mine"), ("/pools", "Pools"), ("/network", "Network"),
       ("/explorer", "Explorer"), ("/trade", "Trade"), ("/gpu-rental", "GPU rental"), ("/get-wallet", "Wallet"), ("/api", "API")]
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
{UPGRADE_BANNER}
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


def supply_info(refresh=False):
    """Circulating = value of every unspent coin per the node (unclaimed trainer pay and the unspendable genesis
    output aren't in the UTXO set). Falls back to the issuance schedule if the node can't answer.
    The count is slow, so the refresh thread makes it and pages show the last one."""
    if _supply["v"] and not (refresh and time.time() - _supply["t"] >= SUPPLY_TTL):
        return _supply["v"]
    with _supply_lock:
        if _supply["v"] and not refresh:          # another request made it while this one waited
            return _supply["v"]
        try:
            u = rpc(MAIN, "gettxoutsetinfo", "none")
            sats, height, how = round(u["total_amount"] * COIN), u["height"], "utxo set (gettxoutsetinfo)"
        except Exception:
            if _supply["v"] and "utxo" in _supply["v"]["method"]:
                return _supply["v"]               # keep the last real count; tried again at the next refresh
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
    head = """<div class=aihero><span class=aikicker>Proof of training</span><h1>Shbeeb AI</h1>
<p>Every block also trains an open AI model. Miners and trainers run the same exact integer maths on their own
GPUs, check each other&rsquo;s work, and the network keeps the result. Download any model, or try one right here:
it runs on your own device and nothing you type leaves it.</p></div>"""
    now = ai_now(t, m) if t else f"<div class=aicard>{STARTING}</div>"
    body = f"""<style>{AI_CSS}</style><canvas id=dots class=dots aria-hidden=true></canvas>
<div class=ai>{head}
<div class=aigrid>{now}{ai_playground(t)}</div>
{ai_models(t)}
<section class=aicard>{chart_rounds()}</section>
<section class=aicard><h2>How it works</h2><div class=cols><div>
<h3>A quarter of each reward pays for real training.</h3>
<p>Every 60 blocks is a training round. Trainers take the current model, run an exact, reproducible training
pass on their GPU or CPU, and commit a fingerprint of the result on chain. Other trainers are then randomly
paired to re-run a slice of that work and check it.</p>
<p>Trainers whose work checks out split 25% of the next round's block rewards, and every accepted trainer&rsquo;s
work is averaged into the next model. Because training is done in integers, a Mac, a Windows PC and a Linux
server produce bit-for-bit identical results.</p></div><div>
<p><b>It moves on by itself.</b> Every node measures each round&rsquo;s verified score. A model pretrains until it
stops improving (at least {AI_RULE_TEXT}), then fine-tunes the same weights on a focused text at half the
learning rate until that levels off too, then the next, bigger model starts. No vote or developer key is involved:
every node reaches the same answer from the chain.</p>
<p><b>Deposits and disputes.</b> Each training commit puts down a 10 SHBC deposit, and a round&rsquo;s pay arrives
two rounds later. In between, anyone can dispute a commit for a 1 SHBC bond; a jury of the next round&rsquo;s
trainers replays it. A cheater loses their deposit to whoever caught them.</p>
<p>Want to train? See <a href="/mine#train">Earn by training</a>.</p></div></div></section></div>
<script src="/ai/dots.js?v={AI_JS_V}" defer></script><script type=module src="/ai/playground.js?v={AI_JS_V}"></script>"""
    return layout("Shbeeb AI: training and playground", body, "/training")


AI_RULE_TEXT = "24 rounds, then 12 rounds in a row without progress"


def ai_now(t, m):
    sc, rule = t.get("schedule") or {}, t.get("rule") or {}
    L = t["length"]
    into = min(m["height"] - t["first_height"] + 1, L)
    secs = avg_interval(HISTORY) or TARGET
    phase = sc.get("phase", 0)
    model, kind = STAGES[phase] if phase < len(STAGES) else (sc.get("name", "?"), "")
    commit_phase = "trainers committing" if into <= L // 2 else "checkers verifying"
    rnd = (f'<div class=airow><span>Round {t["round"]:,} &middot; {commit_phase}</span><span>{into} / {L} blocks</span></div>'
           f'<div class=aibar><i style="width:{100 * into / L:.1f}%"></i></div>')
    if sc.get("active") is False or sc.get("name") == "complete":
        steps = f'<p class=aimuted>{schedule_text(t)}</p>'
    else:
        mn, pat = rule.get("min_rounds", 24), rule.get("patience", 12)
        s, w = sc.get("scored_rounds", 0), sc.get("rounds_without_progress", 0)
        left = max(mn - s, pat - w, 1)                    # rounds, counting this one, if nothing improves from now on
        blocks = (left - 1) * L + (L - into + 1)
        nxt = STAGES[phase + 1] if phase + 1 < len(STAGES) else None
        ft_next = nxt and nxt[0] == model
        label = {"pretrain": "Pretraining", "finetune": "Fine-tuning"}.get(kind, kind.capitalize())
        done = min(s / max(s + left, 1), 1)
        cur = (f'<div class=aistep><div class=airow><b>{label} {model}</b><span>{s} rounds done</span></div>'
               f'<div class=aibar><i style="width:{100 * done:.1f}%"></i></div>'
               f'<p>At least <b>{left} more round{"s" if left != 1 else ""}</b> (about <b>{dur(blocks * secs)}</b>). '
               f'{w} of the last rounds made no progress; it moves on after {pat} in a row (and {mn}+ rounds), '
               f'so every improvement restarts that count.</p></div>')
        if ft_next:
            ft_blocks = max(mn, pat) * L
            after = STAGES[phase + 2][0] if phase + 2 < len(STAGES) else None
            nxt_html = (f'<div class=aistep><div class=airow><b>Then fine-tuning {model}</b><span>next</span></div>'
                        f'<div class=aibar><i style="width:0"></i></div>'
                        f'<p>At least {max(mn, pat)} rounds (about {dur(ft_blocks * secs)}) on a focused text at half the '
                        f'learning rate{f", then <b>{after}</b> starts" if after else ""}. So the next model is at least '
                        f'<b>{dur((blocks + ft_blocks) * secs)}</b> away.</p></div>')
        elif nxt:
            nxt_html = (f'<div class=aistep><div class=airow><b>Then {nxt[0]}</b><span>next model</span></div>'
                        f'<div class=aibar><i style="width:0"></i></div><p>Starts from fresh weights when '
                        f'{model} is done: at least <b>{dur(blocks * secs)}</b> from now.</p></div>')
        else:
            nxt_html = ""
        steps = cur + nxt_html
    return (f'<section class="aicard ainow"><h2>Training now</h2>{rnd}{steps}'
            f'<p class=aimuted>Times use the network&rsquo;s recent pace of one block every {dur(secs)}. '
            f'&ldquo;At least&rdquo; because a model keeps going for as long as it keeps getting better. '
            f'<a href="/round/{t["round"]}">This round&rsquo;s trainers &rarr;</a></p></section>')


def ai_downloads(t):
    """{model: {"final": entry or None, "entries": [...]}} from the archive."""
    out = {}
    for e in sorted(model_archive().get("phases", {}).values(), key=lambda e: e["round"]):
        out.setdefault(e["model"], []).append(e)
    return out


def ai_dl(e, label):
    return (f'<a class=aidl href="/models/{e["sha256"]}.bin" download="{archive_name(e)}">{label}'
            f'<span>{e["size"] / 1e6:.1f} MB</span></a>')


def ai_models(t):
    cur = (t or {}).get("schedule", {}).get("phase", 0) if t else 0
    have = ai_downloads(t)
    rows = []
    for name, weights, text in MODEL_LADDER:
        idx = [i for i, (mm, _) in enumerate(STAGES) if mm == name]
        if name in LATER:
            rule = (t or {}).get("rule") or {}
            sched = "slm_height" in rule
            if name == "Forever" and rule.get("forever_height"):
                rows.append(f'<tr><td><b>{name}</b><small>{text}</small></td><td>{weights}</td><td><span class=aipill>'
                            f'block {rule["forever_height"]:,}</span></td><td><span class=aimuted>set in the rules; '
                            f'{rule["forever_height"] - (stats.get("main") or {}).get("height", 0):,} blocks from now</span></td></tr>')
                continue
            note = "" if sched else ("<span class=aimuted>built; its start isn&rsquo;t scheduled yet "
                                     "(a network upgrade sets it)</span>")
            rows.append(f'<tr><td><b>{name}</b><small>{text}</small></td><td>{weights}</td><td><span class=aipill>'
                        f'{"upcoming" if sched else "planned"}</span></td><td>{note}</td></tr>')
            continue
        if not idx:
            continue
        ents = have.get(name, [])
        if max(idx) < cur:
            state = "<span class='aipill done'>finished</span>"
            dl = ai_dl(ents[-1], "Download") if ents else ('<span class=aimuted>No copy kept: it finished before this '
                                                            'site started keeping finished models</span>')
        elif min(idx) <= cur:
            kind = STAGES[cur][1]
            state = f"<span class='aipill live'>training now &middot; {kind}</span>"
            curent = next((e for e in reversed(ents) if e["fp"] == t["model"]), None) if t else None
            dl = ai_dl(curent, f"Download current (round {curent['round'] + 1:,})") if curent else \
                '<span class=aimuted>fresh weights this round; a download appears after it</span>'
            pre = [e for e in ents if e["phase"].endswith("pretrain") and e is not curent]
            if kind == "finetune" and pre:
                dl += ai_dl(pre[-1], "Pretrained only")
        else:
            state = "<span class=aipill>upcoming</span>"
            dl = ""
        rows.append(f'<tr><td><b>{name}</b><small>{text}</small></td><td>{weights}</td><td>{state}</td><td>{dl}</td></tr>')
    return (f'<section class=aicard><h2>Models</h2><p class=aimuted>Every model the network has trained, in order. '
            f'Each file is the exact network model (for a round that averages several trainers, this site averages them '
            f'for you). Load one with <code>ptrain.from_bytes()</code> from the trainer folder of any '
            f'<a href="/get-wallet">download package</a>.</p>'
            f'<div class=aitable><table><tr><th>Model</th><th>Weights</th><th>Status</th><th>Download</th></tr>'
            f'{"".join(rows)}</table></div>'
            f'<p class=aimuted>Also on Hugging Face: <a href="https://huggingface.co/shbeebAI/shbeeb-network-model">the '
            f'network&rsquo;s model</a> with a script to run it, and <a href="https://huggingface.co/shbeebAI/shbeeb-600m-chat">'
            f'Shbeeb 600M Chat</a>, a separate chat model trained from scratch on a cloud GPU (not by the network).</p>'
            f'</section>')


def ai_playground(t):
    have = ai_downloads(t)
    opts = []
    for name, weights, _ in MODEL_LADDER:
        ents = have.get(name)
        if not ents or name not in PLAYABLE:
            continue
        e = ents[-1]
        live = t and e["fp"] == t["model"]
        opts.append({"id": e["sha256"], "url": f'/models/{e["sha256"]}.bin', "size": e["size"],
                     "label": f'{name} &middot; {weights} weights' + (" &middot; training now" if live else " &middot; finished"),
                     "name": name})
    opts.reverse()                                        # newest first
    data = html.escape(json.dumps(opts), quote=True)
    return (f'<section class="aicard aipg"><h2>Playground</h2>'
            f'<div id=pg data-models="{data}"><p class=aimuted>The playground needs JavaScript.</p></div>'
            f'<p class=aimuted>These early models read text one byte at a time and learn to continue it '
            f'(byte-v2 is learning C++ source code), so they write what comes next rather than answer questions. '
            f'The chat models come after tok-t3. The first message downloads the model once '
            f'and keeps it in your browser.</p></section>')


STAGES = [("byte-v1", "pretrain"), ("byte-v1", "finetune"), ("byte-v2", "pretrain"), ("byte-v2", "finetune"),
          ("byte-v3", "pretrain"), ("byte-v4", "pretrain"), ("byte-v5", "pretrain"), ("tok-t1", "pretrain"),
          ("tok-t2", "pretrain"), ("tok-t3", "pretrain")]          # training/protocol.py STAGES (main network)
MODEL_LADDER = [("byte-v1", "410 thousand", "Bitcoin Core&rsquo;s documentation"),
                ("byte-v2", "2.4 million", "Bitcoin Core&rsquo;s C++ source"),
                ("byte-v3", "5.9 million", "40 public-domain books and Python&rsquo;s code"),
                ("byte-v4", "11 million", "the same books and code"),
                ("byte-v5", "24 million", "the same books and code"),
                ("tok-t1", "17 million", "the same text, as whole words (the first transformer)"),
                ("tok-t2", "126 million", "the same text (GPT-2 small&rsquo;s size)"),
                ("tok-t3", "319 million", "the same text (GPT-2 medium&rsquo;s size), the last pretrained model"),
                ("Shbeeb SLM", "126 million", "conversations and Shbeeb&rsquo;s own docs: the first chat model"),
                ("Shbeeb AI 2", "320 million", "the same conversations with twice the context; must beat Shbeeb SLM"),
                ("Shbeeb AI 3", "573 million", "the same, bigger again; must beat Shbeeb AI 2"),
                ("Shbeeb AI subjects", "573 million", "Shbeeb AI 3 trained further on one subject at a time: AI, crypto, "
                 "retail, code, science, maths, finance and history, round and round"),
                ("Forever", "573 million", "from block 20,000,000 the model never moves on: it keeps training for good")]
LATER = {"Shbeeb SLM", "Shbeeb AI 2", "Shbeeb AI 3", "Shbeeb AI subjects", "Forever"}   # need training_slm_height
PLAYABLE = {"byte-v1", "byte-v2", "byte-v3", "byte-v4", "byte-v5"}   # what ai/shbeeb-model.mjs can run
AI_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ai")
AI_FILES = {"dots.js", "playground.js", "worker.js", "shbeeb-model.mjs"}
AI_JS_V = "1"


# ---- model archive: the last model of every training phase, as one file (merged rounds averaged here)
_archive_lock = threading.Lock()
_archive_state = {"round": None}


def models_dir():
    return ARGS.models


def model_archive():
    try:
        with open(os.path.join(models_dir(), "models.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"phases": {}}


def archive_name(e):
    return f'shbeeb-{e["model"]}-{e["phase"].split()[-1]}-round{e["round"] + 1}.bin'


def archive_round(e):
    """Keep round e's resulting model (when it continues the same model) as the newest file of its phase."""
    t = rpc(MAIN, "gettraininginfo", e)
    if not t.get("complete"):
        return
    name = (t.get("schedule") or {}).get("name") or ""
    after = (t.get("schedule_after") or {}).get("name") or name
    model = name.split()[0] if name else ""
    if model not in PLAYABLE or after.split()[0] != model:      # next round starts a new model from fresh weights
        return
    idx = model_archive()
    old = idx["phases"].get(name)
    if old and old["round"] >= e:
        return
    fp, parts = t["next_model"], t.get("next_merged_from") or []
    d = models_dir()
    os.makedirs(d, exist_ok=True)
    tmp = os.path.join(d, "incoming.bin")
    if parts:
        srcs = [model_path(p) for p in parts]
        if not all(os.path.isfile(s) for s in srcs):
            return
        subprocess.run([NODE, os.path.join(AI_DIR, "merge.mjs"), tmp] + srcs, check=True, timeout=600,
                       capture_output=True)
    else:
        if not model_file(fp) or model_pieces(fp):
            return
        shutil.copyfile(model_path(fp), tmp)
    h = hashlib.sha256()
    with open(tmp, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    sha = h.hexdigest()
    os.replace(tmp, os.path.join(d, f"{sha}.bin"))
    entry = {"phase": name, "model": model, "round": e, "fp": fp, "merged": len(parts), "sha256": sha,
             "size": os.path.getsize(os.path.join(d, f"{sha}.bin")), "time": int(time.time())}
    idx["phases"][name] = entry
    with open(os.path.join(d, "models.json.tmp"), "w") as f:
        json.dump(idx, f, indent=1)
    os.replace(os.path.join(d, "models.json.tmp"), os.path.join(d, "models.json"))
    if old and old["sha256"] != sha and all(x["sha256"] != old["sha256"] for x in idx["phases"].values()):
        try:
            os.remove(os.path.join(d, f'{old["sha256"]}.bin'))
        except OSError:
            pass


def archive_models(rnd):
    """Background: archive the rounds that just finished (once per round)."""
    if _archive_state["round"] == rnd or not _archive_lock.acquire(blocking=False):
        return
    try:
        for e in (rnd - 2, rnd - 1):
            if e >= 0:
                archive_round(e)
        _archive_state["round"] = rnd
    except Exception as ex:
        print("model archive:", ex, flush=True)
    finally:
        _archive_lock.release()


NODE = shutil.which("node") or "/usr/bin/node"


AI_CSS = """
:root{--paper:#05070d;--ink:#e6ebf5;--soft:#8a94ab;--rule:#1d2436;--accent:#5eead4}
body{background:radial-gradient(1200px 700px at 80% -10%,#0f2a3a 0,transparent 60%),radial-gradient(900px 600px at -10% 30%,#1a1240 0,transparent 55%),#05070d;color:#e6ebf5}
.dots{position:fixed;inset:0;width:100vw;height:100vh;z-index:0;pointer-events:none}
.wrap{position:relative;z-index:1;max-width:1240px}
header{border-bottom-color:#1d2436} header nav a,.brand{color:#e6ebf5} header nav a.on{color:#5eead4}
footer{border-top-color:#1d2436!important;color:#8a94ab} footer a{color:#c4cbe0}
.ai{font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,Roboto,sans-serif;padding:8px 0 24px}
.ai a{color:#5eead4} .ai code{background:#111827;border:1px solid #1d2436;border-radius:5px;padding:1px 5px;font-size:13px}
.ai h2{font-size:18px;margin:0 0 12px;letter-spacing:-.01em} .ai h3{font-size:15px;margin:0 0 6px}
.aihero{padding:42px 0 26px;max-width:820px}
.aikicker{font:600 11px/1 ui-monospace,Menlo,monospace;letter-spacing:.18em;text-transform:uppercase;color:#5eead4}
.aihero h1{font-size:56px;line-height:1.05;margin:12px 0 14px;letter-spacing:-.035em;background:linear-gradient(90deg,#fff,#a5f3fc 45%,#a78bfa);-webkit-background-clip:text;background-clip:text;color:transparent}
.aihero p{font-size:17px;color:#aeb7cc;margin:0}
.aicard{background:rgba(13,18,30,.72);border:1px solid #1d2436;border-radius:16px;padding:20px 22px;margin:0 0 16px;backdrop-filter:blur(8px);-webkit-backdrop-filter:blur(8px);box-shadow:0 0 0 1px rgba(94,234,212,.03),0 20px 50px rgba(0,0,0,.35)}
.aigrid{display:grid;grid-template-columns:minmax(0,5fr) minmax(0,7fr);gap:16px;align-items:start}
.aigrid .aicard{margin:0}
.aigrid+*{margin-top:16px}
.aimuted{color:#8a94ab;font-size:13px}
.airow{display:flex;justify-content:space-between;gap:12px;font-size:13px;color:#8a94ab}
.airow b{color:#e6ebf5;font-size:15px}
.aibar{height:8px;border-radius:4px;background:#121a2b;margin:8px 0 12px;overflow:hidden}
.aibar i{display:block;height:100%;border-radius:4px;background:linear-gradient(90deg,#22d3ee,#5eead4,#a78bfa);box-shadow:0 0 12px rgba(94,234,212,.6)}
.aistep{border-top:1px solid #1d2436;padding-top:12px;margin-top:4px}
.aistep p{margin:0 0 10px;color:#c4cbe0;font-size:14px}
.aipill{display:inline-block;font-size:12px;border:1px solid #2a3350;border-radius:99px;padding:2px 9px;color:#8a94ab;white-space:nowrap}
.aipill.done{color:#a78bfa;border-color:#4c3d8a}.aipill.live{color:#5eead4;border-color:#1f6f66;box-shadow:0 0 10px rgba(94,234,212,.25)}
.aitable{overflow-x:auto}.aitable table{width:100%;border-collapse:collapse;font-size:14px}
.aitable th{text-align:left;font-weight:500;color:#8a94ab;font-size:12px;padding:6px 10px;border-bottom:1px solid #1d2436}
.aitable td{padding:11px 10px;border-bottom:1px solid #141b2b;vertical-align:middle}
.aitable td small{display:block;color:#8a94ab;font-size:12px}
.aidl{display:inline-flex;gap:8px;align-items:center;margin:2px 6px 2px 0;padding:7px 12px;border-radius:9px;background:#0f1a2a;border:1px solid #1f3a4a;color:#a5f3fc!important;text-decoration:none;font-weight:600;font-size:13px}
.aidl:hover{border-color:#5eead4;box-shadow:0 0 14px rgba(94,234,212,.25)} .aidl span{color:#8a94ab;font-weight:400}
.ai .cols{display:grid;grid-template-columns:1fr 1fr;gap:28px} .ai .cols p{color:#c4cbe0}
.ai .chartbox{margin:0;border:0;background:transparent} .ai .chartbox svg text{fill:#8a94ab}
.ai .chartbox figcaption span{color:#8a94ab}
.ai table.list td,.ai table.list th{border-color:#1d2436}
.ai details summary{color:#8a94ab}
/* playground */
.pg{display:flex;flex-direction:column;gap:10px}
.pgbar{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.pgbar select{flex:1;min-width:0;max-width:100%}
.pg select,.pg textarea,.pg input{font:inherit;color:#e6ebf5;background:#0a101c;border:1px solid #233050;border-radius:10px;padding:9px 11px}
.pg select:focus,.pg textarea:focus{outline:none;border-color:#5eead4;box-shadow:0 0 0 3px rgba(94,234,212,.15)}
.pgtemp{display:flex;align-items:center;gap:6px;font-size:12px;color:#8a94ab}.pgtemp input{width:90px;padding:0;accent-color:#5eead4}
.pglog{height:340px;overflow-y:auto;background:#060a14;border:1px solid #1d2436;border-radius:12px;padding:14px;display:flex;flex-direction:column;gap:10px}
.pgmsg{max-width:88%;padding:9px 12px;border-radius:12px;white-space:pre-wrap;word-break:break-word;font-size:14px}
.pgmsg.you{align-self:flex-end;background:linear-gradient(135deg,#0e7490,#6d28d9);color:#fff;border-bottom-right-radius:4px}
.pgmsg.ai{align-self:flex-start;background:#0f1726;border:1px solid #1d2a44;font-family:ui-monospace,"SF Mono",Menlo,monospace;font-size:13px;border-bottom-left-radius:4px}
.pgmsg.ai small{display:block;font-family:-apple-system,system-ui,sans-serif;color:#8a94ab;font-size:11px;margin-bottom:4px}
.pgmsg.sys{align-self:center;color:#8a94ab;font-size:12px;text-align:center;max-width:100%}
.pgprog{height:4px;border-radius:2px;background:#121a2b;margin-top:6px;overflow:hidden}.pgprog i{display:block;height:100%;width:0;background:#5eead4;transition:width .15s}
.pgin{display:flex;gap:8px}.pgin textarea{flex:1;resize:none;height:46px}
.pgin button,.pgchips button{font:600 14px/1 -apple-system,system-ui,sans-serif;border:0;border-radius:10px;cursor:pointer}
.pgin button{padding:0 18px;background:linear-gradient(135deg,#22d3ee,#5eead4);color:#04141a}
.pgin button:disabled{opacity:.45;cursor:default}
.pgchips{display:flex;flex-wrap:wrap;gap:6px}.pgchips button{background:#0f1a2a;border:1px solid #1f3a4a;color:#a5f3fc;padding:6px 10px;font-weight:500;font-size:12px}
.cursor{display:inline-block;width:7px;height:14px;background:#5eead4;vertical-align:-2px;margin-left:1px;animation:blink 1s steps(1) infinite}
@keyframes blink{50%{opacity:0}}
@media (max-width:700px){.aitable tr:first-child{display:none}.aitable tr{display:grid;grid-template-columns:1fr auto;column-gap:10px;border-bottom:1px solid #141b2b;padding:10px 0}
.aitable td{border:0;padding:2px 0}.aitable td:nth-child(2){grid-row:2;color:#8a94ab;font-size:12px}.aitable td:nth-child(3){grid-column:2;grid-row:1}
.aitable td:nth-child(4){grid-column:1/3}.aitable td:nth-child(4):empty{display:none}.pgbar select{flex-basis:100%}}
@media (max-width:900px){.aigrid,.ai .cols{grid-template-columns:minmax(0,1fr)}.aihero h1{font-size:40px}.pglog{height:300px}}
"""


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
             f"cd ~/Downloads\ncurl -L -o {z}.zip \"{dl_url(z + '.zip', True)}\"\nunzip -o {z}.zip"),
        step(2, "Run the installer", "It starts the node in the background (and again at every login), creates your "
             "wallet and prints your mining address.", f"cd ~/Downloads/{z}\n./install-mac.sh"),
        step(3, "Check Python", "You need Python 3.10 or newer. If this prints an older version or asks to install "
             "developer tools, get the macOS installer from <a href=\"https://www.python.org/downloads/\">python.org</a> "
             "first.", "python3 --version"),
        step(4, "Install the miner&rsquo;s libraries", "A private Python environment in your shbeeb-node folder, so "
             "nothing else on your Mac changes.",
             "python3 -m venv ~/shbeeb-node/venv\n~/shbeeb-node/venv/bin/pip install -c ~/shbeeb-node/miner/constraints.txt --upgrade pip numpy pyopencl"),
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
             f"Invoke-WebRequest \"{dl_url(z + '.zip', True)}\" -OutFile {z}.zip\n"
             f"Expand-Archive {z}.zip -DestinationPath . -Force"),
        step(2, "Run the installer", "It starts the node in the background (and again at every logon), creates your "
             "wallet and prints your mining address.",
             f"powershell -ExecutionPolicy Bypass -File .\\{z}\\install-windows.ps1"),
        step(3, "Install Python", "Skip this if <code>python --version</code> already shows 3.10 or newer. When it "
             "finishes, <b>close PowerShell and open a new one</b>.", "winget install -e --id Python.Python.3.12"),
        step(4, "Install the miner&rsquo;s libraries", "A private Python environment in your shbeeb-node folder. "
             "Everyone runs the first box; then run the second for an NVIDIA card or the third for AMD or Intel.",
             f"python -m venv {WIN_HOME}\\venv\n{WIN_PY} -m pip install -c {WIN_HOME}\\miner\\constraints.txt --upgrade pip numpy",
             f"{WIN_PY} -m pip install -c {WIN_HOME}\\miner\\constraints.txt cupy-cuda12x",
             f"{WIN_PY} -m pip install -c {WIN_HOME}\\miner\\constraints.txt pyopencl"),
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
             f"cd ~\ncurl -L -o {z}.zip \"{dl_url(z + '.zip', True)}\"\nunzip -o {z}.zip\ncd {z} && ./install-linux.sh"),
        step(3, "Install the miner&rsquo;s libraries", "A private Python environment. Everyone runs the first box; then "
             "the second for an NVIDIA card (needs the NVIDIA driver) or the third for AMD or Intel (needs the card&rsquo;s "
             "OpenCL driver, such as ROCm or <code>intel-opencl-icd</code>).",
             "python3 -m venv ~/shbeeb-node/venv\n~/shbeeb-node/venv/bin/pip install -c ~/shbeeb-node/miner/constraints.txt --upgrade pip numpy",
             "~/shbeeb-node/venv/bin/pip install -c ~/shbeeb-node/miner/constraints.txt cupy-cuda12x",
             "~/shbeeb-node/venv/bin/pip install -c ~/shbeeb-node/miner/constraints.txt pyopencl"),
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
        "for solo mode, and add <code>--worker NAME</code> to name this computer on the pool&rsquo;s page.</p>"
        '<p>Other pools that support SHBC: <a href="/pools">community pools</a>.</p>')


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
        cmd("~/shbeeb-node/venv/bin/pip install -c ~/shbeeb-node/miner/constraints.txt torch\n~/shbeeb-node/venv/bin/python ~/shbeeb-node/trainer/shbeeb_trainer.py"),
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


# Pools that support SHBC. Before adding one, check it yourself: its stratum port or download answers, and it names SHBC on its own site.
# "facts" are the pool's own published terms.
POOLS_CHECKED = "21 December 2026"
POOLS = [
    {"id": "shbeeb-pool", "name": "Shbeeb Pool", "url": "https://shbeebpool.com/coin/", "kind": "Shared or solo",
     "by": "the developer of Shbeeb Coin", "fee": "2%", "hw": "Any graphics card the miner supports",
     "about": "A hosted pool: point your miner at it and it runs the node for you. In public mode every block is shared by "
              "everyone&rsquo;s work. In solo mode the miner&rsquo;s share of a block you find is yours, minus the fee.",
     "facts": [("Stratum", "<code>stratum+tcp://pool.shbeebpool.com:3340</code>"),
               ("Username", "your SHBC address, then a dot and a name for the computer: <code>shb1&hellip;.rig1</code>"),
               ("Password", "<code>public</code> to share blocks, <code>x</code> for solo"),
               ("Or use", 'the <a href="/mine#pool">standard miner</a>')],
     "links": [("Open the pool", "https://shbeebpool.com/coin/"), ("Setup guide", "/mine#pool")]},
    {"id": "hashhaven", "name": "HashHaven", "url": "https://hashhaven.eu/pools/shbc", "kind": "Shared or solo",
     "by": "HashHaven, in Europe", "fee": "1%", "hw": "NVIDIA RTX 30, 40 and 50, or AMD",
     "about": "A hosted pool for about 20 coins, with SHBC among them. Rewards are paid straight from the block to your "
              "address, so the pool holds no balance for you. It had not found an SHBC block yet when we checked.",
     "facts": [("Stratum", "<code>stratum+tcp://hashhaven.eu:6502</code>"),
               ("Username", "your SHBC address, then a dot and a name for the computer: <code>shb1&hellip;.rig1</code>"),
               ("Password", "<code>x</code>. Their site gives the same port and password for shared and solo, so ask them "
                            "which one you are getting"),
               ("Or use", 'the <a href="/mine#pool">standard miner</a> with <code>--pool http://hashhaven.eu:6503</code>')],
     "links": [("Open the pool", "https://hashhaven.eu/pools/shbc"), ("Setup guide", "https://hashhaven.eu/connect#coin-shbc")]},
    {"id": "myhomepool", "name": "MyHomePool", "url": "https://myhomepool.com/#coin-shbeeb", "kind": "Your own private pool",
     "by": "the PulseMining community", "fee": "0%", "hw": "NVIDIA RTX 30, 40 and 50, on Linux",
     "about": "Free software that makes a private pool on your home network, not a pool you join. One computer runs a node "
              "and a proxy, and all your rigs mine through it. Blocks pay your own wallet, so it is solo mining: nothing "
              "is shared with other people.",
     "facts": [("You install", "a node and proxy pack on one computer, and a miner pack on each rig"),
               ("System", "Ubuntu or Debian"),
               ("Check the files", "each download has a SHA-256 checksum on their site; compare it before installing")],
     "links": [("Open MyHomePool", "https://myhomepool.com/#coin-shbeeb"),
               ("Announcement", "https://bitcointalk.org/index.php?topic=5602609.msg67438894#msg67438894")]},
]


@page_route("/pools")
def page_pools():
    rows = "".join(f'<tr><td><b><a href="#{p["id"]}">{p["name"]}</a></b></td><td>{p["kind"]}</td><td class=num>{p["fee"]}</td>'
                   f'<td>{p["hw"]}</td></tr>' for p in POOLS)
    each = "".join(section(p["id"], p["name"], f'{p["kind"]}, {p["fee"]} fee.',
        f'<p>{p["about"]}</p>',
        '<table class="list pfacts">' + "".join(f"<tr><th>{k}</th><td>{v}</td></tr>" for k, v in
            [("Run by", p["by"]), ("Hardware", p["hw"])] + p["facts"]) + "</table>",
        "<p>" + " &middot; ".join(f'<a href="{u}">{n}</a>' for n, u in p["links"]) + "</p>") for p in POOLS)
    body = f"""<h1 class=page>Community pools</h1>
<section class=first><p>Every pool we know of that supports Shbeeb Coin. You can also mine without one:
<a href="/mine">run your own node</a>.</p>
<div class=scrollx><table class=list><tr><th>Pool</th><th>Type</th><th class=num>Fee</th><th>Hardware</th></tr>{rows}</table></div>
<p class=note>Last checked {POOLS_CHECKED}. Fees and hardware are what each pool publishes. Except for Shbeeb Pool, these are
run by other people: we have not reviewed their software, and a listing is not an endorsement. No pool needs your wallet
file or recovery phrase, only an address.</p></section>
{each}
<section id=add><h2>Run a pool?</h2><p>Post its name, website, fee and stratum address in the
<a href="https://discord.gg/hmAFEsrgeq">Discord</a> and, once we have checked that it works, it goes on this page. To add SHBC to your pool, start with the
<a href="https://github.com/shbeebsloan-cyber/shbeeb-chain/blob/main/contrib/shbeeb/pool/STRATUM.md">stratum guide</a>.</p></section>"""
    return layout("Community pools", body, "/pools", script=True)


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
<section id=turbo><h2>Faster on NVIDIA RTX 30, 40 and 50 series</h2>
<p>The <a href="{TURBO_URL}">Shbeeb turbo miner</a> runs ShbeebHash on the card&rsquo;s int8 tensor cores: about
<b>9&times;</b> the standard miner on an RTX 3060 (2.78M guesses/s), <b>11.7&times;</b> on an RTX 4090 (17.2M) and 22.5M on an RTX 5090.
It is the standard miner with a faster engine, so pool, solo and <code>--bench</code> work the same way, and every start checks
the engine against the reference hash (if the check fails, the standard engine runs instead). Needs an NVIDIA card from the
RTX 30 series or newer (also A100, H100, L4, L40), Python and PyTorch; no CUDA toolkit.</p>
<p>Download the zip from the <a href="{TURBO_URL}/releases/latest">latest release</a>; the install steps are in its
<a href="{TURBO_URL}#download-and-install">README</a>. Linux is tested; <b>Windows is in beta</b>: if it doesn&rsquo;t start,
post what it prints in <code>#mining-help</code> on the <a href="https://discord.gg/hmAFEsrgeq">Discord</a>. Older NVIDIA cards,
AMD, Intel and Apple keep using the standard miner above.</p></section>
<section><h2>Finding the network</h2>
<p class=note>Your node finds the network on its own through this seed. To add it by hand, put this line in
<code>shbeeb.conf</code>: <code>addnode=16.58.177.144:9733</code></p>
<p class=note>More projects, including the Shbeeb AI desktop app and web chat, are at
<a href="https://sloanshbeeb.com/ai.html">sloanshbeeb.com</a>.</p></section>"""
    return layout("Start mining", body, "/mine", script=True)


# ---- GPU benchmarks: every row measured with the standard miner
BENCH = [  # (card, maker, guesses/s, watts or None, power measured while mining?)
    # NVIDIA: rented one card at a time on Clore.ai, 2026-12-12 (contrib/shbeeb/bench/clore-2026-12)
    ("RTX PRO 6000 Blackwell", "NVIDIA", 2_605_232, 547, True),
    ("RTX 5090", "NVIDIA", 1_982_917, 400, True),
    ("RTX 4090", "NVIDIA", 1_557_267, 384, True),
    ("RTX 5080", "NVIDIA", 1_477_037, 341, True),
    ("L40S", "NVIDIA", 1_447_979, 319, True),
    ("RTX 4080 SUPER", "NVIDIA", 1_069_125, 272, True),
    ("RTX 5070 Ti", "NVIDIA", 983_695, 163, True),
    ("RTX 3080 Ti", "NVIDIA", 899_827, 274, True),
    ("RTX 4070 Ti SUPER", "NVIDIA", 880_878, 229, True),
    ("RTX 5070", "NVIDIA", 877_987, 175, True),
    ("RTX PRO 4000 Blackwell", "NVIDIA", 844_080, 145, True),
    ("RTX 3090", "NVIDIA", 835_668, 250, True),
    ("RTX 3080", "NVIDIA", 809_972, 317, True),
    ("A100 SXM4 40GB", "NVIDIA", 780_989, 258, True),
    ("RTX A5000", "NVIDIA", 762_518, 226, True),
    ("RTX 4090 Laptop GPU", "NVIDIA", 731_194, 115, True),
    ("RTX 3090 Ti", "NVIDIA", 729_125, 260, True),
    ("A100 80GB PCIe", "NVIDIA", 727_500, 217, True),   # Clore.ai 2026-12-14, average while pool mining
    ("RTX 4070 Ti", "NVIDIA", 713_076, 179, True),
    ("RTX 4070 SUPER", "NVIDIA", 711_820, 199, True),
    ("RTX 4080", "NVIDIA", 671_736, 150, True),
    ("V100 SXM2 16GB", "NVIDIA", 601_202, 238, True),
    ("RTX A4500", "NVIDIA", 582_286, 197, True),
    ("RTX 2080 Ti", "NVIDIA", 574_466, 291, True),
    ("CMP 170HX", "NVIDIA", 571_758, 188, True),
    ("RTX 4070", "NVIDIA", 567_267, 179, True),
    ("RTX 5060 Ti", "NVIDIA", 562_363, 159, True),
    ("RTX 3070 Ti", "NVIDIA", 526_796, 198, True),
    ("RTX A5500 Laptop GPU", "NVIDIA", 486_606, 131, True),
    ("RTX 4000 Ada Generation", "NVIDIA", 461_452, 119, True),
    ("RTX 3070", "NVIDIA", 458_933, 167, True),
    ("RTX 3060 Ti", "NVIDIA", 435_408, 159, True),
    ("CMP 50HX", "NVIDIA", 434_702, 197, True),
    ("RTX PRO 2000 Blackwell", "NVIDIA", 409_404, 70, True),
    ("RTX 4060 Ti", "NVIDIA", 403_878, 136, True),
    ("L4", "NVIDIA", 388_037, 71, True),
    ("RTX 2080 SUPER", "NVIDIA", 374_238, 161, True),
    ("RTX 2080", "NVIDIA", 362_010, 146, True),
    ("RTX 2070 SUPER", "NVIDIA", 345_311, 165, True),
    ("RTX 3070 Laptop GPU", "NVIDIA", 330_422, 67, True),
    ("RTX 3060", "NVIDIA", 304_996, 154, True),
    ("RTX 4060", "NVIDIA", 302_618, None, False),
    ("GTX 1080 Ti", "NVIDIA", 292_991, 207, True),
    ("CMP 40HX", "NVIDIA", 282_584, 134, True),
    ("P40", "NVIDIA", 279_656, 153, True),
    ("CMP 70HX", "NVIDIA", 269_291, 132, True),
    ("RTX 2060 SUPER", "NVIDIA", 230_278, 90, True),
    ("RTX A2000", "NVIDIA", 213_175, 67, True),
    ("RTX 3050", "NVIDIA", 208_676, None, False),
    ("P104-100", "NVIDIA", 188_118, 116, True),
    ("GTX 1070", "NVIDIA", 168_831, 123, True),
    ("GTX 1660 Ti", "NVIDIA", 164_428, 76, True),
    ("CMP 30HX", "NVIDIA", 140_523, 69, True),
    ("A2", "NVIDIA", 112_637, 57, True),
    ("GTX 1060 6GB", "NVIDIA", 110_791, 48, True),
    ("GTX 1070 Ti", "NVIDIA", 99_637, 60, True),
    ("GTX 1050", "NVIDIA", 39_264, None, False),
    # measured on our own machines
    ("RTX A4000", "NVIDIA", 433_337, 138, True),
    ("M4 (10-core GPU)", "Apple", 70_000, 20, False),
    ("RX 580", "AMD", 65_000, 185, False),
]
KWH = (0.10, 0.20)
TURBO_URL = "https://github.com/shbeebsloan-cyber/shbeeb-turbo-miner"
MINER_RAW = "https://raw.githubusercontent.com/shbeebsloan-cyber/shbeeb-chain/main/contrib/shbeeb/gpu_miner.py"          # electricity prices shown, USD per kWh


# ---- public exchange page: escrow order book, chart and trades (read-only; trading happens in the wallet)
TRADE_UNITS = {"shbc": 1e8, "btc": 1e8, "ltc": 1e8, "doge": 1e8, "bch": 1e8, "eth": 1e9, "bnb": 1e9, "pol": 1e9, "tron": 1e6, "sol": 1e9,
               "usdc": 1e6, "usdt": 1e6, "usdcpol": 1e6, "usdttrx": 1e6}
TRADE_SYM = {"shbc": "SHBC", "btc": "BTC", "ltc": "LTC", "doge": "DOGE", "bch": "BCH", "eth": "ETH", "bnb": "BNB", "pol": "POL", "tron": "TRX",
             "sol": "SOL", "usdc": "USDC", "usdt": "USDT", "usdcpol": "USDC (Polygon)", "usdttrx": "USDT (TRON)"}
TRADE_NAME = {"shbc": "Shbeeb Coin", "btc": "Bitcoin", "ltc": "Litecoin", "doge": "Dogecoin", "bch": "Bitcoin Cash", "eth": "Ethereum",
              "bnb": "BNB", "pol": "Polygon", "tron": "TRON", "sol": "Solana", "usdc": "USD Coin", "usdt": "Tether",
              "usdcpol": "USD Coin (Polygon)", "usdttrx": "Tether (TRON)"}
# same order as wallet/src/coins.js: a market is <other coin>/<the first of these>
QUOTE_ORDER = ["usdt", "usdttrx", "usdc", "usdcpol", "btc", "eth", "ltc", "bnb", "sol", "bch", "pol", "tron", "doge", "shbc"]
# the one SHBC chart (USD, all markets): price-history range id, seconds (0 = all), button
TRADE_RANGES = [("1h", 3600, "1H"), ("12h", 43200, "12H"), ("24h", 86400, "1D"), ("7d", 604800, "1W"), ("30d", 2592000, "1M"), ("all", 0, "All")]


def trade_market(a, b):
    base, quote = (b, a) if QUOTE_ORDER.index(a) < QUOTE_ORDER.index(b) else (a, b)
    return f"{base}/{quote}"


def trade_amt(coin, n):
    v = int(n) / TRADE_UNITS.get(coin, 1e8)
    return f"{v:,.8f}".rstrip("0").rstrip(".")


def trade_num(x):
    """Up to 6 significant digits, thousands separators, no trailing zeros (like the wallet's nice())."""
    if x is None:
        return "—"
    s = f"{float(f'{x:.6g}'):,.10f}".rstrip("0").rstrip(".")
    return s or "0"


def trade_left(t):
    s = int(t - time.time())
    return "expired" if s <= 0 else f"{s // 86400} d {s % 86400 // 3600} h" if s >= 86400 else f"{s // 3600} h {s % 3600 // 60} min"


def trade_rows(items, kind):
    """Atomic swap offers. items: (coin, side, shbc base units, other base units, expires, extra cell html). side 0 = selling SHBC."""
    rows = []
    for coin, side, shbc, other, exp, extra in sorted(items, key=lambda x: (x[0], x[1], int(x[3]) / max(int(x[2]), 1))):
        sym = TRADE_SYM.get(coin, coin.upper())
        price = (int(other) / TRADE_UNITS.get(coin, 1e8)) / (int(shbc) / 1e8) if int(shbc) else 0
        rows.append(f'<tr><td class={"dn" if side == 0 else "up"}>{"Selling" if side == 0 else "Buying"} SHBC</td><td class=num>{trade_amt("shbc", shbc)}</td>'
                    f'<td class=num>{trade_amt(coin, other)} {html.escape(sym)}</td><td class=num>{trade_num(price)} {html.escape(sym)}</td>'
                    f'<td class=num>{trade_left(exp)}</td><td>{extra}</td></tr>')
    if not rows:
        return f"<p class=xn>No open {kind} right now.</p>"
    return ('<div class=xscroll><table class=xt><tr><th>Offer</th><th class=num>SHBC</th><th class=num>For</th>'
            '<th class=num>Price per SHBC</th><th class=num>Expires in</th><th></th></tr>' + "".join(rows) + "</table></div>")


def esc_get(path):
    try:
        req = urllib.request.Request(f"http://{ESCROW_UPSTREAM}{path}", headers={"Connection": "close"})
        return json.load(urllib.request.urlopen(req, timeout=5))
    except Exception:
        return None


def usd_fmt(v):
    return f"${v:,.2f}" if v >= 1 else f"${v:.3g}"


def usd_now():
    """The current SHBC price in USD (newest recorded estimate), big, above the chart."""
    try:
        wallet_api()
        import wallet_api as w
        bars = [b for b in w.price_history("1h")["bars"] if b]
        day = [b for b in w.price_history("24h")["bars"] if b]
    except Exception:
        return ""
    if not bars:
        return ""
    now = bars[-1]["usd"]
    ch = (now / day[0]["usd"] - 1) * 100 if day and day[0]["usd"] else None
    chs = "" if ch is None else f' <b class={"up" if ch >= 0 else "dn"}>{"+" if ch >= 0 else ""}{ch:.1f}% 24h</b>'
    return (f'<div class=xusd><span class=xbig>{usd_fmt(now)}</span>{chs}'
            f'<small>likely {usd_fmt(bars[-1]["low"])} to {usd_fmt(bars[-1]["high"])}</small></div>')


def market_head(quote):
    """SHBC's market price in the quote coin for the pair header (the chart's estimate, from every market's trades,
    divided by the quote coin's USD price), with the 24-hour change, high and low of the hourly line. None if unknown."""
    try:
        wallet_api()
        import wallet_api as w
        last = [b for b in w.price_history("1h")["bars"] if b]
        day = [b for b in w.price_history("24h")["bars"] if b]
        with open(os.path.join(w.PRICE_DIR, "prices.json")) as f:
            qp = json.load(f)["prices"].get(quote, {}).get("usd")
    except Exception:
        return None
    if not last or not qp:
        return None
    now = last[-1]["usd"]
    try:                         # the newest 10-second point, so a fill shows at once instead of after the bar averages it in
        with open(os.path.join(w.PRICE_DIR, "fine.jsonl"), "rb") as f:
            f.seek(0, 2); f.seek(max(0, f.tell() - 4096))
            p = json.loads(f.read().decode().strip().splitlines()[-1])
        if time.time() - p["t"] < 120 and p.get("usd"):
            now = p["usd"]
    except Exception:
        pass
    vals = [b["usd"] for b in day] + [now]
    return {"usd": now, "last": now / qp, "high": max(vals) / qp, "low": min(vals) / qp,
            "change": (now / day[0]["usd"] - 1) * 100 if day and day[0]["usd"] else None}


def trade_chart(rng):
    """SHBC's one market price in USD over the range (the wallet's estimate from every market's trades, weighted by coins
    traded, plus the order book and mining cost; recorded every 10 s), as a line with its likely range as a band. Not any
    single pair's last trade, so one odd fill can't spike or sink it. Inline SVG; hover a slot for its numbers."""
    try:
        wallet_api()             # puts this folder on the path
        import wallet_api as w
        d = w.price_history(rng)
    except Exception:
        d = None
    bars = [b for b in (d or {}).get("bars", []) if b]
    if not bars:
        return "<div class=xempty><p>No price recorded in this range yet.</p></div>"
    step, start, span = d["step"], d["from"], d["to"] - d["from"]
    pts = [(b["t"] + step / 2, b["usd"], b["low"], b["high"]) for b in bars]
    W, H, L, R, T, B = 760, 330, 12, 96, 16, 30
    lo, hi = min(p[1] for p in pts), max(p[1] for p in pts)
    room = (hi - lo) or hi * 0.2
    lo, hi = max(min(p[2] for p in pts), lo - room), min(max(p[3] for p in pts), hi + room)   # band shown, line not flattened
    pad = (hi - lo) * 0.08 or hi * 0.05
    lo, hi = max(0.0, lo - pad), hi + pad
    x = lambda t: L + (W - L - R) * min(1, max(0, (t - start) / span))
    y = lambda v: T + (H - T - B) * (1 - (min(hi, max(lo, v)) - lo) / (hi - lo))
    line = " ".join(f'{"L" if i else "M"}{x(t):.1f},{y(v):.1f}' for i, (t, v, _, _) in enumerate(pts))
    band = (" ".join(f'{"L" if i else "M"}{x(t):.1f},{y(h):.1f}' for i, (t, _, _, h) in enumerate(pts))
            + " " + " ".join(f'L{x(t):.1f},{y(l):.1f}' for t, _, l, _ in reversed(pts)) + " Z")
    first, last = pts[0][1], pts[-1][1]
    cls = "up" if last >= first else "dn"
    out = [f'<svg viewBox="0 0 {W} {H}" class=xsvg role=img aria-label="SHBC price in US dollars">'
           f'<defs><linearGradient id=xf x1=0 y1=0 x2=0 y2=1><stop offset=0 class=s{cls} stop-opacity=.28 /><stop offset=1 class=s{cls} stop-opacity=0 /></linearGradient></defs>']
    for i in range(5):
        v = lo + (hi - lo) * i / 4
        out.append(f'<line x1={L} x2={W - R} y1="{y(v):.1f}" y2="{y(v):.1f}" class=xg /><text x={W - R + 8} y="{y(v) + 4:.1f}" class=xtk>{usd_fmt(v)}</text>')
    for i in range(5):
        t = start + span * i / 4
        fmt = "%H:%M" if span <= 2 * 86400 else "%b %d"
        anchor = "start" if i == 0 else "end" if i == 4 else "middle"
        out.append(f'<text x="{L + (W - L - R) * i / 4:.1f}" y={H - 8} class=xtk text-anchor={anchor}>{time.strftime(fmt, time.gmtime(t))}</text>')
    out.append(f'<path d="{band}" class=xband />')
    if len(pts) > 1:
        out.append(f'<path d="{line} V{H - B} H{x(pts[0][0]):.1f} Z" fill="url(#xf)" />')
    out.append(f'<path d="{line}" class="xl {cls}" />'
               f'<line x1={L} x2={W - R} y1="{y(last):.1f}" y2="{y(last):.1f}" class="xll {cls}" />'
               f'<rect x={W - R + 2} y="{y(last) - 10:.1f}" width={R - 4} height=20 rx=4 class="xtag {cls}" />'
               f'<text x={W - R + 8} y="{y(last) + 4:.1f}" class=xtagt>{usd_fmt(last)}</text>')
    slot = (W - L - R) * step / span
    for t, v, l, h in pts:       # invisible hover strips, one per time slot
        out.append(f'<rect x="{x(t) - slot / 2:.1f}" y={T} width="{slot:.1f}" height={H - T - B} class=xhit>'
                   f'<title>{usd_fmt(v)} (likely {usd_fmt(l)} to {usd_fmt(h)}), {time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(t))}</title></rect>')
    out.append("</svg>")
    ch = (last / first - 1) * 100 if first else 0
    return ("".join(out) + f'<div class=xfoot><span><b class={cls}>{"+" if ch >= 0 else ""}{ch:.1f}%</b> over this range</span><span>UTC</span></div>'
            '<p class=xnote>One price for SHBC from every market&rsquo;s trades (weighted by coins traded, so one odd trade '
            'can&rsquo;t move it), the order book and mining cost. Each pair&rsquo;s own fills are under Recent trades.</p>')


def trade_book(book, base, quote):
    def group(orders):
        by = {}
        for o in orders:
            g = by.setdefault(o["price"], {"price": o["price"], "amt": 0.0, "n": 0})
            g["amt"] += int(o["base_amount"]) / TRADE_UNITS.get(base, 1e8)
            g["n"] += 1
        return list(by.values())
    asks = sorted(group(book.get("asks", [])), key=lambda g: g["price"])[:12]
    bids = sorted(group(book.get("bids", [])), key=lambda g: -g["price"])[:12]
    for side in (asks, bids):
        c = 0.0
        for g in side:
            c += g["amt"]
            g["depth"] = c
    mx = max([1e-12] + [g["depth"] for g in asks + bids])

    def row(g, cls):
        n = f' title="{g["n"]} orders at this price; each fills whole"' if g["n"] > 1 else ""
        return (f'<div class="xr {cls}" style="--w:{g["depth"] / mx * 100:.1f}%"{n}><span class={"dn" if cls == "a" else "up"}>{trade_num(g["price"])}</span>'
                f'<span>{trade_num(g["amt"])}</span><span class=xmuted>{trade_num(g["depth"])}</span></div>')
    a_html = "".join(row(g, "a") for g in reversed(asks)) or f"<p class=xn>Nobody is selling {TRADE_SYM.get(base)} yet.</p>"
    b_html = "".join(row(g, "b") for g in bids) or f"<p class=xn>Nobody is buying {TRADE_SYM.get(base)} yet.</p>"
    return asks, bids, a_html, b_html


@page_route("/trade", refresh=True)
def page_trade():
    q = dict(x.split("=", 1) for x in PAGE_QUERY.get().split("&") if "=" in x)
    coins_r = esc_get("/coins")
    coins = [c["coin"] for c in coins_r["coins"]] if coins_r else ["shbc", "btc", "ltc"]
    coins = [c for c in coins if c in TRADE_UNITS]
    markets = (esc_get("/markets") or {}).get("markets", [])
    want = urllib.parse.unquote(q.get("m", "")).lower()
    pair = want.split("/") if "/" in want else []
    if len(pair) == 2 and pair[0] != pair[1] and all(c in coins for c in pair):
        mkt = trade_market(*pair)
    elif markets:
        mkt = max(markets, key=lambda m: m["orders"])["market"]
    else:
        mkt = trade_market("shbc", "ltc" if "ltc" in coins else next(c for c in coins if c != "shbc"))
    base, quote = mkt.split("/")
    rng = q.get("r") if q.get("r") in dict((k, s) for k, s, _ in TRADE_RANGES) else "24h"
    enc = urllib.parse.quote(mkt, safe="")
    book = esc_get(f"/book?market={enc}")
    trades = (esc_get(f"/trades?market={enc}&limit=500") or {}).get("trades", [])
    tk = esc_get(f"/ticker?market={enc}") or {}
    down = book is None
    book = book or {"asks": [], "bids": []}
    asks, bids, a_html, b_html = trade_book(book, base, quote)
    sym = lambda c: html.escape(TRADE_SYM.get(c, c.upper()))
    mh = market_head(quote) if base == "shbc" else None   # SHBC pairs: the market price, not one pair's last fill
    if mh:
        tk = dict(tk, last=mh["last"], high=mh["high"], low=mh["low"], change=mh["change"])
    ch = tk.get("change")
    chc = "" if ch is None else "up" if ch >= 0 else "dn"

    # market list: busy markets first, then every SHBC pair
    listed = [m["market"] for m in sorted(markets, key=lambda m: -m["orders"])]
    for c in coins:
        if c != "shbc":
            m = trade_market("shbc", c)
            if m not in listed:
                listed.append(m)
    counts = {m["market"]: m["orders"] for m in markets}
    mlinks = "".join(f'<a href="/trade?m={urllib.parse.quote(m, safe="")}"{" class=on" if m == mkt else ""}>'
                     f'<b>{sym(m.split("/")[0])}</b>/{sym(m.split("/")[1])}{f" <i>{counts[m]}</i>" if m in counts else ""}</a>' for m in listed[:24])
    ranges = "".join(f'<a href="/trade?m={enc}&r={k}"{" class=on" if k == rng else ""}>{lbl}</a>' for k, _, lbl in TRADE_RANGES)
    spread = (f'Spread {trade_num(asks[0]["price"] - bids[0]["price"])} ({(asks[0]["price"] / bids[0]["price"] - 1) * 100:.2f}%)'
              if asks and bids else "Spread —")
    tr_sorted = sorted(trades, key=lambda t: -t["time"])
    up = len(tr_sorted) < 2 or tr_sorted[0]["price"] >= tr_sorted[1]["price"]
    recent = "".join(f'<div class=xrow3><span class={"up" if t["side"] == "buy" else "dn"}>{trade_num(t["price"])}</span>'
                     f'<span>{trade_amt(base, t["base_amount"])}</span><span class=xmuted>{time.strftime("%H:%M:%S", time.gmtime(t["time"]))}</span></div>'
                     for t in tr_sorted[:30]) or "<p class=xn>No trades yet.</p>"
    try:                          # each coin's USD price now (SHBC: the market price), for volumes in dollars
        wallet_api()
        import wallet_api as w
        with open(os.path.join(w.PRICE_DIR, "prices.json")) as f:
            cusd = {c: v.get("usd") for c, v in json.load(f)["prices"].items()}
    except Exception:
        cusd = {}
    shbc_usd = mh["usd"] if mh else (market_head("usdc") or {}).get("usd")
    cusd["shbc"] = shbc_usd

    def vol(coin, n):
        if n is None:
            return "—"
        u = cusd.get(coin)
        return trade_amt(coin, n) + (f' <span class=xvusd>&asymp; {usd_fmt(int(n) / TRADE_UNITS.get(coin, 1e8) * u)}</span>' if u else "")
    vol_b, vol_q = vol(base, tk.get("volume_base")), vol(quote, tk.get("volume_quote"))
    mcap = ""
    if shbc_usd:
        circ_sats(0)                 # refreshes the cached supply in the background; the page never waits for it
        if _supply["v"] and _supply["v"]["method"].startswith("utxo"):
            mcap = usd_fmt(float(_supply["v"]["circulating"]) * shbc_usd)
    stat = lambda label, val, c="": f'<div class=xstat><small>{label}</small><b class="{c}">{val}</b></div>'

    # atomic swaps (SHBC on chain) keep their own section under the exchange
    swaps, sw_err, done = [], None, []
    try:
        st, obj = wallet_api().handle("GET", "/api/w/offers", b"")
        swaps = obj.get("offers", []) if st == 200 else []
        st, obj = wallet_api().handle("GET", "/api/w/trades", b"")
        done = obj.get("trades", []) if st == 200 else []
    except Exception:
        sw_err = "The node didn't answer; try again in a minute."
    sw_items = [(o["chain"], o["side"], o["shbc"], o["other"], o["expires"],
                 f'<a class=mono href="/tx/{html.escape(o["txid"])}">{html.escape(o["txid"][:10])}…</a>'
                 + (" · being taken" if o.get("pending_takes") else "")) for o in swaps]
    fin = []
    for t in sorted(done, key=lambda t: -t.get("height", 0))[:10]:
        fin.append(f'<tr><td class=num>{t["height"]:,}</td><td class={"dn" if t["side"] == 0 else "up"}>{"Sold" if t["side"] == 0 else "Bought"} SHBC</td>'
                   f'<td class=num>{trade_amt("shbc", t["shbc"])} SHBC</td><td class=num>{trade_amt(t["chain"], t["other"])} {sym(t["chain"])}</td></tr>')
    fin_html = ('<div class=xscroll><table class=xt><tr><th class=num>Block</th><th>Trade</th><th class=num>SHBC</th><th class=num>For</th></tr>'
                + "".join(fin) + "</table></div>") if fin else "<p class=xn>No finished swaps yet.</p>"

    body = f"""<style>{TRADE_CSS}</style>
<div class=xx>
<div class=xhead>
  <details class=xpair><summary><span class=xpn><b>{sym(base)}</b> / {sym(quote)}</span><small>{html.escape(TRADE_NAME.get(base, base))} / {html.escape(TRADE_NAME.get(quote, quote))}</small><span class=xbadge>ESCROW</span><span class=xcaret>▾</span></summary>
    <div class=xmenu>{mlinks}</div></details>
  <div class=xlast><b class="{chc}">{trade_num(tk.get("last"))}<span> {sym(quote)}</span></b><small>{f"&asymp; {usd_fmt(mh['usd'])} &middot; market price" if mh else "Last trade"}</small></div>
  {stat("24h change", "—" if ch is None else f"{'+' if ch >= 0 else ''}{ch:.2f}%", chc)}
  {stat("24h high", trade_num(tk.get("high")))}
  {stat("24h low", trade_num(tk.get("low")))}
  {stat("Market cap", mcap) if mcap and "shbc" in (base, quote) else ""}
  {stat(f"24h volume ({sym(base)})", vol_b)}
  {stat(f"24h volume ({sym(quote)})", vol_q)}
  <a class=xtrade href="/wallet/">Trade in the wallet →</a>
</div>
{"<p class=xerr>The escrow service didn't answer; try again in a minute.</p>" if down else ""}
<div class=xgrid>
  <section class="xcard xchart"><div class=xph><h3>SHBC price <span>USD &middot; all markets</span></h3><nav class=xrng>{ranges}</nav></div>{usd_now()}{trade_chart(rng)}</section>
  <section class="xcard xbook"><div class=xph><h3>Order book</h3><span class=xmuted>{len(book.get("asks", [])) + len(book.get("bids", []))} orders</span></div>
    <div class="xrow3 xcols"><span>Price ({sym(quote)})</span><span>Amount ({sym(base)})</span><span>Depth</span></div>
    <div class=xasks>{a_html}</div>
    <div class=xmid><b class={"up" if up else "dn"}>{trade_num(tk.get("last"))}{" ↗" if up else " ↘"}</b><span class=xmuted>{sym(quote)}</span><span class="xmuted xsp">{spread}</span></div>
    <div>{b_html}</div>
    <div class=xfoot><span>Escrow order book · orders fill whole</span><span class=xlive>Live</span></div></section>
  <section class="xcard xrecent"><div class=xph><h3>Recent trades</h3></div>
    <div class="xrow3 xcols"><span>Price ({sym(quote)})</span><span>Amount ({sym(base)})</span><span>Time (UTC)</span></div>{recent}</section>
</div>
<div class=xgrid2>
  <section class=xcard><h3>How escrow trades work</h3><p>The coin site holds both deposits and pays both sides once they confirm
  (30 blocks for SHBC, 2 for LTC, 1 for BTC): about an hour when SHBC is one of the two coins. Orders fill whole. You can close the wallet while an
  order is open; you trust the site with your coins until it fills. To post or take an order, open the <a href="/wallet/">web wallet</a> and go to <b>Trade</b>.
  This page is read-only and refreshes every minute.</p><p class=xmuted>Nothing here is a price promise: SHBC is experimental and orders are set by whoever posts them.</p></section>
  <section class=xcard><h3>For developers</h3><p>The same data as JSON: <a href="/api/e/book?market={enc}">order book</a>,
  <a href="/api/e/trades?market={enc}">trades</a>, <a href="/api/e/ticker?market={enc}">24h ticker</a>, <a href="/api/e/markets">markets</a>;
  atomic swaps: <a href="/api/w/offers">/api/w/offers</a>, <a href="/api/w/trades">/api/w/trades</a>. Everything else is on the <a href="/api">API page</a>.</p></section>
</div>
<section class=xcard><h3>Atomic swap offers</h3><p class=xmuted>Trustless: both sides lock coins with the same secret, so either both payments happen or both
get refunded. Each offer is a transaction on chain. Both wallets have to stay open while a swap runs.</p>
{f"<p class=xn>{sw_err}</p>" if sw_err else trade_rows(sw_items, "swap offers")}
<h3 style="margin-top:22px">Recent finished swaps</h3>{fin_html}</section>
</div>"""
    return layout(f"Trade {TRADE_SYM.get(base, base)}/{TRADE_SYM.get(quote, quote)}", body, "/trade", refresh=True,
                  wide_title=f"{TRADE_SYM.get(base, base)}/{TRADE_SYM.get(quote, quote)} {trade_num(tk.get('last'))} · Trade · Shbeeb Coin")


TRADE_CSS = """
:root{--paper:#0d0f14;--ink:#e8eaf0;--soft:#8b93a7;--rule:#262c3d;--accent:#f2b84b}
body{background:#0d0f14;color:#e8eaf0}
.wrap{max-width:1500px}
header{border-bottom-color:#262c3d} header nav a,.brand{color:#e8eaf0} header nav a.on{color:#f2b84b}
footer{border-top-color:#262c3d!important;color:#8b93a7} footer a{color:#c8cdd9}
.xx{font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,Roboto,sans-serif;padding:18px 0 10px}
.xx a{color:#f2b84b}
.xx h3{font-size:16px;margin:0 0 8px}
.xmuted,.xx small{color:#8b93a7}
.up{color:#3fcf8e}.dn{color:#ff6b6b}
.xhead{display:flex;flex-wrap:wrap;align-items:center;gap:14px 28px;padding:4px 0 18px}
.xpair{position:relative}
.xpair summary{list-style:none;cursor:pointer;display:grid;grid-template-columns:auto auto auto;align-items:center;column-gap:10px;padding:6px 10px;border-radius:12px}
.xpair summary::-webkit-details-marker{display:none}
.xpair summary:hover,.xpair[open] summary{background:#151922}
.xpn{font-size:24px;color:#8b93a7}.xpn b{color:#e8eaf0;letter-spacing:-.02em}
.xpair small{grid-column:1;grid-row:2}
.xbadge{font-size:10px;letter-spacing:.08em;border:1px solid #262c3d;border-radius:6px;padding:2px 6px;color:#8b93a7}
.xcaret{color:#8b93a7}
.xmenu{position:absolute;z-index:5;top:calc(100% + 6px);left:0;width:330px;max-height:70vh;overflow:auto;background:#151922;border:1px solid #262c3d;border-radius:12px;padding:8px;box-shadow:0 16px 40px #000a;display:flex;flex-direction:column}
.xmenu a{display:flex;gap:4px;padding:8px 10px;border-radius:8px;color:#8b93a7!important;text-decoration:none}
.xmenu a b{color:#e8eaf0}.xmenu a i{margin-left:auto;font-style:normal;font-size:12px;background:#f2b84b;color:#1a1305;border-radius:6px;padding:0 6px}
.xmenu a:hover,.xmenu a.on{background:#1b2030}
.xlast{padding-right:20px;border-right:1px solid #262c3d}
.xlast b{font-size:30px;letter-spacing:-.02em;font-variant-numeric:tabular-nums;display:block}
.xlast b span{font-size:15px;color:#8b93a7}
.xstat small,.xlast small{display:block;font-size:13px}
.xstat b{font-size:17px;font-variant-numeric:tabular-nums}
.xstat .xvusd{font-size:13px;font-weight:500;color:var(--soft)}
.xtrade{margin-left:auto;background:linear-gradient(180deg,#ffd27a,#f2b84b);color:#1a1305!important;text-decoration:none;font-weight:700;padding:10px 16px;border-radius:10px}
.xerr{color:#ff6b6b}
.xgrid{display:grid;grid-template-columns:minmax(0,1fr) 330px 300px;gap:14px;align-items:start}
.xgrid2{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin:14px 0}
.xcard{background:linear-gradient(180deg,#151922,#121621);border:1px solid #262c3d;border-radius:14px;padding:16px;margin-bottom:14px}
.xgrid .xcard,.xgrid2 .xcard{margin-bottom:0}
.xcard p{margin:6px 0}
.xph{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:10px;margin-bottom:12px}
.xph h3{margin:0}.xph h3 span{font-weight:500;font-size:13px;color:#8b93a7;margin-left:4px}
.xrng{display:flex;gap:2px}
.xrng a{color:#8b93a7!important;text-decoration:none;font-size:13px;font-weight:600;padding:5px 10px;border-radius:7px}
.xrng a.on{background:#1b2030;color:#f2b84b!important}
.xsvg{width:100%;height:auto;display:block}
.xsvg .xg{stroke:#262c3d;stroke-dasharray:2 4}
.xsvg .xtk{fill:#8b93a7;font-size:11px}
.xsvg .xl{fill:none;stroke-width:2;stroke-linejoin:round}
.xsvg .xl.up{stroke:#3fcf8e}.xsvg .xl.dn{stroke:#ff6b6b}
.xsvg .sup{stop-color:#3fcf8e}.xsvg .sdn{stop-color:#ff6b6b}
.xsvg .xll{stroke-dasharray:4 4;opacity:.7}.xsvg .xll.up{stroke:#3fcf8e}.xsvg .xll.dn{stroke:#ff6b6b}
.xsvg .xtag.up{fill:#3fcf8e}.xsvg .xtag.dn{fill:#ff6b6b}
.xsvg .xtagt{fill:#0b0d12;font-size:11px;font-weight:700}
.xusd{display:flex;align-items:baseline;gap:10px;flex-wrap:wrap;margin:2px 0 8px}.xusd .xbig{font-size:28px;font-weight:700;letter-spacing:-.01em}.xusd b{font-size:14px}.xusd small{color:#8b93a7;font-size:12.5px}
.xnote{color:#8b93a7;font-size:12.5px;margin:6px 0 0}.xsvg .xband{fill:#8b93a7;opacity:.13}.xsvg .xhit{fill:transparent}.xsvg .xhit:hover{fill:#ffffff0d}
.xsvg .xd{stroke:#151922;stroke-width:2}.xsvg .xd.up{fill:#3fcf8e}.xsvg .xd.dn{fill:#ff6b6b}
.xempty{min-height:300px;display:grid;place-content:center;text-align:center}
.xfoot{display:flex;justify-content:space-between;color:#8b93a7;font-size:12.5px;margin-top:10px}
.xlive{color:#3fcf8e}.xlive:before{content:"● ";font-size:9px;vertical-align:2px}
.xrow3,.xr{display:grid;grid-template-columns:1.1fr 1fr .9fr;gap:6px;font-variant-numeric:tabular-nums;padding:3px 8px;font-size:13.5px}
.xrow3 span:not(:first-child),.xr span:not(:first-child){text-align:right}
.xcols{color:#8b93a7;font-size:12.5px;padding-bottom:6px}
.xr{position:relative}
.xr:before{content:"";position:absolute;inset:1px 0 1px auto;width:var(--w);border-radius:3px;opacity:.14}
.xr.a:before{background:#ff6b6b}.xr.b:before{background:#3fcf8e}
.xr span{position:relative}
.xasks{display:flex;flex-direction:column;justify-content:flex-end;min-height:40px}
.xmid{display:flex;align-items:baseline;gap:8px;padding:10px 8px;margin:6px 0;border-top:1px solid #262c3d;border-bottom:1px solid #262c3d}
.xmid b{font-size:22px;font-variant-numeric:tabular-nums}
.xsp{margin-left:auto;font-size:12.5px}
.xn{color:#8b93a7;font-size:13px;padding:6px 8px;margin:0}
.xrecent{max-height:560px;overflow:auto}
.xscroll{overflow-x:auto}
.xt{width:100%;border-collapse:collapse;font-size:13.5px;font-variant-numeric:tabular-nums}
.xt th{text-align:left;color:#8b93a7;font-weight:600;font-size:12px;padding:6px 4px;border-bottom:1px solid #262c3d}
.xt td{padding:8px 4px;border-bottom:1px solid #1d2232}
.xt .num{text-align:right}
@media(max-width:1200px){.xgrid{grid-template-columns:minmax(0,1fr) minmax(0,1fr)}.xchart{grid-column:1/-1}}
@media(max-width:760px){.xgrid,.xgrid2{grid-template-columns:minmax(0,1fr)}.xlast{border:0}.xtrade{margin-left:0}}
"""


@page_route("/benchmarks", refresh=True)
def page_benchmarks():
    m = stats.get("main") or {}
    net = m.get("guesses_per_s") or 0
    # the cards always show; the per-day and per-coin columns need the network's speed (blank for the first minute after a restart)
    miner_day = 86400 / TARGET * subsidy(m["height"]) * .75 / COIN if net else 0      # SHBC paid to all miners a day
    rows = []
    for name, maker, g, w, drawn in sorted(BENCH, key=lambda b: -b[2]):
        per_day = g / (net + g) * miner_day if net else 0
        kwh_day = (w or 0) * 24 / 1000
        cost = "".join(f'<td class=num>${kwh_day * p / per_day:,.3f}</td>' for p in KWH) if per_day > 0 and w else "<td class=num>–</td>" * len(KWH)
        rows.append(f'<tr><td><b>{html.escape(name)}</b> <span class=note>{maker}</span></td>'
                    f'<td class=num>{fmt_speed(g)}</td>'
                    f'<td class=num>{f"{w} W" if w else "–"}{"" if drawn or not w else "*"}</td><td class=num>{f"{per_day:,.2f}" if net else "–"}</td>{cost}</tr>')
    measure = ("<p><b>Mac or Linux</b></p>" + cmd(f"curl -fsSL {MINER_RAW} -o ~/shbeeb-node/miner/gpu_miner.py")
               + cmd("~/shbeeb-node/venv/bin/python ~/shbeeb-node/miner/gpu_miner.py --bench")
               + "<p><b>Windows</b> (PowerShell)</p>"
               + cmd(f'Invoke-WebRequest {MINER_RAW} -OutFile "{WIN_HOME}\\miner\\gpu_miner.py"')
               + cmd(f"{WIN_PY} {WIN_HOME}\\miner\\gpu_miner.py --bench")
               + "<p class=note>NVIDIA cards report their own power draw. On AMD, Intel and Apple, add the card&rsquo;s "
                 "power yourself (from your monitoring tool, or its rated power).</p>")
    body = f"""<h1 class=page>GPU benchmarks</h1>
<section class=first><p>How fast graphics cards mine ShbeebHash with the standard miner, how many SHBC each
would earn a day at today&rsquo;s network speed, and what the electricity for one SHBC costs. {f"""The network makes
<b>{fmt_speed(net)} guesses a second</b> right now (last {SPEED_WIN} blocks); miners share about
<b>{miner_day:,.0f} SHBC a day</b> (75% of each block).""" if net else "The network&rsquo;s numbers are still loading, so the per-day columns fill in within a minute."}</p>
<div style="overflow-x:auto"><table class=list><tr><th>Card</th><th class=num>Guesses/s</th><th class=num>Power</th>
<th class=num>SHBC a day</th>{"".join(f'<th class=num>Power per SHBC at ${p:.2f}/kWh</th>' for p in KWH)}</tr>{"".join(rows)}</table></div>
<p class=note>Every speed here was measured on that card with the standard miner. The 56 NVIDIA cards were rented one
at a time on Clore.ai in December 2026 and each ran the miner&rsquo;s built-in speed test (CUDA engine, default settings,
30 seconds); the A4000, Apple and AMD rows are from our own machines (AMD and Apple: OpenCL). Power is the card&rsquo;s
own reading while mining; * marks rated power where no reading was taken (Apple: GPU only, approximate), and &ndash; means
the host reported none. Cards not listed haven&rsquo;t been
measured yet.
On NVIDIA RTX 30, 40 and 50 series cards the <a href="/mine#turbo">turbo miner</a> is much faster than the standard
miner listed here (RTX 3060: 2.78M guesses/s; RTX 4090: 17.2M; RTX 5090: 22.5M).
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
             ("TRON", "TRX", "hold, send"), ("Solana", "SOL", "hold, send; swaps later")]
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
           ("GET", "/api/e/orders", "Open escrow orders (the <a href=\"/trade\">order book</a>)."),
           ("GET", "/api/e/trades?market=shbc/ltc", "Filled escrow trades in one market, newest first."),
           ("GET", "/api/e/ticker?market=shbc/ltc", "24-hour last price, change, high, low and volume of one market."),
           ("GET", "/api/e/orders/&lt;id&gt;", "One escrow order and its status."),
           ("GET", "/downloads/&lt;file&gt;", "Node, miner and wallet packages."),
           ("GET", "/model/&lt;fingerprint&gt;.bin", "A shared training model, by its SHA256.")]
    rows = "".join(f'<tr><td class=mono>{m}</td><td class=mono>{p}</td><td>{d}</td></tr>' for m, p, d in eps)
    body = f"""<h1 class=page>API</h1>
<section class=first><p>Everything this site shows is open JSON, read straight from this seed&rsquo;s own main-network node.
No key needed; responses allow any origin. Please stay under about {EXPLORER_PER_MIN} explorer and {WALLET_PER_MIN}
wallet requests a minute.</p>
<table class=list><tr><th>Method</th><th>Path</th><th>Returns</th></tr>{rows}</table>
<p class=note>Example: <code>curl -s https://shbeebcoin.com/api/status</code></p></section>"""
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
                "wallet.css": "text/css; charset=utf-8", "wshbc.svg": "image/svg+xml"}   # wshbc.svg: token logo for MetaMask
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
# The site is behind Cloudflare, so the connecting address is usually Cloudflare's, shared by many visitors. Its
# CF-Connecting-IP header names the real visitor; believed only from Cloudflare's own addresses (cloudflare.com/ips-v4).
CLOUDFLARE = [ipaddress.ip_network(n) for n in (
    "173.245.48.0/20 103.21.244.0/22 103.22.200.0/22 103.31.4.0/22 141.101.64.0/18 108.162.192.0/18 190.93.240.0/20 "
    "188.114.96.0/20 197.234.240.0/22 198.41.128.0/17 162.158.0.0/15 104.16.0.0/13 104.24.0.0/14 172.64.0.0/13 131.0.72.0/22").split()]


def visitor_ip(data, peer):
    m = re.search(rb"\r\nCF-Connecting-IP:[ \t]*([0-9A-Fa-f.:]{2,45})[ \t]*\r\n", data.partition(b"\r\n\r\n")[0] + b"\r\n", re.I)
    if not m:
        return peer
    try:
        a = ipaddress.ip_address(peer)
        if any(a in n for n in CLOUDFLARE):
            return str(ipaddress.ip_address(m.group(1).decode()))
    except ValueError:
        pass
    return peer


def visitor_key(ip):
    """What per-visitor limits count: an IPv4 address, or the /64 an IPv6 address is in (one customer has a whole one)."""
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if a.version == 6 and a.ipv4_mapped:
        return str(a.ipv4_mapped)
    return str(ipaddress.ip_network((a, 64), strict=False).network_address) if a.version == 6 else str(a)


def with_visitor(data, peer):
    """The request as our own services get it: X-Forwarded-For is the visitor's address as we know it, and nothing the
    visitor wrote about their address is left (the bridge and the escrow limit what one visitor may do). One request per
    connection (Connection: close), see one_request()."""
    line, _, rest = data.partition(b"\r\n")
    head, sep, body = rest.partition(b"\r\n\r\n")
    keep = [h for h in head.split(b"\r\n") if h.partition(b":")[0].strip().lower() not in
            (b"x-forwarded-for", b"cf-connecting-ip", b"x-real-ip", b"true-client-ip", b"forwarded", b"connection")]
    return b"\r\n".join([line, b"X-Forwarded-For: " + visitor_key(visitor_ip(data, peer)).encode(), b"Connection: close", *keep]) + sep + body


BLOCK_CACHE = 16                      # whole blocks kept; 300 was more than this small server has room for
block_cache = {}                      # block hash -> verbose block (blocks deep enough not to change)
scan_lock = threading.Lock()          # scantxoutset runs one at a time
scan_cache = {}                       # address -> (time, result)


MINED_TAG = ' <span class="tag dim">mined</span>'


class NotFound(Exception):
    pass


class NodeBusy(Exception):
    """The node didn't answer in time."""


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
    except OSError as e:                  # refused, reset or timed out (URLError and TimeoutError are both OSErrors)
        raise NodeBusy(str(e))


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
        while len(block_cache) >= BLOCK_CACHE:
            block_cache.pop(next(iter(block_cache)), None)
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


round_rows = {}                       # training round -> its explorer row, once it can't change any more
rounds_html = ""                      # the explorer's rounds table, made by the refresh thread


def page_explorer():
    """Only from memory. It used to ask the node ~50 questions per visit; on a busy node one of them always timed out
    and the page never loaded (2026-12-20)."""
    ch = chain
    if not ch:
        raise NodeBusy
    tip = max(ch)
    rows = []
    for h in range(tip, max(-1, tip - 20), -1):
        b = ch.get(h)
        if not b:
            continue
        rows.append(f'<tr><td><a href="/block/{h}">{h:,}</a></td><td>{ago(b["time"])} ago</td>'
                    f'<td class=num>{b["ntx"]}</td><td class=num>{b["size"]:,} B</td>'
                    f'<td class=num>{amt(sats(b["reward"]))}</td></tr>')
    L = stats.get("main", {}).get("training", {}).get("length", 60)
    body = (f'<h1 class=page>Explorer</h1>{search_form()}'
            f'<section><h2>Latest blocks</h2><table class=list><tr><th>Height</th><th>Mined</th>'
            f'<th class=num>Txs</th><th class=num>Size</th><th class=num>Coinbase pays</th></tr>{"".join(rows)}</table></section>'
            f'<section><h2>Training rounds</h2><p class=note>Every {L} blocks trainers improve the shared model and '
            f'check each other\'s work.</p>'
            + (f'<table class=list><tr><th>Round</th><th>Blocks</th><th class=num>Commits</th>'
               f'<th>Result</th><th>Model after</th></tr>{rounds_html}</table>' if rounds_html else
               '<p class=note>Loading the rounds; they show up within a minute.</p>') + '</section>')
    return shell("Explorer", body)


def refresh_explorer_rounds(tip):
    """The last six training rounds, made between visits. Finished rounds are asked for only once."""
    global rounds_html
    L = stats.get("main", {}).get("training", {}).get("length", 60)
    cur = tip // L
    out = []
    for e in range(cur, max(-1, cur - 6), -1):
        if e in round_rows:
            out.append(round_rows[e])
            continue
        try:
            t = main_rpc("gettraininginfo", e)
        except NotFound:
            continue
        done = e < cur - 2                        # two rounds on, its result is final
        if not t["complete"]:
            state, done = "in progress", False
        elif t.get("version", 1) >= 3:
            fin = final_of(e)
            state = f'{len(fin["paid"])} paid' if fin else f'{len(t["accepted"])} accepted, final after round {e + 1}'
            done = done and bool(fin)
        else:
            state = f'{len(t["accepted"])} paid'
        row = (f'<tr><td><a href="/round/{e}">Round {e}</a></td><td>{t["first_height"]:,}–{t["first_height"] + L - 1:,}</td>'
               f'<td class=num>{len(t["commits"])}</td><td>{state}</td>'
               f'<td class=mono>{t["next_model"][:16]}…</td></tr>')
        if done:
            round_rows[e] = row
        out.append(row)
    for e in [e for e in round_rows if e < cur - 20]:
        del round_rows[e]
    rounds_html = "".join(out)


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
    where = (f'<a href="/block/{bh}">block {main_rpc("getblockheader", bh)["height"]:,}</a>, {tx.get("confirmations", 0):,} confirmations'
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


def _unspent(call, error, addrs):
    wallet_api()                          # makes wallet_api importable
    import wallet_api as w
    return w.unspent(call, error, addrs)


def address_scan(a):
    """Unspent outputs of one address (from the node's address index, see wallet_api.unspent), cached for a minute."""
    if not re.fullmatch(r"[A-Za-z0-9]{20,90}", a) or not main_rpc("validateaddress", a).get("isvalid"):
        raise NotFound("not a Shbeeb address")
    hit = scan_cache.get(a)
    if not hit or time.time() - hit[0] > 60:
        if not scan_lock.acquire(timeout=20):
            raise NotFound("the explorer is busy; try again in a moment")
        try:
            res = _unspent(main_rpc, NotFound, [a])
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
    at = {}                               # height -> block hash: the address index gives only the height, a scan gives both
    for u in utxos[:200]:
        if u["height"] not in at:
            at[u["height"]] = u.get("blockhash") or main_rpc("getblockhash", u["height"])
    urows = "".join(f'<tr><td class=mono><a href="/tx/{u["txid"]}?b={at[u["height"]]}">{u["txid"][:24]}…:{u["vout"]}</a>'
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
    again = {(x["target"], x["slice"]): x for x in t.get("second_checks", [])}
    for d in t["disputes"]:
        if "slice" in d:                                    # fair checks: a dispute names one slice, repeated by others
            x = again.get((d["target"], d["slice"]), {"checks": [], "verdict": "open"})
            d = dict(d, jury=[[c["checker"], d["slice"]] for c in x["checks"]], jury_checks=[c["status"] for c in x["checks"]])
            if x["verdict"] != "open":
                d["good"] = x["verdict"] == "true"
        jury = " ".join(f'<span class="tag {"ok" if st == "pass" else "bad" if st in ("fail", "forged") else "dim"}">'
                        f'{short.get(j[0], "?")} {st}</span>' for j, st in zip(d["jury"], d["jury_checks"]))
        decision = ("" if "good" not in d else "honest" if d["good"] else "fake")
        outcome = (fin["outcomes"].get(d["target"]) or fin["outcomes"].get(d["txid"], "")) if fin else ""
        rows.append(f'<tr><td><a class=mono href="/tx/{d["target"]}">{d["target"][:16]}…</a> '
                    f'<span class=note>(round {e - 1})</span></td><td>{jury or "<span class=note>no jury</span>"}</td>'
                    f'<td>{decision}{f" &middot; dispute {outcome}" if outcome else ""}</td>'
                    f'<td class=num>{amt(d["bond"])}</td></tr>')
    return (f'<section><h2>Disputes judged this round</h2><table class=list><tr><th>Disputed commit</th>'
            f'<th>Jury (trainers of this round)</th><th>Decision</th><th class=num>Bond</th></tr>{"".join(rows)}</table>'
            f'<p class=note>A dispute says a commit of round {e - 1} was fake (or, for one that was failed, that it was '
            f'honest). Jurors replay slices of it; most passes means honest. A winning dispute gets its bond back, plus '
            f'a reward from the cheater\'s deposit if the commit had been accepted; a losing one loses its bond.</p></section>')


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
    except NodeBusy:
        return "503", shell("Busy", '<h1 class=page>One moment</h1><p>The Shbeeb Coin node behind this site is busy and '
                                    'didn\'t answer in time. Your coins and the network are fine. Please reload the page '
                                    'in a few seconds.</p>', " / Busy")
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


SERVICE_BODY = 1 << 20                 # largest request body for the escrow and the bridge


async def one_request(data, reader):
    """The first request in `data`, whole and with nothing after it: whatever else the visitor sends must not reach the
    service, where it would pass as a request of ours. None if it isn't a plain request with a sensible length."""
    head, sep, body = data.partition(b"\r\n\r\n")
    if not sep:
        return None
    lines = [h.partition(b":") for h in head.split(b"\r\n")[1:]]
    if b"\n" in head.replace(b"\r\n", b"") or any(n.strip().lower() in (b"transfer-encoding", b"upgrade") for n, _, _ in lines):
        return None
    sizes = [v.strip() for n, _, v in lines if n.strip().lower() == b"content-length"]
    if len(sizes) > 1 or sizes and not re.fullmatch(rb"[0-9]{1,9}", sizes[0]) or sizes and int(sizes[0]) > SERVICE_BODY:
        return None
    size = int(sizes[0]) if sizes else 0
    while len(body) < size:
        chunk = await asyncio.wait_for(reader.read(65536), 15)
        if not chunk:
            return None
        body += chunk
    return head + sep + body[:size]


async def proxy_service(target, data, reader, writer):
    """Passes one request to a service of ours that limits visitors, and its answer (also a long live one) back."""
    try:
        req = await one_request(data, reader)
    except asyncio.TimeoutError:
        req = None
    if req is None:
        writer.write(respond("400 Bad Request", b"bad request\n", "text/plain"))
        return
    host, port = target.rsplit(":", 1)
    try:
        up_r, up_w = await asyncio.open_connection(host, int(port))
    except OSError:
        writer.write(respond("502 Bad Gateway", b"the site is restarting, try again in a moment\n", "text/plain"))
        return
    up_w.write(with_visitor(req, writer.get_extra_info("peername")[0]))

    async def gone():                      # the visitor left (or keeps talking, which nobody hears): stop when they leave
        try:
            while await reader.read(65536):
                pass
        except ConnectionError:
            pass
    down, left = asyncio.ensure_future(pipe(up_r, writer)), asyncio.ensure_future(gone())
    try:
        await asyncio.wait((down, left), return_when=asyncio.FIRST_COMPLETED)
        if not down.done():                # a visitor may close their sending side and still read
            await asyncio.wait((down,), timeout=30)
    finally:
        for t in (down, left):
            t.cancel()
        up_w.close()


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
PAGE_QUERY = contextvars.ContextVar("PAGE_QUERY", default="")
COIN_SITE = "https://shbeebcoin.com"
ESCROW_UPSTREAM = os.environ.get("SHBEEB_ESCROW", "127.0.0.1:8098")
BRIDGE_UPSTREAM = os.environ.get("SHBEEB_BRIDGE", "127.0.0.1:8099")      # wSHBC bridge (wallet/WRAPPED.md)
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
SCRIPT_PAGES = {"/mine", "/pools", "/benchmarks"}
AI_CSP = DEFAULT_CSP + "; script-src 'self'; worker-src 'self'; connect-src 'self'"   # the AI page's playground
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


# ---------------------------------------------------------------- GPU rental (wallet/RENTALS.md)
RENT_COINS = [("shbc", "SHBC", 10**8), ("btc", "BTC", 10**8), ("ltc", "LTC", 10**8), ("usdcpol", "USDC", 10**6)]
RENT_UNIT = {c: u for c, _, u in RENT_COINS}
RENT_SYM = {c: s for c, s, _ in RENT_COINS}
RENT_CSP = DEFAULT_CSP + "; script-src 'self'; connect-src 'self'"
RIG_FILES = {"constraints.txt": "text/plain", "setup.sh": "text/x-shellscript", "setup.ps1": "text/plain", "shbeeb_rig.py": "text/x-python",
             "gpu_miner.py": "text/x-python", "shbeebhash.py": "text/x-python", "shbeebhash.cl": "text/plain"}
RENT_CSS = """<style>
.rigs td,.rigs th{vertical-align:top}.rigs .hw{color:var(--soft);font-size:14px}
.pill{display:inline-block;font:600 11px/1 ui-sans-serif,system-ui,sans-serif;letter-spacing:.06em;text-transform:uppercase;
  padding:4px 7px;border-radius:99px;border:1px solid var(--rule)}.pill.free{color:#15803d;border-color:#15803d}
.pill.rented,.pill.reserved{color:var(--accent);border-color:var(--accent)}
form.rent{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px 22px;max-width:760px}
form.rent label{display:flex;flex-direction:column;gap:6px;font:600 12px/1.2 ui-sans-serif,system-ui,sans-serif;
  letter-spacing:.06em;text-transform:uppercase;color:var(--soft)}
form.rent .wide{grid-column:1/-1}form.rent [hidden],.btn[hidden]{display:none}
form.rent input,form.rent select{font:16px ui-monospace,"SF Mono",Menlo,monospace;padding:9px 10px;border:1px solid var(--ink);
  background:#fff;color:var(--ink);border-radius:0;width:100%}
form.rent button,.btn{font:600 14px/1 ui-sans-serif,system-ui,sans-serif;letter-spacing:.04em;padding:13px 20px;border:0;
  background:var(--ink);color:var(--paper);cursor:pointer}
.total{font:500 22px/1.3 ui-monospace,"SF Mono",Menlo,monospace}.err{color:#b91c1c;font-weight:600}
.deposit{border:1px solid var(--ink);padding:16px 18px;margin:14px 0;max-width:760px}
.deposit code,.first p code{font-size:15px;word-break:break-all}.bar2{height:10px;background:var(--rule);margin:8px 0 4px;max-width:760px}
.bar2 i{display:block;height:100%;background:var(--accent)}
@media(max-width:700px){form.rent{grid-template-columns:1fr}.rigs .hide-m{display:none}}
</style>"""


def rent_amount(units, coin):
    d = decimal.Decimal(int(units)) / RENT_UNIT.get(coin, 10**8)
    s = f"{d:f}"
    return (s.rstrip("0").rstrip(".") if "." in s else s) or "0"


def rent_shbc_per_hour(rate):
    """SHBC a rig of `rate` guesses/s mines in an hour, on average, at today's network speed (75% miner share, 2% pool fee)."""
    m = stats.get("main") or {}
    net = m.get("guesses_per_s")
    if not net or not rate:
        return None
    return rate / (net + rate) * 3600 / TARGET * subsidy(m["height"]) * .75 * .98 / COIN


@page_route("/gpu-rental", refresh=False)
def page_gpu_rental():
    r = esc_get("/rent/rigs")
    rigs = (r or {}).get("rigs", [])
    coins = [c for c in (r or {}).get("coins", [c for c, _, _ in RENT_COINS]) if c in RENT_UNIT]
    fee = (r or {}).get("fee_bps", 300) / 100
    rows, opts = [], []
    for g in rigs:
        hw = " · ".join(html.escape(x) for x in (g["hardware"].get("gpu"), g["hardware"].get("cpu")) if x)
        prices = "<br>".join(f'{rent_amount(g["prices"][c], c)} {RENT_SYM[c]}' for c in coins if c in g["coins"])
        exp = rent_shbc_per_hour(g["hashrate"])
        st = g["status"]
        stl = {"free": "Available", "reserved": "Reserved", "rented": "Rented"}.get(st, st)
        until = f'<br><span class=hw>until {time.strftime("%H:%M UTC", time.gmtime(g["rented_until"]))}</span>' if g.get("rented_until") else ""
        rows.append(f'<tr data-rig="{html.escape(g["id"])}"><td><b>{html.escape(g["name"])}</b><br><span class=hw>{hw or "&nbsp;"}</span></td>'
                    f'<td class=num>{fmt_speed(g["hashrate"])}/s<br><span class=hw>{f"≈ {exp:,.2f} SHBC/h" if exp else ""}</span></td>'
                    f'<td class=num>{prices}<br><span class=hw>per hour</span></td>'
                    f'<td><span class="pill {st}">{stl}</span>{until}</td></tr>')
        if st == "free":
            data = html.escape(json.dumps({c: g["prices"][c] for c in g["coins"] if c in coins}))
            opts.append(f'<option value="{g["id"]}" data-prices="{data}">{html.escape(g["name"])} · {fmt_speed(g["hashrate"])}/s</option>')
    if r is None:
        table = "<p class=note>The rental service is restarting; try again in a minute.</p>"
    elif not rows and r is not None:
        table = "<p class=note>No rigs are online right now. Be the first: see <a href=\"#sell\">Rent out your GPU</a> below.</p>"
    else:
        table = (f'<div class=tscroll><table class="list rigs"><tr><th>Rig</th><th class=num>Speed (measured by the pool)</th>'
                 f'<th class=num>Price</th><th>Status</th></tr>{"".join(rows)}</table></div>'
                 f'<p class=note>Speed is what the <a href="https://shbeebpool.com/coin/">Shbeeb pool</a> saw each rig deliver '
                 f'over the last hour, not what the seller typed in. SHBC/h is the average at today&rsquo;s network speed; '
                 f'luck swings it.</p>')
    coin_opts = "".join(f'<option value="{c}">{RENT_SYM[c]}{" (Polygon)" if c == "usdcpol" else ""}</option>' for c in coins)
    form = (f"""<form class=rent id=rentform>
<label class=wide>Rig<select name=rig required>{"".join(opts)}</select></label>
<label>Pay with<select name=coin required>{coin_opts}</select></label>
<label>Hours<input name=hours type=number min=1 max=72 value=1 required></label>
<label class=wide>Your SHBC address (the mined coins go here)<input name=address required autocomplete=off spellcheck=false placeholder="shb1q…"></label>
<label class="wide refund">Refund address for unused time (same coin you pay with)<input name=refund autocomplete=off spellcheck=false></label>
<div class=wide><div class=total id=total>&nbsp;</div><p class=note id=totalnote></p></div>
<div class=wide><button type=submit>Rent this rig</button> <span class=err id=err></span></div>
</form>""" if opts else "<p class=note>Every rig is busy right now; check back soon.</p>")
    body = f"""{RENT_CSS}<h1 class=page>GPU rental</h1>
<section class=first><h3>Rent a GPU that mines Shbeeb Coin straight to your address.</h3>
<ol class=steps>
<li>Pick a rig, how many hours, and the coin you pay with: SHBC, BTC, LTC or USDC on Polygon.</li>
<li>Send the price to the deposit address shown. It waits at the escrow; nobody can spend it yet.</li>
<li>The rig mines to your SHBC address through the Shbeeb pool until the time is up. The seller is paid for the work the pool saw
delivered; anything the rig didn&rsquo;t deliver (downtime, a slower card) goes back to you.</li>
</ol></section>
<section><h2>Rigs</h2>{table}</section>
<section id=rent><h2>Rent</h2>{form}</section>
<section><h2>How billing works</h2><div class=cols><div>
<p><b>The pool is the meter.</b> Every share a rig sends carries your address and the rental&rsquo;s worker name, so the
work delivered to you is counted by the pool, not reported by the seller.</p>
<p><b>Downtime is free.</b> The seller gets the price &times; the share of the time that passed &times; how much of the
rig&rsquo;s measured speed it delivered (90% or better counts as full). The rest is refunded when the rental ends.</p></div><div>
<p><b>Rentals can end early.</b> If a rig sends no shares for 30 minutes, or its seller takes it back, the rental ends and
the unused part is refunded. You can also stop a rental any time from its page.</p>
<p><b>Mined coins come from the pool</b> in its normal PPLNS payouts (2% pool fee), after the usual 100-block wait.
The rental fee is {fee:g}% of what the seller is paid; refunds carry none.</p></div></div></section>
<section id=sell><h2>Rent out your GPU</h2>
<p>Run the setup on the computer with the graphics card. It installs the Shbeeb miner and a small terminal dashboard where you
set the rig&rsquo;s name, your payout addresses and your price per hour in each coin. You choose what the rig does while
nobody is renting: mine Shbeeb Coin for you, or rest (rent only). You can end a rental at any time from the dashboard;
you&rsquo;re paid for the work delivered so far and the renter gets the rest back. Renters never get access to your
computer: the only thing the server ever tells the dashboard is which address to mine to.</p>
<h3>macOS or Linux</h3><div class=cmd><pre class=cmd><code>curl -fsSL {COIN_SITE}/rig/setup.sh | bash</code></pre></div>
<h3>Windows (PowerShell)</h3><div class=cmd><pre class=cmd><code>irm {COIN_SITE}/rig/setup.ps1 | iex</code></pre></div>
<p class=note>Needs Python 3 (installed for you on Windows). NVIDIA cards use CUDA; AMD and Intel use OpenCL; Apple GPUs use
Metal. Your rig is listed once the pool has measured its speed, a few minutes after it starts mining. Payouts arrive when each
rental ends, minus the {fee:g}% fee. Run the same command again to update; <code>--setup</code> changes prices,
<code>--remove</code> takes the rig off the market.</p></section>
<script src="/copy.js"></script><script src="/gpu-rental.js"></script>"""
    return layout("GPU rental", body, "/gpu-rental", script=True)


@page_route("/gpu-rental/rental", "/gpu-rental", refresh=True)
def page_gpu_rental_status():
    q = dict(x.split("=", 1) for x in PAGE_QUERY.get().split("&") if "=" in x)
    rid = q.get("id", "")
    r = esc_get(f"/rent/rentals/{rid}") if re.fullmatch(r"[0-9a-f]{16}", rid) else None
    if not r or "error" in r:
        return layout("Rental", "<h1 class=page>Rental not found</h1><p>Check the link, or <a href=\"/gpu-rental\">pick a rig</a>.</p>",
                      "/gpu-rental")
    coin, sym = r["coin"], RENT_SYM.get(r["coin"], r["coin"].upper())
    amt = rent_amount(r["amount"], coin)
    now = time.time()
    st = r["status"]
    head = {"funding": "Waiting for your payment", "running": "Mining for you", "settling": "Finished: working out the bill",
            "done": "Finished and paid out", "expired": "Not paid in time", "cancelled": "Cancelled"}.get(st, st)
    parts = [f'<p class=lede>{html.escape(r["rig"]["name"] or "")} &middot; {r["hours"]} hour{"s" if r["hours"] != 1 else ""} '
             f'&middot; {amt} {sym}</p>']
    if st == "funding":
        left = max(0, r["pay_by"] - now)
        parts.append(f'<div class=deposit><p>Send exactly <b>{amt} {sym}</b>{" on the Polygon network" if coin == "usdcpol" else ""} to</p>'
                     f'<div class=cmd><pre class=cmd><code>{html.escape(r["deposit"]["address"])}</code></pre></div>'
                     f'<p class=note>The rig is held for you for {int(left // 60)} more minutes. Mining starts as soon as the '
                     f'payment confirms ({"a few blocks" if coin != "usdcpol" else "about 2 minutes"}). Coins sent late are refunded.</p></div>')
    if st in ("running", "settling", "done"):
        planned = r["hours"] * 3600
        el = min(planned, (r["ended"] or now) - r["started"])
        exp = r["rate"] * max(el, 1) * 0.9
        deliv = min(1, r["delivered"] / exp) if exp else 0
        parts.append(f'<p>Time: {dur(el)} of {dur(planned)}' + (f' (ends {time.strftime("%H:%M UTC", time.gmtime(r["ends"]))})' if st == "running" else "") + '</p>'
                     f'<div class=bar2><i style="width:{min(100, el / planned * 100):.1f}%"></i></div>'
                     f'<p>Delivered: {fmt_speed(r["delivered"] / max(el, 1))}/s on average, {deliv * 100:.0f}% of the rig&rsquo;s measured '
                     f'{fmt_speed(r["rate"])}/s (90% or more counts as full) &middot; {r["shares"]:,} shares</p>'
                     f'<p>Mining to <a href="/explorer?q={html.escape(r["address"])}"><code>{html.escape(r["address"])}</code></a> '
                     f'through the <a href="https://shbeebpool.com/coin/">Shbeeb pool</a>; mined coins arrive in its payouts.</p>')
    if r.get("why"):
        parts.append(f'<p><b>Ended early:</b> {html.escape(r["why"])}.</p>')
    if r.get("billed") is not None:
        back = int(r["amount"]) - int(r["billed"])
        parts.append(f'<p><b>Bill:</b> {rent_amount(r["billed"], coin)} {sym} to the seller; {rent_amount(back, coin)} {sym} '
                     f'refunded to you (minus the network fee).</p>')
    pays = r.get("payouts") or []
    if pays:
        parts.append("<p>Payouts: " + ", ".join(f'{html.escape(p.get("kind", ""))} {html.escape(str(p.get("status", "")))}'
                                                 + (f' (<code>{html.escape(p["txid"][:16])}…</code>)' if p.get("txid") else "")
                                                 for p in pays) + "</p>")
    if st in ("funding", "running"):
        parts.append(f'<p><button class=btn id=stop data-id="{rid}" hidden>{"Cancel" if st == "funding" else "Stop the rental now"}</button> '
                     f'<span class=err id=err></span></p><p class=note id=stopnote>Only the browser that started this rental can stop it. '
                     f'Bookmark this page to come back to it.</p>')
    body = f"""{RENT_CSS}<h1 class=page>{head}</h1><section class=first>{"".join(parts)}
<p class=note>This page refreshes every minute. <a href="/gpu-rental">All rigs</a></p></section><script src="/gpu-rental.js"></script>"""
    return layout("GPU rental", body, "/gpu-rental", script=True)


RENT_JS = rb"""(function () {
  var UNIT = { shbc: 1e8, btc: 1e8, ltc: 1e8, usdcpol: 1e6 }, SYM = { shbc: "SHBC", btc: "BTC", ltc: "LTC", usdcpol: "USDC" };
  var base = location.pathname.replace(/\/gpu-rental.*$/, "");
  function fmt(units, coin) { var s = (Number(units) / UNIT[coin]).toFixed(coin === "usdcpol" ? 6 : 8); return s.replace(/\.?0+$/, ""); }
  var f = document.getElementById("rentform");
  if (f) {
    var total = document.getElementById("total"), note = document.getElementById("totalnote"), err = document.getElementById("err");
    var update = function () {
      var o = f.rig.options[f.rig.selectedIndex], prices = o ? JSON.parse(o.getAttribute("data-prices")) : {};
      Array.prototype.forEach.call(f.coin.options, function (c) { c.disabled = !prices[c.value]; });
      if (!prices[f.coin.value]) { for (var i = 0; i < f.coin.options.length; i++) if (prices[f.coin.options[i].value]) { f.coin.selectedIndex = i; break; } }
      var c = f.coin.value, h = Math.max(1, Math.floor(Number(f.hours.value) || 1));
      f.querySelector(".refund").hidden = c === "shbc";
      if (!prices[c]) { total.textContent = "This rig takes none of these coins."; return; }
      total.textContent = fmt(BigInt(prices[c]) * BigInt(h), c) + " " + SYM[c];
      note.textContent = fmt(prices[c], c) + " " + SYM[c] + " an hour. That is the most you pay: downtime and slow delivery are refunded.";
    };
    ["change", "input"].forEach(function (e) { f.addEventListener(e, update); });
    update();
    f.addEventListener("submit", function (ev) {
      ev.preventDefault(); err.textContent = "";
      var b = f.querySelector("button"); b.disabled = true;
      var body = { rig: f.rig.value, coin: f.coin.value, hours: Number(f.hours.value), address: f.address.value.trim(),
                   refund: f.coin.value === "shbc" ? f.address.value.trim() : f.refund.value.trim() };
      fetch(base + "/api/e/rent/rentals", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })
        .then(function (r) { return r.json().then(function (j) { if (!r.ok) throw new Error(j.error || r.status); return j; }); })
        .then(function (j) {
          try { localStorage.setItem("shbeeb-rental-" + j.id, j.token); } catch (e) {}
          location.href = base + "/gpu-rental/rental?id=" + j.id;
        })
        .catch(function (e) { err.textContent = e.message; b.disabled = false; });
    });
  }
  // Rigs that go offline leave the list (and the Rent menu) without a reload: re-check every 20 s.
  var rigTable = document.querySelector("table.rigs");
  if (rigTable) {
    var prune = function () {
      fetch(base + "/api/e/rent/rigs", { cache: "no-store" })
        .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
        .then(function (j) {
          var on = {};
          (j.rigs || []).forEach(function (g) { if (g.online) on[g.id] = g; });
          Array.prototype.forEach.call(rigTable.querySelectorAll("tr[data-rig]"), function (tr) {
            if (!on[tr.getAttribute("data-rig")]) tr.parentNode.removeChild(tr);
          });
          if (f) Array.prototype.slice.call(f.rig.options).forEach(function (o) {
            var g = on[o.value];
            if (!g || g.status !== "free") { o.parentNode.removeChild(o); update(); }
          });
          if (f && !f.rig.options.length) return location.reload();
          if (!rigTable.querySelector("tr[data-rig]")) location.reload();     // empty now: show the "no rigs" page
        })
        .catch(function () {});
    };
    setInterval(prune, 20000);
  }
  var stop = document.getElementById("stop");
  if (stop) {
    var id = stop.getAttribute("data-id"), tok = null;
    try { tok = localStorage.getItem("shbeeb-rental-" + id); } catch (e) {}
    if (tok) { stop.hidden = false; document.getElementById("stopnote").hidden = true; }
    stop.addEventListener("click", function () {
      if (!confirm("Stop this rental now? The seller is paid for the work delivered so far and the rest is refunded.")) return;
      stop.disabled = true;
      fetch(base + "/api/e/rent/rentals/" + id + "/stop", { method: "POST", headers: { "Content-Type": "application/json" },
                                                          body: JSON.stringify({ token: tok }) })
        .then(function (r) { return r.json().then(function (j) { if (!r.ok) throw new Error(j.error || r.status); location.reload(); }); })
        .catch(function (e) { document.getElementById("err").textContent = e.message; stop.disabled = false; });
    });
  }
})();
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


async def send_file(writer, fpath):
    """Sends a file a piece at a time, and hangs up on a client that stops reading. Holding whole model files in
    memory for stalled downloads used up the server's memory and froze the site (2026-12-18)."""
    with open(fpath, "rb") as f:
        while chunk := f.read(65536):
            writer.write(chunk)
            try:
                await asyncio.wait_for(writer.drain(), SEND_STALL)
            except asyncio.TimeoutError:
                writer.transport.abort()       # close() would keep waiting to send what is buffered
                return


async def render(fn, *args):
    """Runs a page in a thread. A node timeout must not look like a visitor's: those are dropped without an answer."""
    def run():
        try:
            return fn(*args)
        except OSError as e:
            raise NodeBusy(str(e)) from e
    return await asyncio.to_thread(run)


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
        await proxy_service(ESCROW_UPSTREAM, data, reader, writer)
        return
    if path.startswith("/api/b/"):      # wSHBC bridge, a separate service
        await proxy_service(BRIDGE_UPSTREAM, data, reader, writer)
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
        size = os.path.getsize(fpath)
        writer.write(f"HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\nContent-Length: {size}\r\n"
                     f'Content-Disposition: attachment; filename="shbeeb-model-{ck.group(1)[:12]}.bin"\r\n'
                     f"X-Content-Type-Options: nosniff\r\nConnection: close\r\n\r\n".encode())
        if method == "GET":
            await send_file(writer, fpath)
        return
    if path in ("/explorer", "/search") or re.match(r"/(block|tx|address|round|api/address)/", path):
        ip = visitor_key(visitor_ip(data, writer.get_extra_info("peername")[0]))
        now = time.time()
        hits = [t for t in explorer_hits.get(ip, []) if now - t < 60]
        if len(hits) >= EXPLORER_PER_MIN:
            writer.write(respond("429 Too Many Requests", b"slow down\n", "text/plain"))
            return
        explorer_hits[ip] = hits + [now]
        if len(explorer_hits) > 5000:
            explorer_hits.clear()
        res = await render(explore, path, query)
        if res is None:
            out = respond("404 Not Found", b"not found\n", "text/plain")
        elif res[0] == "503":
            if path.startswith("/api/"):
                out = respond("503 Service Unavailable", b'{"error": "the node is busy, try again in a few seconds"}',
                              "application/json", "Access-Control-Allow-Origin: *\r\nRetry-After: 5\r\n")
            else:
                out = respond("503 Service Unavailable", res[1].encode(), extra="Retry-After: 5\r\n")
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
        PAGE_QUERY.set(query)
        out = respond("200 OK", (await render(PAGES[key][0])).encode(),
                      csp=AI_CSP if key == "/training" else RENT_CSP if key.startswith("/gpu-rental") else SCRIPT_CSP if key in SCRIPT_PAGES else None)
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
    elif path.startswith("/ai/") and path[4:] in AI_FILES:
        out = respond("200 OK", open(os.path.join(AI_DIR, path[4:]), "rb").read(), "text/javascript; charset=utf-8",
                      "Cache-Control: public, max-age=300\r\n")
    elif re.fullmatch(r"/models/[0-9a-f]{64}\.bin", path) and os.path.isfile(os.path.join(models_dir(), path[8:])):
        ent = next((e for e in model_archive().get("phases", {}).values() if e["sha256"] == path[8:72]), None)
        fpath = os.path.join(models_dir(), path[8:])
        size = os.path.getsize(fpath)
        name = archive_name(ent) if ent else path[8:]
        writer.write(f"HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\nContent-Length: {size}\r\n"
                     f'Content-Disposition: attachment; filename="{name}"\r\nCache-Control: public, max-age=31536000, immutable\r\n'
                     f"X-Content-Type-Options: nosniff\r\nConnection: close\r\n\r\n".encode())
        if method == "GET":
            await send_file(writer, fpath)
        return
    elif path == "/gpu-rental.js":
        out = respond("200 OK", RENT_JS, "text/javascript; charset=utf-8", "Cache-Control: no-cache\r\n")
    elif path.startswith("/rig/") and path[5:] in RIG_FILES:   # the rental rig's setup scripts and miner (files in rig/ beside this script)
        f = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rig", path[5:])
        out = (respond("200 OK", open(f, "rb").read(), RIG_FILES[path[5:]] + "; charset=utf-8", "Cache-Control: no-cache\r\n")
               if os.path.exists(f) else respond("404 Not Found", b"not found\n", "text/plain"))
    elif path == "/copy.js":
        out = respond("200 OK", COPY_JS, "text/javascript; charset=utf-8", "Cache-Control: no-cache\r\n")
    elif path in ("/api/supply", "/api/supply/circulating", "/api/supply/total", "/api/supply/max"):
        sup = await render(supply_info)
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
        # short cache: the same name gets replaced by a new build (links also carry ?v=, see dl_url)
        writer.write(f"HTTP/1.1 200 OK\r\nContent-Type: application/zip\r\nContent-Length: {size}\r\n"
                     f"Cache-Control: public, max-age=300\r\n"
                     f'Content-Disposition: attachment; filename="{path[11:]}"\r\nConnection: close\r\n\r\n'.encode())
        if method == "GET":
            await send_file(writer, fpath)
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
    if limited(wallet_hits, visitor_key(visitor_ip(data, writer.get_extra_info("peername")[0])), WALLET_PER_MIN):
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
            try:
                await serve_http(first, reader, writer)
            except (asyncio.TimeoutError, ConnectionError):
                raise
            except Exception:             # never hang up without an answer: Cloudflare shows that as "error 520"
                traceback.print_exc()
                writer.write(respond("503 Service Unavailable", b"The site hit a problem. Please try again in a moment.\n",
                                     "text/plain; charset=utf-8", "Retry-After: 5\r\n"))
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
    # Pages and APIs are rendered in threads; give them a pool of their own so a slow node call
    # (or the chain refresh) can never starve them. The default pool on a small box is only a few.
    import concurrent.futures
    asyncio.get_running_loop().set_default_executor(concurrent.futures.ThreadPoolExecutor(max_workers=32, thread_name_prefix="page"))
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
    ap.add_argument("--models", default=os.path.expanduser("~/shbeeb-models"), help="finished and current models, one file each")
    ap.add_argument("--checkpoints", help=argparse.SUPPRESS)   # old upload mirror; unused
    ap.add_argument("--tls-listen", help="also serve HTTPS here, e.g. 172.26.3.59:8443 (port 443 is redirected to it)")
    ap.add_argument("--tls-cert", help="certificate chain (PEM); HTTPS starts once this file exists")
    ap.add_argument("--tls-key", help="private key (PEM)")
    ap.add_argument("--tls-sites", help="folder with one <domain>/fullchain.pem + privkey.pem per HTTPS domain")
    ap.add_argument("--ai-upstream", default="127.0.0.1:8789", help="local web server for the Shbeeb AI site (sloanshbeeb.com)")
    ap.add_argument("--acme-dir", help="webroot for Let's Encrypt HTTP-01 tokens (certbot --webroot -w DIR)")
    ARGS = ap.parse_args()
    asyncio.run(main())
