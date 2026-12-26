#!/usr/bin/env python3
# Copyright (c) 2026-present The Shbeeb Chain developers
# Distributed under the MIT software license, see the accompanying
# file COPYING or http://www.opensource.org/licenses/mit-license.php.
"""Every network option either starts a node or says why not; a crash is never the answer."""
from test_framework.test_framework import BitcoinTestFramework


class NetworksTest(BitcoinTestFramework):
    def set_test_params(self):
        self.num_nodes = 1
        self.setup_clean_chain = True

    def run_test(self):
        node = self.nodes[0]
        self.stop_node(0)
        conf = node.bitcoinconf.read_text()
        for option in ("testnet", "signet"):
            node.bitcoinconf.write_text(conf.replace("regtest=1\n", f"{option}=1\n").replace("[regtest]", f"[{'test' if option == 'testnet' else option}]"))
            node.assert_start_raises_init_error(
                expected_msg="Error: Shbeeb Coin has no testnet3 or signet network: use -testnet4 (public test network) or -regtest (private).")
        node.bitcoinconf.write_text(conf)
        self.start_node(0)


if __name__ == '__main__':
    NetworksTest(__file__).main()
