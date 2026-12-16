#!/usr/bin/env python3
"""The schedule after tok-t3 (DESIGN.md "After tok-t3"): the node's TrainingAdvance = protocol.advance, and the rules
hold. Builds harness/advance.cpp against the node's libraries (needs a built tree), then:
  1. 20,000 random rounds: node state and phase name = reference, field by field.
  2. Shbeeb SLM can't end before FLOOR accepted commits, even after it has levelled off.
  3. Shbeeb AI 2 and 3 can't end until their best beats the model before's; then they can.
  4. Subjects follow each other in order and start over ("Shbeeb AI AI 2" after History).
  5. From the FOREVER height no phase ends, however long it levels off.
  6. Merged rounds count every accepted commit toward the floor.
  schedule_test.py [--build build]
"""
import argparse
import os
import random
import subprocess
import tempfile

import protocol as P

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
LIBS = ["lib/libbitcoin_node.a", "lib/libbitcoin_wallet.a", "src/libleveldb.a", "src/libcrc32c.a", "src/libminisketch.a",
        "lib/libbitcoin_common.a", "lib/libbitcoin_util.a", "lib/libbitcoin_clientversion.a", "lib/libbitcoin_consensus.a",
        "lib/libbitcoin_crypto.a", "src/secp256k1/lib/libsecp256k1.a", "src/univalue/libunivalue.a"]
KEYS = ["phase", "nscored", "best", "since", "work", "prev_best"]


def build_harness(build):
    out = os.path.join(tempfile.mkdtemp(), "advance")
    boost = subprocess.run(["brew", "--prefix", "boost"], capture_output=True, text=True).stdout.strip() or "/usr/local"
    cmd = ["c++", "-O2", "-std=c++20", "-DBOOST_MULTI_INDEX_DISABLE_SERIALIZATION", f"-I{build}/src", f"-I{ROOT}/src",
           f"-I{ROOT}/src/leveldb/include", f"-I{ROOT}/src/minisketch/include", f"-I{ROOT}/src/univalue/include",
           "-isystem", f"{boost}/include", os.path.join(HERE, "harness", "advance.cpp"), "-o", out, "-Wl,-dead_strip"]
    cmd += [os.path.join(build, x) for x in LIBS] + ["-lsqlite3"]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode:
        raise SystemExit("building harness/advance.cpp failed:\n" + "\n".join(l for l in r.stderr.splitlines() if "warning" not in l))
    return out


class Node:
    def __init__(self, exe):
        self.exe = exe

    def run(self, cases):
        """cases: (p, state, score, naccepted, e, nstages) -> [(state, name)]"""
        lines = []
        for p, st, score, nacc, e, nstages in cases:
            st = dict(P.START_STATE, **st)
            lines.append(" ".join(str(x) for x in [p["MIN"], p["PATIENCE"], p["GAIN"], p["FLOOR"], min(p["FOREVER"], 2 ** 31 - 1), p["L"],
                                                                                  min(p["EXPERTS"], 2 ** 31 - 1), p["XPHASE"]]
                                  + [st[k] for k in KEYS] + [-1 if score is None else score, nacc, e, nstages]))
        out = subprocess.run([self.exe], input="\n".join(lines) + "\n", capture_output=True, text=True, check=True).stdout
        res = []
        for line in out.splitlines():
            nums, name = line.split(" | ")
            res.append((dict(zip(KEYS, map(int, nums.split()))), name))
        return res


