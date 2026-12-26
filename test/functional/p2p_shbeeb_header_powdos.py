#!/usr/bin/env python3
# Copyright (c) 2026 The Shbeeb Chain developers
# Distributed under the MIT software license, see the accompanying
# file COPYING or http://www.opensource.org/licenses/mit-license.php.
"""Shbeeb anti-DoS: per-peer budget on the expensive ShbeebHash PoW check for
low-work header messages (net_processing ProcessHeadersMessage).

ShbeebHash is a matrix multiply per header, unlike Bitcoin's cheap SHA256d. A peer
could grind a batch of minimum-difficulty headers once and replay it to burn our CPU,
because CheckHeadersPoW runs on every headers message before the low-work anti-DoS
gate. We meter that with a per-peer token bucket, applied to messages whose claimed
work (computed cheaply from nBits) is below our anti-DoS threshold — regardless of
whether the headers connect to our block index.

Crucially the headers used here CONNECT to the regtest genesis block: an earlier
version of the fix metered only *non-connecting* messages, so an attacker bypassed it
by pointing hashPrevBlock at a known hash (e.g. genesis). This test pins that hole: a
flood of low-work headers that connect to genesis must still be metered.

The node runs with a nonzero -minimumchainwork so the anti-DoS threshold is above the
trivial work of these regtest headers (on a fresh regtest chain it would otherwise be
~0, and nothing would be sub-threshold), and a tiny -headerpowbudget so a couple of
messages exhaust it.

Also covered: starting a headers sync must not switch the metering off (neither for the
sync itself nor for other headers sent during it), everything that is free to check is
checked before any proof of work, a header claiming a lot of work is hashed first, and an
honest fresh node still syncs a chain of several headers messages.
"""
from io import BytesIO
import os
import sys
import time

from test_framework.messages import CBlock, CBlockHeader, from_hex, msg_block, msg_headers
from test_framework.p2p import P2PInterface
from test_framework.test_framework import BitcoinTestFramework
from test_framework.util import assert_equal

# Valid regtest (nBits=0x207fffff) 80-byte headers whose hashPrevBlock is the regtest
# genesis hash, so they CONNECT to our block index but carry trivial work. Precomputed
# with contrib/shbeeb/shbeebhash.py (the PoW reference spec).
GENESIS_CONNECTING_HEADERS_HEX = [
    "000000208d13f73fe1bbd8ae4bf1574b1299fe7f62087937f03eba3feb720667aa37b915b0f1c3222d1c8b9786c802e26ff86bb265a4bdafeaa49dff445312ad65f3859448a6146bffff7f2001000000",
    "000000208d13f73fe1bbd8ae4bf1574b1299fe7f62087937f03eba3feb720667aa37b915122e2639df858756a36106f68464f892a92e56f81dec8d9dacb3d96ffdf12c7948a6146bffff7f2000000000",
    "000000208d13f73fe1bbd8ae4bf1574b1299fe7f62087937f03eba3feb720667aa37b915c21dc7c4949c2f3aed8a22f8729d348c49c865bad1691123f23a0d154ea742bf48a6146bffff7f2002000000",
    "000000208d13f73fe1bbd8ae4bf1574b1299fe7f62087937f03eba3feb720667aa37b915983ee29a2fe0d04914281aa2592e783c73415fe66b602ed1d047280beaaf210448a6146bffff7f2000000000",
    "000000208d13f73fe1bbd8ae4bf1574b1299fe7f62087937f03eba3feb720667aa37b915a509c9f2c191f1a4d83d2a2a0c5721146d796ef2e20960cd9f5af44c686a154448a6146bffff7f2001000000",
]


sys.path.append(os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "..", "contrib", "shbeeb"))
import shbeebhash  # noqa: E402

EASY = 0x207fffff
OVER = "over anti-DoS PoW budget"


def mine_headers(prev, first_time, n, mined=True):
    """n linked regtest headers after block hash `prev`, a second apart; mined=False: with useless proof of work."""
    out = []
    for i in range(n):
        h = CBlockHeader()
        h.nVersion, h.hashPrevBlock, h.hashMerkleRoot, h.nTime, h.nBits, h.nNonce = 0x20000000, prev, i + 1, first_time + i, EASY, 0
        while (int.from_bytes(shbeebhash.pow_hash(h.serialize()), "little") <= 0x7fffff << 232) != mined:
            h.nNonce += 1
        out.append(h)
        prev = h.hash_int
    return out


def make_header(hex_str):
    h = CBlockHeader()
    h.deserialize(BytesIO(bytes.fromhex(hex_str)))
    return h


