#!/usr/bin/env python3
"""Mines a Shbeeb genesis block nonce with ShbeebHash.
Usage: mine_genesis_shbeebhash.py <merkle root hex as shown> <nTime> <nBits hex> [version]
Prints nonce, block ID (SHA256d) and pow hash."""
import os, struct, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import shbeebhash as sh

merkle = bytes.fromhex(sys.argv[1])[::-1]
ntime, bits = int(sys.argv[2]), int(sys.argv[3], 16)
version = int(sys.argv[4]) if len(sys.argv) > 4 else 1
prefix = struct.pack("<i", version) + b"\x00" * 32 + merkle + struct.pack("<II", ntime, bits)
nonce = 0
while True:
    hdr = prefix + struct.pack("<I", nonce)
    h = sh.pow_hash(hdr)
    if sh.meets_target(h, bits):
        break
    nonce += 1
print(f"nonce={nonce}")
print(f"hash={sh.sha256d(hdr)[::-1].hex()}")
print(f"powhash={h[::-1].hex()}")
