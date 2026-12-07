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


def page():
    rows = ""
    for name, s in stats.items():
        rows += (f"<section><h2>{'Test network' if name == 'test' else 'Main network'}</h2><dl>"
                 f"<dt>Blocks</dt><dd>{s['height']:,}</dd>"
                 f"<dt>Last block</dt><dd>{ago(s['tip_time'])} ago</dd>"
                 f"<dt>Recent network speed</dt><dd>{s['guesses_per_s']:,.0f} guesses/s</dd>"
                 f"<dt>Difficulty</dt><dd>{s['difficulty']:.6g}</dd>"
                 f"<dt>This node's peers</dt><dd>{s['peers']}</dd></dl>"
                 f"<p class=hash>{html.escape(s['tip'])}</p></section>")
    if not rows:
        rows = "<section><p>The node is starting up.</p></section>"
    files = "".join(f'<li><a href="/downloads/{html.escape(f)}">{html.escape(f)}</a></li>' for f in downloads())
    return f"""<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>Shbeeb Chain seed node</title>
<meta http-equiv=refresh content=30><style>
body{{margin:0;font:16px/1.5 system-ui,sans-serif;background:#0b1017;color:#e8e6e1}}
main{{max-width:640px;margin:auto;padding:28px 20px}}h1{{color:#ebbb74;margin:0 0 4px}}
h2{{font-size:18px;margin:0 0 8px}}section{{background:#131a24;border-radius:14px;padding:16px 18px;margin:18px 0}}
dl{{display:grid;grid-template-columns:auto 1fr;gap:4px 16px;margin:0}}dt{{color:#9aa3ad}}dd{{margin:0;font-weight:600}}
.hash{{font:12px ui-monospace,monospace;color:#6f7a86;word-break:break-all;margin:10px 0 0}}
a{{color:#ebbb74}}code{{background:#1d2633;padding:2px 6px;border-radius:6px}}p{{margin:6px 0}}
</style></head><body><main><h1>Shbeeb Chain</h1>
<p>Bitcoin-style coin mined on GPUs with ShbeebHash, matrix-multiply proof of work.</p>
<p>This is a seed node: an ordinary node that new nodes contact first to find the rest of the network.</p>
{rows}
<section><h2>Join</h2><p>Download the installer for your computer, unzip it and run the installer inside. It starts a
node, makes a wallet and prints the command to mine on your GPU (NVIDIA, AMD, Intel or Apple).</p>
<ul>{files or "<li>Downloads coming soon.</li>"}</ul>
<p>New nodes find this seed by themselves. To add it manually: <code>addnode=3.144.30.100:80</code></p></section>
</main></body></html>"""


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