class ShbeebHeaderPowDoSTest(BitcoinTestFramework):
    def set_test_params(self):
        self.setup_clean_chain = True
        self.num_nodes = 2
        # Nonzero minimum chain work -> anti-DoS threshold above these headers' work.
        # Tiny budget so a couple of low-work messages exhaust it.
        self.extra_args = [[
            "-minimumchainwork=0000000000000000000000000000000000000000000000000000000000100000",
            "-headerpowbudget=2",
            "-debug=net",
        ], []]

    def setup_network(self):
        self.setup_nodes()                      # not connected: node 0 must not learn node 1's chain

    def run_test(self):
        node = self.nodes[0]
        headers = [make_header(h) for h in GENESIS_CONNECTING_HEADERS_HEX]

        # (1) The embedded headers are valid PoW for the node (getpowhash runs the C++
        # ShbeebHash, proving the Python reference that mined them matches the node), and
        # they really do connect to our chain (hashPrevBlock == genesis) — i.e. the old
        # connectivity-based gate would have skipped them.
        bits = 0x207fffff
        target = (bits & 0x007fffff) << (8 * ((bits >> 24) - 3))
        genesis = int(node.getblockhash(0), 16)
        for h in headers:
            powhash = int(node.getpowhash(h.serialize().hex()), 16)
            assert powhash <= target, "embedded header is not valid regtest PoW"
            assert_equal(h.hashPrevBlock, genesis)

        peer1 = node.add_p2p_connection(P2PInterface())

        # (2) The first `budget` (=2) low-work messages are within budget: processed and
        # NOT flagged by the anti-DoS throttle, even though they connect to genesis.
        for i in range(2):
            with node.assert_debug_log(expected_msgs=[], unexpected_msgs=["anti-DoS PoW budget"]):
                peer1.send_and_ping(msg_headers([headers[i]]))

        # (3) The next low-work message is over budget: dropped early (the expensive PoW
        # check is skipped) and the peer is penalised (disconnected). This is the case
        # the connectivity-only gate missed.
        with node.assert_debug_log(expected_msgs=["over anti-DoS PoW budget"], timeout=10):
            peer1.send_without_ping(msg_headers([headers[2]]))
            peer1.wait_for_disconnect()

        # (4) The budget is per-peer: a brand-new peer sending the same low-work header
        # is NOT throttled.
        peer2 = node.add_p2p_connection(P2PInterface())
        with node.assert_debug_log(expected_msgs=[], unexpected_msgs=["anti-DoS PoW budget"]):
            peer2.send_and_ping(msg_headers([headers[2]]))

        # (5) ... but reconnecting again and again is no way around it: everybody in one network group shares four budgets.
        # Used so far: 2 + 1 of 8.
        for i in range(5):
            peer = node.add_p2p_connection(P2PInterface())
            with node.assert_debug_log(expected_msgs=[], unexpected_msgs=["anti-DoS PoW budget"]):
                peer.send_and_ping(msg_headers([headers[i]]))
        peer = node.add_p2p_connection(P2PInterface())
        with node.assert_debug_log(expected_msgs=["its network group is over the anti-DoS PoW budget"], timeout=10):
            peer.send_and_ping(msg_headers([headers[3]]))
        assert peer.is_connected, "a peer was punished for what others in its group did"

        # The node is healthy throughout and stored nothing from these low-work headers.
        assert_equal(node.getblockcount(), 0)

        self.test_junk_costs_its_neighbours_nothing()
        self.test_cheap_checks_first()
        self.test_metered_while_syncing()
        self.test_honest_sync()
        self.test_block_sent_again()

    def test_junk_costs_its_neighbours_nothing(self):
        self.log.info("Headers with useless proof of work don't use up the allowance of others in the same network group")
        node = self.nodes[0]
        self.restart_node(0, ["-minimumchainwork=0x100000", "-headerpowbudget=100", "-debug=net"])
        genesis, now = int(node.getblockhash(0), 16), int(time.time())
        junk = mine_headers(genesis, now - 1000, 100, mined=False)
        for _ in range(6):                          # 600 headers; the group has 400
            peer = node.add_p2p_connection(P2PInterface())
            peer.send_without_ping(msg_headers(junk))
            peer.wait_for_disconnect()
        peer = node.add_p2p_connection(P2PInterface())
        with node.assert_debug_log(expected_msgs=[], unexpected_msgs=["anti-DoS PoW budget"]):
            peer.send_and_ping(msg_headers(mine_headers(genesis, now - 1000, 50)))
        assert peer.is_connected

    def test_cheap_checks_first(self):
        self.log.info("What is free to check is checked before proof of work")
        node = self.nodes[0]
        self.restart_node(0, ["-minimumchainwork=0x100000", "-headerpowbudget=100", "-debug=net"])
        genesis, now = int(node.getblockhash(0), 16), int(time.time())
        bad = mine_headers(genesis, now - 1000, 2, mined=False)

        # Not connected to each other, and useless proof of work: refused for the first, which costs nothing.
        peer = node.add_p2p_connection(P2PInterface())
        with node.assert_debug_log(expected_msgs=["non-continuous headers sequence"], unexpected_msgs=["header with invalid proof of work"], timeout=10):
            peer.send_without_ping(msg_headers([bad[1], bad[0]]))
            peer.wait_for_disconnect()

        # Dated too far ahead: dropped unhashed, and the peer isn't punished (its clock may just be wrong).
        peer = node.add_p2p_connection(P2PInterface())
        late = mine_headers(genesis, now + 3 * 3600, 1, mined=False)
        with node.assert_debug_log(expected_msgs=["dated too far ahead"], unexpected_msgs=["header with invalid proof of work"], timeout=10):
            peer.send_and_ping(msg_headers(late))
        assert peer.is_connected

        # A difficulty no block may have.
        late[0].nTime, late[0].nBits = now, 0x217fffff
        with node.assert_debug_log(expected_msgs=["header with invalid proof of work"], timeout=10):
            peer.send_without_ping(msg_headers(late))
            peer.wait_for_disconnect()

    def test_metered_while_syncing(self):
        node, miner = self.nodes
        genesis_hash = node.getblockhash(0)
        genesis_time = node.getblockheader(genesis_hash)["time"]
        # An honest chain, mined on the other node; its clock starts at the genesis block.
        self.restart_node(1, [f"-mocktime={genesis_time + 60}"])
        for _ in range(60):
            self.generate(miner, 100, sync_fun=self.no_op)
            miner.setmocktime(miner.getblockheader(miner.getbestblockhash())["time"] + 1)
        chain, h = [], miner.getblockhash(1)
        while h:
            chain.append(make_header(miner.getblockheader(h, False)))
            h = miner.getblockheader(h).get("nextblockhash")
        assert_equal(len(chain), 6000)
        assert chain[-1].nTime < genesis_time + 3600 * 3

        # The chain can only be an hour (30 blocks) old, so a sync is allowed 2,000 + 3 * 30 headers in all.
        self.restart_node(0, ["-minimumchainwork=0x100000", "-headerpowbudget=2000", "-debug=net", f"-mocktime={genesis_time + 3600}"])
        self.log.info("A long low-work headers sync is metered")
        peer = node.add_p2p_connection(P2PInterface())
        with node.assert_debug_log(expected_msgs=["Initial headers sync started"], unexpected_msgs=[OVER]):
            peer.send_and_ping(msg_headers(chain[:2000]))
            peer.send_and_ping(msg_headers(chain[2000:4000]))
        with node.assert_debug_log(expected_msgs=[OVER], timeout=10):
            peer.send_without_ping(msg_headers(chain[4000:]))
            peer.wait_for_disconnect()

        self.log.info("Other low-work headers sent during a sync are metered as always")
        peer = node.add_p2p_connection(P2PInterface())
        peer.send_and_ping(msg_headers(chain[:2000]))
        with node.assert_debug_log(expected_msgs=[OVER], timeout=10):
            peer.send_without_ping(msg_headers(chain[:2000]))
            peer.wait_for_disconnect()
        assert_equal(node.getblockcount(), 0)

        self.log.info("Reconnecting during syncs gives no new allowance either: a network group shares four")
        self.restart_node(0, ["-minimumchainwork=0x100000", "-headerpowbudget=4000", "-debug=net", f"-mocktime={genesis_time + 3600}"])
        for i in range(5):
            # The message that starts a sync counts as any other (2,000 of the group's 16,000, so that limit isn't reached here),
            # and the 4,000 headers after it count as part of the sync (4 * 4,090 for the group).
            peer = node.add_p2p_connection(P2PInterface())
            with node.assert_debug_log(expected_msgs=["Initial headers sync started"], unexpected_msgs=[OVER]):
                peer.send_and_ping(msg_headers(chain[:2000]))
            with node.assert_debug_log(expected_msgs=["its network group is over the anti-DoS PoW budget"] if i == 4 else [],
                                       unexpected_msgs=["Misbehaving"] if i == 4 else [OVER, "Misbehaving"]):
                peer.send_and_ping(msg_headers(chain[2000:4000]))
                if i < 4:
                    peer.send_and_ping(msg_headers(chain[4000:]))
            peer.peer_disconnect()
            peer.wait_for_disconnect()

    def test_honest_sync(self):
        self.log.info("A fresh node syncs an honest chain through the low-work headers sync, both passes")
        node, miner = self.nodes
        self.restart_node(0, ["-minimumchainwork=0x2000", "-debug=net"])   # reached at block 4,096 of 6,000
        self.restart_node(1, [])
        with node.assert_debug_log(expected_msgs=["Initial headers sync transition"], unexpected_msgs=[OVER, "Misbehaving", "aborted"], timeout=120):
            self.connect_nodes(0, 1)
            self.wait_until(lambda: node.getblockcount() == 6000, timeout=120)
        assert_equal(node.getbestblockhash(), miner.getbestblockhash())


    def test_block_sent_again(self):
        self.log.info("A block we have costs no proof-of-work check, however often it is sent")
        node = self.nodes[0]
        block = from_hex(CBlock(), node.getblock(node.getbestblockhash(), 0))
        old = from_hex(CBlock(), node.getblock(node.getblockhash(5000), 0))
        peer = node.add_p2p_connection(P2PInterface())
        for b in (block, old):
            with node.assert_debug_log(expected_msgs=["not requested and not needed"] , unexpected_msgs=["Misbehaving"]):
                peer.send_and_ping(msg_block(b))
        assert_equal(node.getblockcount(), 6000)


if __name__ == '__main__':
    ShbeebHeaderPowDoSTest(__file__).main()
