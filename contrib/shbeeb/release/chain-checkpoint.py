#!/usr/bin/env python3
"""The main network's minimum chain work and known good block (src/kernel/chainparams.cpp), refreshed for every release.

  chain-checkpoint.py --write    take them from this computer's node, 500 blocks below its tip (the source must be changed
                                 before the release is tagged)
  chain-checkpoint.py --check    exit 1 unless they are in the node's chain and at most --max-age blocks old

A new node uses them to refuse made-up chains with less work than the real one, and to skip old signatures only in the
chain that holds the known good block. The node is only read. Compare the block with a second node before releasing:
--second runs the same check through another command (for example "ssh box shbeeb-cli").
"""
import argparse
import json
import os
import re
import shlex
import subprocess
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
GENESIS = "994dc3afc0041c0994c6c221995c4c9db245b2053a683b2de7261d45d248a104"
DEPTH = 500                                 # far below any reorganisation, and past a round and its disputes
PATTERN = re.compile(r'(consensus\.nMinimumChainWork = uint256\{")([0-9a-f]{64})("\};\n\s*consensus\.defaultAssumeValid = uint256\{")'
                     r'([0-9a-f]{64})("\}; // )(\d+)')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--cli", default=os.path.expanduser("~/shbeeb-node/bin/shbeeb-cli"), help="command that asks the node")
    ap.add_argument("--second", help="command that asks another node")
    ap.add_argument("--max-age", type=int, default=5000, help="blocks (720 is about a day)")
    ap.add_argument("--source", default=f"{ROOT}/src/kernel/chainparams.cpp")
    a = ap.parse_args()

    def ask(cli, *args):
        r = subprocess.run([*shlex.split(cli), *map(str, args)], capture_output=True, text=True)
        if r.returncode:
            sys.exit(f"{cli} {args[0]}: {r.stderr.strip()}")
        out = r.stdout.strip()
        return json.loads(out) if out[:1] in "{[" else out

    nodes = [a.cli] + ([a.second] if a.second else [])
    for cli in nodes:
        if ask(cli, "getblockhash", 0) != GENESIS:
            sys.exit(f"{cli} is not on the Shbeeb main network")
    tip = int(ask(a.cli, "getblockcount"))
    if ask(a.cli, "getblockchaininfo")["initialblockdownload"]:
        sys.exit("the node is still catching up")
    source = open(a.source, encoding="utf8").read()
    if len(PATTERN.findall(source)) != 1:
        sys.exit("can't find the two values in the source")

    if a.write:
        height = tip - DEPTH
        block = ask(a.cli, "getblockheader", ask(a.cli, "getblockhash", height))
        source = PATTERN.sub(lambda m: m[1] + block["chainwork"] + m[3] + block["hash"] + m[5] + str(height), source)
        open(a.source, "w", encoding="utf8").write(source)
        print(f"wrote block {height} {block['hash']}, work {block['chainwork'].lstrip('0')}")

    _, work, _, known, _, height = PATTERN.search(source).groups()
    for cli in nodes:
        block = ask(cli, "getblockheader", known)
        if block["confirmations"] < DEPTH // 2 or block["height"] != int(height) or block["chainwork"] != work:
            sys.exit(f"{cli}: block {height} {known} is not in its chain with that work")
    if tip - int(height) > a.max_age:
        sys.exit(f"the known good block is {tip - int(height)} blocks old (at most {a.max_age}): run chain-checkpoint.py --write, "
                 "build and test again, then tag")
    print(f"ok: block {height} is {tip - int(height)} blocks deep in {len(nodes)} node(s)")


if __name__ == "__main__":
    main()
