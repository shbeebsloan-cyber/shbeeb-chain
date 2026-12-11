"""A checker whose starting checkpoint hasn't arrived from peers yet must wait (retrying through the check window)
instead of voting FAIL: on main, round 66, two honest checkers voted FAIL on a commit whose checkpoints arrived a few
minutes after their 15-minute wait ran out; the jury then proved the commit honest and both lost their deposits.

    python3 check_wait_test.py
"""
import participant as part
import protocol as P

part.ptrain.score = lambda *a, **k: 123   # held-out scoring isn't what's tested here

BASE, FP0, FP1 = "aa" * 32, "bb" * 32, "cc" * 32
TARGET, MINE = "11" * 32, "22" * 32


class FakeLedger:
    p = {"HELDOUT": 1}

    def __init__(self, version=2):
        self.version = version

    def round(self, e):
        return {"version": self.version, "phase": 0, "base": BASE, "jury": {},
                "assign": {TARGET: [(MINE, 0), (MINE, 1)]}, "mid_hash": "00" * 32,
                "commits": {TARGET: {"script": "0014" + "00" * 20, "fps": [FP0, FP1],
                                     "wits": [P.witness("e0" * 32), P.witness("e1" * 32)]}}}

    def epoch_seed(self, e):
        return "seed"


def checker(have, corrupt=()):
    """A Participant with a fake chain: `have` = fingerprints the node has (mutable), `corrupt` = ones that don't verify."""
    me = object.__new__(part.Participant)
    me.ledger, me.check_mode, me.override, me.commits = FakeLedger(), "honest", {}, {7: MINE}
    me.why, me._checked, me.missing, me.pending_wait = {}, {}, [], 0
    me.replays, me.sent = [], []

    def model(fp, wait=None):
        if fp in corrupt:
            raise AssertionError("bad fingerprint")
        if fp not in have:
            raise LookupError(f"checkpoint {fp[:12]} not available from any peer yet")
        return fp

    def replay(start, seed, s, v2, phase=0, cheat=False):
        me.replays.append(s)
        return f"e{s}" * 32, [FP0, FP1][s]

    me.model, me._replay = model, replay
    me.store = type("S", (), {"get": staticmethod(lambda fp, **k: fp)})()
    me.backend, me.data = None, lambda phase: (None, None, 0)
    me.rpc = lambda *a: None
    me._send = lambda *a, **k: me.sent.append(a) or "tx"
    return me


def test_waits_for_a_late_checkpoint():
    have = {BASE}
    me = checker(have)
    assert me.check(7, final=False) is None, "slice 1's checkpoint is missing: no verdict yet"
    assert me.missing == [FP0] and not me.sent and me.replays == [0]
    assert me.check(7, final=False) is None and me.replays == [0], "slice 0 isn't replayed again"
    have.add(FP0)                                        # the slow peer's file arrives
    jobs = me.check(7, final=False)
    assert [(s, ok) for _, s, ok, _ in jobs] == [(0, True), (1, True)], jobs
    assert me.replays == [0, 1] and len(me.sent) == 1, "one verdict, both slices"


def test_fails_a_checkpoint_withheld_to_the_end():
    me = checker({BASE})
    assert me.check(7, final=False) is None
    jobs = me.check(7, final=True)                       # last blocks of the window: still missing counts as withheld
    assert [(s, ok) for _, s, ok, _ in jobs] == [(0, True), (1, False)], jobs
    assert "never available" in me.why[(TARGET, 1)] and len(me.sent) == 1


def test_bad_checkpoint_and_bad_replay_fail_with_a_reason():
    me = checker({BASE, FP0}, corrupt={FP0})
    jobs = me.check(7, final=False)
    assert [ok for _, _, ok, _ in jobs] == [True, False] and "fingerprint" in me.why[(TARGET, 1)]
    me = checker({BASE, FP0})
    me._replay = lambda *a, **k: ("e0" * 32, "dd" * 32)
    jobs = me.check(7)
    assert [ok for _, _, ok, _ in jobs] == [False, False] and "did not match" in me.why[(TARGET, 0)]


def test_default_call_is_final_like_before():
    me = checker({BASE})                                 # tests and old callers: one call, missing = FAIL
    jobs = me.check(7)
    assert [ok for _, _, ok, _ in jobs] == [True, False]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("PASS", name)