def ref(p, st, score, nacc, e, nstages):
    s = P.advance(st, score, p, nstages, nacc, e)
    return s, P.phase_name(s["phase"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--build", default=os.path.join(ROOT, "build"))
    node = Node(build_harness(os.path.abspath(ap.parse_args().build)))
    main_p = dict(P.PARAMS["main"], SLM=9000)
    reg = dict(P.PARAMS["regtest"], SLM=0, FOREVER=600)

    # 1. random rounds
    rng = random.Random(7)
    cases = []
    for _ in range(20000):
        p = rng.choice([main_p, reg, dict(main_p, MIN=2, PATIENCE=1, FLOOR=5)])
        phase = rng.choice([0, 8, 9, 10, 10, 11, 11, 12, 12, 13, 20, 40])
        st = {"phase": phase, "nscored": rng.randrange(0, 40), "best": rng.randrange(0, 1 << 41), "since": rng.randrange(0, 20),
              "work": rng.choice([0, rng.randrange(0, 200), p["FLOOR"] - 1, p["FLOOR"], 1 << 40]),
              "prev_best": rng.randrange(0, 1 << 41)}
        if rng.random() < 0.3:
            st["prev_best"] = st["best"] + rng.choice([-1, 0, 1])
        score = None if rng.random() < 0.1 else rng.choice([st["best"], st["best"] + 1, rng.randrange(0, 1 << 42)])
        e = rng.choice([1, 100, p["FOREVER"] // p["L"] - 1, p["FOREVER"] // p["L"], 10 ** 6])
        cases.append((p, st, score, rng.choice([1, 2, 7, 1000]), e, rng.choice([10, 13, P.UNLIMITED])))
    got = node.run(cases)
    for c, g in zip(cases, got):
        assert g == ref(*c), (c, g, ref(*c))
    print(f"1. {len(cases):,} random rounds: node = reference")

    # Run whole schedules from tok-t3 on: each round the score is given by `score_of(phase, round in phase)`.
    def simulate(p, score_of, rounds, nacc=1, start_e=100, phase=9):
        st, out, k = dict(P.START_STATE, phase=phase), [], 0
        for i in range(rounds):
            e = start_e + i
            nxt = ref(p, st, score_of(st["phase"], k), nacc, e, P.stages_for(e, p))[0]
            assert node.run([(p, st, score_of(st["phase"], k), nacc, e, P.stages_for(e, p))])[0][0] == nxt
            k = 0 if nxt["phase"] != st["phase"] else k + 1
            out.append((e, st, nxt))
            st = nxt
        return st, out

    p = dict(reg, MIN=2, PATIENCE=2, GAIN=200, FLOOR=50, FOREVER=P.NEVER)
    flat = lambda ph, k: 1000      # levels off at once
    # 2. the floor: with 1 commit a round SLM needs 50 rounds; with 10 a round, 5
    st, log = simulate(p, flat, 200, nacc=1, phase=10)
    ends = [i for i, (_, a, b) in enumerate(log) if a["phase"] == 10 and b["phase"] == 11]
    assert ends == [49], ends
    st, log = simulate(p, flat, 30, nacc=10, phase=10)
    ends = [i for i, (_, a, b) in enumerate(log) if a["phase"] == 10 and b["phase"] == 11]
    assert ends == [4], ends
    print("2. Shbeeb SLM waits for its floor (50 commits: 50 rounds of 1, 5 rounds of 10), then moves on")

    # 3. beat the model before: SLM's best is 1000; AI 2 scores 900 for 30 rounds, then 1100
    p3 = dict(p, FLOOR=1)
    def ai2(ph, k):
        return 1000 if ph == 10 else (900 if k < 30 else 1100) if ph == 11 else 1050 if ph == 12 else 500
    st, log = simulate(p3, ai2, 80, phase=10)
    moves = [(a["phase"], b["phase"], i) for i, (_, a, b) in enumerate(log) if a["phase"] != b["phase"]]
    assert moves[0][:2] == (10, 11) and moves[1][:2] == (11, 12), moves
    ai2_rounds = moves[1][2] - moves[0][2]
    assert ai2_rounds > 30, ai2_rounds                                   # stayed while 900 < 1000
    assert log[moves[1][2]][2]["prev_best"] == 1100                      # AI 3 must beat 1100
    assert all(b["phase"] == 12 for _, _, b in log[moves[1][2]:]), "AI 3 (1050) must not end below AI 2 (1100)"
    print(f"3. Shbeeb AI 2 stayed {ai2_rounds} rounds until it beat the SLM; Shbeeb AI 3 at 1,050 can't end below AI 2's 1,100")

    # 4. subjects in order, then again
    st, log = simulate(p3, flat, 60, phase=13)
    names = [P.phase_name(b["phase"]) for _, a, b in log if a["phase"] != b["phase"]]
    want = [f"Shbeeb AI {s}" for s in P.SUBJECTS[1:]] + [f"Shbeeb AI {s} 2" for s in P.SUBJECTS]
    assert names[:len(want)] == want[:len(names)] and len(names) >= 12, names
    print(f"4. subjects: {', '.join(names[:10])}, ...")

    # 5. forever: from height FOREVER nothing ends
    p5 = dict(p3, FOREVER=150 * p3["L"])
    st, log = simulate(p5, flat, 200, phase=13, start_e=100)
    last_move = max(e for e, a, b in log if a["phase"] != b["phase"])
    assert last_move < 150 and st["phase"] == log[50][1]["phase"] and st["nscored"] > 40, (last_move, st)
    print(f"5. from round 150 (height {150 * p3['L']}) the phase never ends: still {P.phase_name(st['phase'])} after "
          f"{st['nscored']} scored rounds")

    # 6. merged rounds: work counts every accepted commit
    s = P.advance(dict(P.START_STATE, phase=10), 5, p, P.UNLIMITED, 7, 1)
    assert s["work"] == 7 and node.run([(p, dict(P.START_STATE, phase=10), 5, 7, 1, P.UNLIMITED)])[0][0]["work"] == 7
    print("6. a merged round with 7 accepted commits counts 7 toward the floor")
    print("schedule_test: node = reference; floor, beat-the-previous, subjects and forever hold")


if __name__ == "__main__":
    main()
