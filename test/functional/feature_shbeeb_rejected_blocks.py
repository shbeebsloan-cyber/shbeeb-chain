#!/usr/bin/env python3
# Copyright (c) 2026 The Shbeeb Chain developers
# Distributed under the MIT software license, see the accompanying
# file COPYING or http://www.opensource.org/licenses/mit-license.php.
"""A block the operator refused with invalidateblock stays refused: after restarts, and when the rules change and the node
checks its blocks again (ChainstateManager::RecheckAfterRuleChange)."""
from test_framework.test_framework import BitcoinTestFramework
from test_framework.util import assert_equal


class ShbeebRejectedBlocksTest(BitcoinTestFramework):
    def set_test_params(self):
        self.num_nodes = 1
        self.setup_clean_chain = True

    def run_test(self):
        node = self.nodes[0]
        self.generate(node, 60)
        old_tip, refused = node.getbestblockhash(), node.getblockhash(50)
        node.invalidateblock(refused)
        assert_equal(node.getblockcount(), 49)

        self.log.info("Ordinary restarts keep it refused")
        for _ in range(2):
            self.restart_node(0)
            assert_equal(node.getblockcount(), 49)

        self.log.info("So do rules that change below it, above it, and back")
        for args in (["-testactivationheight=trainingscripts@24"], ["-testactivationheight=trainingscripts@55"], []):
            self.restart_node(0, args)
            assert_equal(node.getblockcount(), 49)

        self.log.info("The node goes on without it")
        self.generatetodescriptor(node, 3, "raw(52)")       # not the refused block over again
        self.restart_node(0, ["-testactivationheight=trainingscripts@24"])
        assert_equal(node.getblockcount(), 52)

        self.log.info("Only reconsidering it brings it back, for good")
        node.reconsiderblock(refused)
        assert_equal(node.getbestblockhash(), old_tip)
        for args in ([], ["-testactivationheight=trainingscripts@24"]):
            self.restart_node(0, args)
            assert_equal(node.getbestblockhash(), old_tip)


if __name__ == '__main__':
    ShbeebRejectedBlocksTest(__file__).main()
