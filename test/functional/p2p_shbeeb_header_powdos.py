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
"""
from io import BytesIO

from test_framework.messages import CBlockHeader, msg_headers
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


def make_header(hex_str):
    h = CBlockHeader()
    h.deserialize(BytesIO(bytes.fromhex(hex_str)))
    return h


class ShbeebHeaderPowDoSTest(BitcoinTestFramework):
    def set_test_params(self):
        self.setup_clean_chain = True
        self.num_nodes = 1
        # Nonzero minimum chain work -> anti-DoS threshold above these headers' work.
        # Tiny budget so a couple of low-work messages exhaust it.
        self.extra_args = [[
            "-minimumchainwork=0000000000000000000000000000000000000000000000000000000000100000",
            "-headerpowbudget=2",
            "-debug=net",
        ]]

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

        # The node is healthy throughout and stored nothing from these low-work headers.
        assert_equal(node.getblockcount(), 0)


if __name__ == '__main__':
    ShbeebHeaderPowDoSTest(__file__).main()
