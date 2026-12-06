#!/usr/bin/env python3
"""Mines a genesis block the same way Bitcoin Core's CreateGenesisBlock() builds it.

Usage: mine_genesis.py "<timestamp message>" <output script hex> <nTime> <nBits hex> <reward in coins>
Prints nonce, block hash and merkle root to paste into src/kernel/chainparams.cpp.
Self-checks against Bitcoin's own genesis block first.
"""
import hashlib
import struct
import sys


def dsha(b: bytes) -> bytes:
    return hashlib.sha256(hashlib.sha256(b).digest()).digest()


def varint(n: int) -> bytes:
    if n < 0xfd:
        return bytes([n])
    if n <= 0xffff:
        return b"\xfd" + struct.pack("<H", n)
    return b"\xfe" + struct.pack("<I", n)


def push(data: bytes) -> bytes:
    if len(data) < 0x4c:
        return bytes([len(data)]) + data
    if len(data) <= 0xff:
        return b"\x4c" + bytes([len(data)]) + data
    return b"\x4d" + struct.pack("<H", len(data)) + data


def coinbase(msg: str, out_script: bytes, reward_sats: int) -> bytes:
    # CScript() << 486604799 << CScriptNum(4) << timestamp
    script_sig = push(bytes.fromhex("ffff001d")) + push(b"\x04") + push(msg.encode())
    return (struct.pack("<i", 1) + varint(1) + b"\x00" * 32 + struct.pack("<I", 0xffffffff)
            + varint(len(script_sig)) + script_sig + struct.pack("<I", 0xffffffff)
            + varint(1) + struct.pack("<q", reward_sats) + varint(len(out_script)) + out_script
            + struct.pack("<I", 0))


def target(bits: int) -> int:
    return (bits & 0xffffff) << (8 * ((bits >> 24) - 3))


def header(merkle: bytes, ntime: int, bits: int, nonce: int) -> bytes:
    return struct.pack("<i", 1) + b"\x00" * 32 + merkle + struct.pack("<III", ntime, bits, nonce)


def mine(msg: str, out_script: bytes, ntime: int, bits: int, reward_sats: int, nonce: int = 0):
    merkle = dsha(coinbase(msg, out_script, reward_sats))
    t = target(bits)
    prefix = struct.pack("<i", 1) + b"\x00" * 32 + merkle + struct.pack("<II", ntime, bits)
    while True:
        h = dsha(prefix + struct.pack("<I", nonce))
        if int.from_bytes(h, "little") <= t:
            return nonce, h[::-1].hex(), merkle[::-1].hex()
        nonce += 1


# Self-check with Bitcoin's genesis block.
satoshi_script = bytes.fromhex("41" + "04678afdb0fe5548271967f1a67130b7105cd6a828e03909a67962e0ea1f61deb649f6bc3f4cef38c4f35504e51ec112de5c384df7ba0b8d578a4c702b6bf11d5f" + "ac")
n, h, m = mine("The Times 03/Jan/2009 Chancellor on brink of second bailout for banks", satoshi_script, 1231006505, 0x1d00ffff, 50 * 10**8, nonce=2083236893)
assert h == "000000000019d6689c085ae165831e934ff763ae46a2a6c172b3f1b60a8ce26f", h
assert m == "4a5e1e4baab89f3a32518a88c31bc87f618f76673e2cc77ab2127b7afdeda33b", m

if __name__ == "__main__":
    msg, script_hex, ntime, bits, reward = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4], 16), float(sys.argv[5])
    n, h, m = mine(msg, bytes.fromhex(script_hex), ntime, bits, int(round(reward * 10**8)))
    print(f"nonce={n}\nhash={h}\nmerkle={m}")
