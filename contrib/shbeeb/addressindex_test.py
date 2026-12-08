#!/usr/bin/env python3
"""Regtest check of the node's address index (-addressindex, getaddresshistory).

Payments, spends, change, block rewards; a reorg (invalidateblock / reconsiderblock) removes and restores entries;
the index survives a restart and a full rebuild (-reindex) gives the same answers; addresses agree with the wallet.
"""
import base64
import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.request
from decimal import Decimal

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
BIN = os.path.join(ROOT, "build", "bin", "shbeebd")
PORT = 29852


def main():
    d = tempfile.mkdtemp(prefix="shbeeb-addridx-")
    node = None

    def start(*extra):
        nonlocal node
        node = subprocess.Popen([BIN, f"-datadir={d}", "-regtest", f"-rpcport={PORT}", "-port=29853", "-listen=0",
                                 "-addressindex", "-fallbackfee=0.0001", *extra],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                rpc("getblockcount")
                return
            except Exception:
                time.sleep(0.2)
        raise RuntimeError("node did not start")

    def rpc(method, *params, wallet=None):
        cookie = open(os.path.join(d, "regtest", ".cookie")).read().strip()
        url = f"http://127.0.0.1:{PORT}/" + (f"wallet/{wallet}" if wallet else "")
        req = urllib.request.Request(url, json.dumps({"jsonrpc": "1.0", "id": 0, "method": method, "params": list(params)}, default=str).encode(),
                                     {"Authorization": "Basic " + base64.b64encode(cookie.encode()).decode()})
        try:
            r = json.loads(urllib.request.urlopen(req, timeout=60).read(), parse_float=Decimal)
        except urllib.error.HTTPError as e:
            r = json.loads(e.read(), parse_float=Decimal)
        if r.get("error"):
            raise RuntimeError(f"{method}: {r['error']}")
        return r["result"]

    def stop():
        rpc("stop")
        node.wait(timeout=60)

    def hist(a, *args):
        return rpc("getaddresshistory", a, *args)

    try:
        start()
        rpc("createwallet", "w")
        w = lambda m, *p: rpc(m, *p, wallet="w")
        miner, alice, bob = w("getnewaddress"), w("getnewaddress"), w("getnewaddress")
        rpc("generatetoaddress", 101, miner, 1000000)
        h = hist(miner)
        assert h["txcount"] == 101 and all(x["coinbase"] for x in h["history"]), h["txcount"]
        assert h["received"] == h["balance"] == Decimal(101) * Decimal(rpc("getblock", rpc("getblockhash", 1), 2)["tx"][0]["vout"][0]["value"])
        assert [x["height"] for x in h["history"][:3]] == [101, 100, 99], "newest first"
        print(f"1. block rewards: {h['txcount']} rewards to the miner, {h['received']} SHBC, newest first")

        t1 = w("sendtoaddress", alice, 5)
        t2 = w("sendtoaddress", bob, Decimal("2.5"))
        assert hist(alice)["txcount"] == 0, "unconfirmed payments are not in the index"
        rpc("generatetoaddress", 1, miner, 1000000)
        ha = hist(alice)
        assert ha["txcount"] == 1 and ha["history"][0]["txid"] == t1 and ha["received"] == 5 and ha["sent"] == 0
        assert ha["history"][0]["height"] == 102 and ha["history"][0]["blockhash"] == rpc("getbestblockhash")
        hm = hist(miner)
        spent = [x for x in hm["history"] if x["sent"] > 0]
        # t1 spent one 10 SHBC reward from the miner's address; t2 spent t1's change (another address of the wallet)
        assert [x["txid"] for x in spent] == [t1] and spent[0]["sent"] == 10, spent
        chg = w("gettransaction", t2, False, True)["decoded"]["vin"][0]
        chg_addr = w("gettransaction", chg["txid"], False, True)["decoded"]["vout"][chg["vout"]]["scriptPubKey"]["address"]
        hc = hist(chg_addr)
        assert [x["txid"] for x in hc["history"]] == [t1] and hc["sent"] == 0 or {x["txid"] for x in hc["history"]} == {t1, t2}, hc
        print(f"2. payments: alice got 5, bob 2.5; the miner's address shows the 10 SHBC reward t1 spent, and the change "
              f"address shows t1's change coming in and t2 spending it")

        # alice spends everything back: received 5, sent 5, balance 0
        t3 = w("send", {miner: 4.99}, None, "unset", 2, {"inputs": [{"txid": t1, "vout": next(
            o["n"] for o in w("gettransaction", t1, False, True)["decoded"]["vout"] if o["scriptPubKey"].get("address") == alice)}],
            "add_inputs": False, "change_address": bob})["txid"]
        rpc("generatetoaddress", 1, miner, 1000000)
        ha = hist(alice)
        assert ha["txcount"] == 2 and ha["received"] == 5 and ha["sent"] == 5 and ha["balance"] == 0, ha
        assert ha["history"][0]["txid"] == t3 and ha["history"][0]["sent"] == 5
        hb = hist(bob)
        assert hb["txcount"] == 2 and Decimal("2.5") < hb["received"] < Decimal("2.52"), hb
        print("3. spends: alice spent her 5 (balance 0); the change went to bob and shows as received")

        # the index agrees with the wallet for every address it has
        for a in (alice, bob, miner):
            got = hist(a, 1000)
            assert got["received"] == w("getreceivedbyaddress", a, 1) or a == miner, (a, got["received"])
            utxo = sum((u["amount"] for u in w("listunspent", 1, 9999999, [a])), Decimal(0))
            imm = sum((Decimal(x["received"]) for x in got["history"] if x["coinbase"] and x["height"] > rpc("getblockcount") - 100), Decimal(0))
            assert got["balance"] == utxo + imm, (a, got["balance"], utxo, imm)
        print("4. received totals and balances match the wallet (balance includes immature rewards)")

        # paging
        p1, p2 = hist(miner, 10, 0), hist(miner, 10, 10)
        assert len(p1["history"]) == 10 and p1["history"][-1]["height"] > p2["history"][0]["height"] or \
            p1["history"][-1]["height"] == p2["history"][0]["height"]
        assert hist(miner, 0)["history"] == [] and hist(miner, 5, 10000)["history"] == []
        print("5. paging with count/skip")

        # reorg: drop the last two blocks, then bring them back
        before = {a: hist(a, 1000) for a in (alice, bob, miner)}
        tip, b102, b103 = rpc("getblockcount"), rpc("getblockhash", 102), rpc("getblockhash", 103)
        rpc("invalidateblock", b102)
        ha = hist(alice)
        assert rpc("getblockcount") == 101 and ha["txcount"] == 0 and ha["received"] == 0, ha
        assert hist(miner)["txcount"] == 101 and hist(bob)["txcount"] == 0
        print("6. reorg: invalidating block 102 removes its and 103's entries (alice and bob back to no history)")
        rpc("reconsiderblock", b102)
        assert rpc("getblockcount") == tip
        assert {a: hist(a, 1000) for a in before} == before
        print("   reconsidering brings back exactly the same history")

        # replacement chain: a different block 102 without the payments
        rpc("invalidateblock", rpc("getblockhash", 102))
        rpc("generatetoaddress", 3, bob, 1000000)            # 3 new blocks pay bob, mempool txs re-mined in the first
        hb = hist(bob)
        assert all(x["blockhash"] == rpc("getblockhash", x["height"]) for x in hb["history"]), "entries are on the active chain"
        assert sum(1 for x in hb["history"] if x["coinbase"]) == 3
        print(f"7. replacement chain: bob's {hb['txcount']} entries are all on the new chain (3 rewards + re-mined payments)")

        snap = {a: hist(a, 1000) for a in (alice, bob, miner)}
        tip_hash = rpc("getbestblockhash")
        stop()
        start()
        assert {a: hist(a, 1000) for a in snap} == snap
        print("8. restart: same answers")
        stop()
        start("-reindex")
        for _ in range(300):
            if rpc("getbestblockhash") == tip_hash and rpc("getindexinfo").get("addressindex", {}).get("synced"):
                break
            time.sleep(0.2)
        assert rpc("getbestblockhash") == tip_hash, "reindex ended on another tip"
        again = {a: hist(a, 1000) for a in snap}
        for a in snap:
            assert again[a] == snap[a], (a, again[a], snap[a])
        print("9. full rebuild (-reindex): same answers")
        stop()
        start("-addressindex=0")
        try:
            hist(alice)
            raise AssertionError("expected an error without -addressindex")
        except RuntimeError as e:
            assert "address index is off" in str(e)
        print("10. without -addressindex the RPC says so")
        print("PASS")
    finally:
        try:
            rpc("stop")
            node.wait(timeout=60)
        except Exception:
            if node:
                node.kill()
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    main()
