"""Settlement boundaries and disqualifications for ordinary FAIL votes."""
import unittest
from unittest.mock import patch

import protocol as P


class Settlement(unittest.TestCase):
    def setUp(self):
        self.ledger = P.Ledger(lambda *_: {"chain": "main"})
        self.prev = dict(epoch=168, order=["a", "b", "c"], passed={"b", "c"}, juror_bad=set(),
                         commits={t: dict(script=t, deposit=10) for t in "abc"},
                         assign={"b": [("a", 1)], "c": [("a", 2)]}, jobs={"b": ["fail"], "c": ["fail"]})
        self.cur = dict(good={"a": True}, disputes={"a": dict(script="bond", bond=1)})

    def settle(self):
        return self.ledger._final(self.prev, self.cur)

    def test_appeal_with_two_failed_checks(self):
        self.prev["epoch"] = 167
        old = self.settle()
        self.assertEqual(old["refunds"], [("b", 10), ("c", 10), ("bond", 1)])
        self.prev["epoch"] += 1
        new = self.settle()
        self.assertEqual(old["paid"], new["paid"])
        self.assertEqual(new["paid"], ["b", "c"])
        self.assertEqual(new["refunds"], [("b", 10), ("c", 10), ("a", 10), ("bond", 1)])

    def test_disqualifications(self):
        for st in (None, "forged"):
            self.prev["jobs"]["b"] = [st]
            self.assertNotIn(("a", 10), self.settle()["refunds"])
        self.prev["jobs"]["b"] = ["fail"]
        self.prev["juror_bad"].add("a")
        self.assertNotIn(("a", 10), self.settle()["refunds"])
        self.prev["juror_bad"].clear()
        self.cur["good"]["a"] = False
        self.assertNotIn(("a", 10), self.settle()["refunds"])

    def test_cap_and_no_double_payment(self):
        with patch.object(P, "MAX_PAYOUTS", 2):
            self.assertEqual(self.settle()["protected"], [])
        self.prev["jobs"] = {"b": ["pass"], "c": ["pass"]}
        self.assertEqual(self.settle()["refunds"].count(("a", 10)), 1)

    def test_no_reward_winners(self):
        self.prev["assign"] = {"a": [("b", 1)], "b": [("c", 1)], "c": [("a", 1)]}
        self.prev["jobs"] = {t: ["fail"] for t in "abc"}
        self.assertEqual(self.settle()["paid"], [])
        self.assertEqual(self.settle()["refunds"], [("a", 10), ("b", 10), ("c", 10), ("bond", 1)])


if __name__ == "__main__":
    unittest.main()
