#!/usr/bin/env python3
"""Balance lookups read the node's address index, not the whole UTXO set, and give the same answers; and the site passes on
the visitor's real address.

  address_lookup_test.py [--bin DIR] [--root CHECKOUT]     a private regtest chain, about a minute; Python 3.12+
"""
import argparse
import base64
import importlib.util
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from decimal import Decimal

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
PORT = 29862
failed = []


def check(name, f):
    try:
        f()
        print("ok  ", name, flush=True)
    except Exception as e:
        failed.append(name)
        print("FAIL", name, "-", type(e).__name__, str(e)[:160], flush=True)


def load(path, name):
    sys.path.insert(0, os.path.dirname(path))
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class Node:
    def __init__(self, bindir, d, *extra):
        self.d = d
        self.p = subprocess.Popen([f"{bindir}/shbeebd", f"-datadir={d}", "-regtest", f"-rpcport={PORT}", "-port=29863", "-listen=0",
                                   "-fallbackfee=0.0001", *extra], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(150):
            try:
                self("getblockcount")
                return
            except Exception:
                time.sleep(0.2)
        raise RuntimeError("node did not start")

    def __call__(self, method, *params):
        cookie = open(os.path.join(self.d, "regtest", ".cookie")).read().strip()
        req = urllib.request.Request(f"http://127.0.0.1:{PORT}/", json.dumps({"jsonrpc": "1.0", "id": 0, "method": method,
                                     "params": list(params)}, default=float).encode(),
                                     {"Authorization": "Basic " + base64.b64encode(cookie.encode()).decode()})
        try:
            r = json.loads(urllib.request.urlopen(req, timeout=60).read(), parse_float=Decimal)
        except urllib.error.HTTPError as e:
            r = json.loads(e.read(), parse_float=Decimal)
        if r.get("error"):
            raise RuntimeError(f"{method}: {r['error']['message']}")
        return r["result"]

    def stop(self):
        self("stop")
        self.p.wait(timeout=60)


def rows(res):
    return sorted((u["txid"], u["vout"], u["scriptPubKey"], u["amount"], u["coinbase"], u["height"]) for u in res["unspents"])


def same(n, addrs):
    a, b = n("getaddressunspent", addrs), n("scantxoutset", "start", [f"addr({x})" for x in addrs])
    assert rows(a) == rows(b), f"{len(a['unspents'])} != {len(b['unspents'])} outputs"
    assert (a["height"], a["bestblock"], a["total_amount"]) == (b["height"], b["bestblock"], b["total_amount"])
    return len(a["unspents"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bin", default=f"{ROOT}/build/bin")
    ap.add_argument("--root", default=ROOT)
    a = ap.parse_args()
    seed = f"{a.root}/contrib/shbeeb/seed"
    w, front = load(f"{seed}/wallet_api.py", "wallet_api"), load(f"{seed}/shbeeb-front.py", "front")
    d = tempfile.mkdtemp(prefix="shbeeb-lookup-")
    n = Node(a.bin, d, "-addressindex", "-txindex")
    try:
        n("createwallet", "w")
        addrs = [n("getnewaddress", "", t) for t in ("legacy", "p2sh-segwit", "bech32", "bech32m") for _ in range(4)]
        for x in addrs:
            n("generatetoaddress", 2, x)
        n("generatetoaddress", 101, addrs[0])
        rng = random.Random(5)
        for _ in range(12):      # payments between them, several to one address at once, and back to the sender
            n("sendmany", "", {x: round(rng.uniform(0.01, 2), 4) for x in rng.sample(addrs, 5)})
            n("generatetoaddress", 1, rng.choice(addrs))
        me = n("listunspent", 1, 9999, [addrs[0]])[0]
        n("send", {addrs[0]: float(me["amount"]) / 2}, None, "unset", 2, {"inputs": [{"txid": me["txid"], "vout": me["vout"]}],
          "add_inputs": False, "change_address": addrs[0]})
        n("generatetoaddress", 1, addrs[1])

        def answers():
            for x in addrs:
                same(n, [x])
            assert same(n, addrs) > 100
        check("the index gives the same coins as the full scan", answers)

        def reorg():
            old = n("getblockhash", n("getblockcount") - 3)
            n("invalidateblock", old)
            same(n, addrs)
            n("reconsiderblock", old)
            same(n, addrs)
        check("also after blocks are undone and come back", reorg)

        calls = []
        def rpc(method, *p):
            calls.append(method)
            try:
                return n(method, *p)
            except RuntimeError as e:
                raise w.RpcError(str(e))
        api = w.Api(rpc)

        def wallet():
            calls.clear()
            got = api.utxos(addrs[:3])
            assert "scantxoutset" not in calls, "read the whole UTXO set for three addresses"
            want = n("scantxoutset", "start", [f"addr({x})" for x in addrs[:3]])
            assert {(u["txid"], u["vout"]) for u in got["utxos"] if u["height"]} == {(u["txid"], u["vout"]) for u in want["unspents"]}
        check("the wallet API uses the index", wallet)

        def at_once():
            errors, slow = [], []
            def one(x):
                t = time.time()
                try:
                    api.utxos([x])
                except Exception as e:
                    errors.append(str(e))
                slow.append(time.time() - t)
            ts = [threading.Thread(target=one, args=(x,)) for x in addrs]
            [t.start() for t in ts]
            [t.join() for t in ts]
            assert not errors, errors[0]
            assert "scantxoutset" not in calls, "lookups still wait for one another"
        check("many lookups at the same time", at_once)

        def explorer():
            front.main_rpc = rpc
            front._wallet_api = api
            calls.clear()
            assert front.address_scan(addrs[2])["unspents"]
            assert "scantxoutset" not in calls, "the explorer read the whole UTXO set"
        check("the explorer uses the index", explorer)

        def address_page():
            body = front.page_address(addrs[2])
            coin = front.address_scan(addrs[2])["unspents"][0]
            assert f'/tx/{coin["txid"]}?b={n("getblockhash", coin["height"])}' in str(body), "no link to the coin's transaction"
        check("the address page shows the coins of an address", address_page)

        def fallback():
            def old_node(method, *p):
                if method == "getaddressunspent":
                    raise w.RpcError("getaddressunspent: Method not found")
                return rpc(method, *p)
            assert len(w.Api(old_node).utxos(addrs[:3])["utxos"]) == len(api.utxos(addrs[:3])["utxos"])
        check("a node without the lookup still answers", fallback)

        n.stop()
        n = Node(a.bin, d, "-addressindex")
        check("the same without -txindex", lambda: same(n, addrs))
        n.stop()
        n = Node(a.bin, d)
        check("no index: the wallet API falls back to the scan", lambda: len(w.Api(rpc).utxos(addrs[:3])["utxos"]) or 1 / 0)
    finally:
        n.p.kill()
        n.p.wait()
        shutil.rmtree(d, ignore_errors=True)

    def visitor():
        def sent(peer, *headers):
            data = b"\r\n".join([b"POST /api/b/deposit/x HTTP/1.1", b"Host: shbeebcoin.com", *headers]) + b"\r\n\r\nbody\r\n\r\nX-Forwarded-For: 8.8.8.8"
            out = front.with_visitor(data, peer)
            head, _, body = out.partition(b"\r\n\r\n")
            assert body == b"body\r\n\r\nX-Forwarded-For: 8.8.8.8" and out.startswith(b"POST /api/b/deposit/x HTTP/1.1\r\n") and b"Host: shbeebcoin.com" in head
            lines = [h.split(b":", 1) for h in head.split(b"\r\n")[1:]]
            who = [v.strip().decode() for k, v in lines if k.lower() == b"x-forwarded-for"]
            assert not [k for k, _ in lines if k.lower() in (b"cf-connecting-ip", b"x-real-ip", b"forwarded", b"true-client-ip")]
            assert len(who) == 1, who
            return who[0]
        assert sent("5.5.5.5", b"X-Forwarded-For: 1.1.1.1") == "5.5.5.5", "a visitor chose their own address"
        assert sent("5.5.5.5", b"CF-Connecting-IP: 1.1.1.1", b"x-real-ip: 2.2.2.2", b"Forwarded: for=3.3.3.3") == "5.5.5.5"
        assert sent("172.68.1.1", b"CF-Connecting-IP: 9.9.9.9", b"X-FORWARDED-FOR: 1.1.1.1") == "9.9.9.9"
        assert sent("172.68.1.1", b"CF-Connecting-IP: 2001:db8::1") == "2001:db8::", "an IPv6 customer counts as one /64"
        assert sent("172.68.1.1", b"CF-Connecting-IP: 99999") == "172.68.1.1"
    check("the bridge and the escrow are told the real visitor", visitor)
    sys.exit(bool(failed))


if __name__ == "__main__":
    main()
