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
    p = dict(P.PARAMS["regtest"], HELDOUT=1)   # rules as on regtest (no compressed finals: COMPRESS is NEVER)

    def __init__(self, version=2):
        self.version = version

    def round(self, e):
        return {"version": self.version, "phase": 0, "epoch": e, "base": BASE, "jury": {}, "parts": {},
                "assign": {TARGET: [(MINE, 0), (MINE, 1)]}, "mid_hash": "00" * 32,
                "commits": {TARGET: {"script": "0014" + "00" * 20, "fps": [FP0, FP1],
                                     "wits": [P.witness("e0" * 32), P.witness("e1" * 32)]}}}

    def epoch_seed(self, e):
        return "seed"

    work_seed = P.Ledger.work_seed


def checker(have, corrupt=()):
    """A Participant with a fake chain: `have` = fingerprints the node has (mutable), `corrupt` = ones that don't verify."""
    me = object.__new__(part.Participant)
    me.ledger, me.check_mode, me.override, me.commits = FakeLedger(), "honest", {}, {7: MINE}
    me.why, me._checked, me.missing, me.pending_wait, me.final_wait = {}, {}, [], 0, 5
    me.replays, me.sent, me.waits = [], [], []

    def model(fp, wait=None):
        me.waits.append(wait)
        if fp in corrupt:
            raise AssertionError("bad fingerprint")
        if fp not in have:
            raise LookupError(f"checkpoint {fp[:12]} not available from any peer yet")
        return fp

    def replay(start, seed, s, v2, phase=0, cheat=False, e=0, lane=None):
        me.replays.append(s)
        return f"e{s}" * 32, [FP0, FP1][s]

    me.model, me._replay = model, replay
    def get(fp, wait=None, **k):
        me.waits.append(wait)
        if fp not in have and fp not in me.models_only:
            raise LookupError(fp)
        return fp
    me.models_only = {FP0, FP1}                          # by default every final checkpoint is there for scoring
    me.store = type("S", (), {"get": staticmethod(get)})()
    me.backend, me.data = None, lambda phase, e=0, lane=None: (None, None, 0)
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


def test_final_pass_waits_long_enough_for_a_slow_peer():
    # the default final wait must cover a peer still sending a checkpoint (it was 5 s and burned honest deposits)
    default = part.Participant("test", lambda *_: {"chain": "regtest"}, None, backend=object())
    me = checker({BASE})
    me.final_wait = default.final_wait
    me.check(7)
    assert 90 in me.waits, me.waits


def test_late_file_after_old_cutoff():
    from shbeeb_trainer import check_window
    have = {BASE}
    me = checker(have)
    assert check_window(me, 7, 6) is None and not me.sent
    assert check_window(me, 7, 5) is None and not me.sent
    have.add(FP0)
    assert all(job[2] for job in check_window(me, 7, 4))
    assert len(me.sent) == 1 and me.store.deadline is None


def test_delayed_checkpoints_at_scale():
    """Real assignments, simulated peer delivery and replay. Each checker broadcasts exactly once."""
    from shbeeb_trainer import check_window
    for count in (55, 100, 300):
        ids = [f"{i:064x}" for i in range(1, count + 1)]
        info = FakeLedger(3).round(7)
        info["assign"] = P.assignment_v2(ids, info["mid_hash"], 10)
        fps = [f"{i + 1000:064x}" for i in range(10)]
        commit = dict(info["commits"][TARGET], fps=fps, wits=[P.witness(f"e{i}" * 32) for i in range(10)])
        info["commits"] = dict.fromkeys(ids, commit)
        for mine in ids:
            have = {BASE}
            me = checker(have)
            me.commits[7] = mine
            me.ledger.round = lambda e: info
            me._replay = lambda model, seed, s, *a, **kw: (f"e{s}" * 32, fps[s])
            assert check_window(me, 7, 6) is None and not me.sent
            have.update(fps)
            jobs = check_window(me, 7, 4)
            assert len(jobs) == P.MAX_CHECKERS and all(job[2] for job in jobs)
            assert len(me.sent) == 1


def test_shared_wait_across_files():
    from unittest.mock import patch
    store = part.Store(".", lambda _, fp: {"have": fp == BASE, "path": "ready"})
    now = [0]
    store.deadline = 135
    with patch.object(part.time, "monotonic", lambda: now[0]), patch.object(
            part.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds)):
        for fp, expected in [(FP0, 90), (FP1, 135), (FP0, 135)]:
            try:
                store.file(fp, wait=90)
                assert False, "missing file"
            except LookupError:
                assert now[0] == expected
        assert store.file(BASE) == "ready"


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


def test_final_pass_never_uses_the_long_default_wait():
    """Main, rounds 87-103: the final pass waited up to 900 s (the store default) for a withheld checkpoint, the
    window closed first, and the checker sent no verdict at all (losing its deposit, leaving its targets unchecked)."""
    me = checker({BASE})
    me.check(7, final=True)
    assert me.waits and None not in me.waits and max(me.waits) <= 5, me.waits
    assert len(me.sent) == 1


def test_withheld_final_checkpoint_fails_without_blocking_the_verdict():
    have = {BASE, FP0}
    me = checker(have)
    me.models_only = set()                               # the target's final checkpoint (FP1) never arrives
    assert me.check(7, final=False) is None and set(me.missing) == {FP1}, "not final: wait for it"
    jobs = me.check(7, final=True)                       # its final checkpoint was never shared: FAIL, so it can't
    assert [(s, ok, sc) for _, s, ok, sc in jobs] == [(0, False, P.NO_FILE), (1, False, P.NO_FILE)], jobs   # block the next model
    assert "never available" in me.why[(TARGET, 0)] and len(me.sent) == 1


def test_waits_end_at_the_stop_height():
    """Main, round 204: trainers waited hours for missing audit checkpoints (15 minutes per file, file after file),
    missed the check window and sent no verdict at all. A wait must end once the chain reaches the stop height."""
    from unittest.mock import patch
    height = [100]
    store = part.Store(".", lambda m, *a: height[0] if m == "getblockcount" else {"have": a[0] == BASE, "path": "ready"})
    now = [0]
    with patch.object(part.time, "monotonic", lambda: now[0]), patch.object(
            part.time, "sleep", lambda seconds: (now.__setitem__(0, now[0] + seconds), height.__setitem__(0, 100 + now[0] // 120))):
        store.stop_height = 103                          # three blocks (~6 minutes) away
        try:
            store.file(FP0)                              # default wait: 900 s
            assert False, "missing file"
        except LookupError:
            assert now[0] <= 3 * 120 + 3, now[0]
        t = now[0]
        try:
            store.file(FP1)                              # the next missing file gives up at once
            assert False, "missing file"
        except LookupError:
            assert now[0] == t
        assert store.file(BASE) == "ready", "files we already have still load"
        store.stop_height = None
        try:
            store.file(FP1, wait=30)
        except LookupError:
            assert now[0] == t + 30, "no stop height: the usual wait"


def test_audit_gives_way_to_the_check_window():
    """watch() audits last round's winners; once out of time it audits no more, then the check verdict still goes out."""
    from shbeeb_trainer import until_block, check_window
    ids = [f"{i:064x}" for i in range(1, 6)]
    info = {"version": 3, "accepted": ids, "canonical": "ff" * 32, "end_hash": "00" * 32, "passed": ids,
            "assign": {}, "base": BASE, "commits": {t: {"fps": [FP0, "ff" * 32], "base": BASE} for t in ids}}
    me = checker({BASE})
    me.ledger.round = lambda e: info if e == 6 else FakeLedger().round(e)
    me.ledger.p = dict(FakeLedger.p, STEPS=2, SLICE=1, V3=0)
    me.name, me.appeal, me.audit, me.disputes = "t", False, 4, {}
    height, tried = [200], []

    def model(fp, wait=None):                            # every audit checkpoint is missing; each wait takes a block
        tried.append(fp)
        height[0] += 1
        raise LookupError(fp)
    me.model = model
    me._check_one = lambda *a, **k: (True, None, None)
    me.store.out_of_time = lambda: me.store.stop_height is not None and height[0] >= me.store.stop_height
    me.store.stop_height = None
    assert until_block(me, 202, lambda: me.watch(6)) == []
    assert len(tried) == 2, f"stopped auditing at the stop height, not after all {len(ids)} targets: {tried}"
    assert me.store.stop_height is None, "the cut-off doesn't outlive the step"
    me.ledger.p = FakeLedger.p                           # round 7: the usual fake rules and the real check
    del me._check_one
    me.model = checker({BASE, FP0, FP1}).model
    jobs = check_window(me, 7, 6)
    assert jobs and all(j[2] for j in jobs) and len(me.sent) == 1, "the check verdict still goes out"


def test_audit_never_disputes_a_late_file():
    """Review 5, finding 4: a final checkpoint that is only late proves nothing; a dispute over it would cost the bond."""
    ids = [f"{i:064x}" for i in range(1, 30)]
    commits = {t: {"fps": [FP0, FP1], "base": BASE, "script": "0014" + "00" * 20, "wits": [P.witness("e0" * 32), P.witness("e1" * 32)]} for t in ids}
    info = {"version": 3, "epoch": 6, "phase": 0, "mid_hash": "00" * 32, "accepted": ids, "canonical": "ff" * 32, "end_hash": "00" * 32,
            "passed": ids, "assign": {}, "base": BASE, "commits": commits, "claims": [], "disputes": {}}
    me = checker({BASE, FP0})
    me.models_only = set()                               # nobody shares the final checkpoint yet
    me.ledger.round = lambda e: info
    me.ledger.p = dict(FakeLedger.p, STEPS=2, SLICE=1, V3=0, FAIR=0)
    me.name, me.appeal, me.audit, me.disputes, sent = "t", False, len(ids), {}, []
    me.dispute = lambda e, t, s=None: sent.append((t, s))
    assert me.watch(6) == [] and not sent, f"{len(sent)} honest commits disputed"
    assert me.replays.count(1), "setup: no audit of a last slice"


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("PASS", name)
