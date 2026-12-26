#!/usr/bin/env python3
"""The node's fixed training tables (src/node/training.{h,cpp}) match the reference (protocol.py, ptrain.py):
each model's fresh-weights fingerprint and checkpoint size, the model each phase trains, the phase names, and which
phases each activation height lets rounds train. No node or training needed.  Run: python3 tables_test.py"""
import os
import re

import protocol as P
import ptrain

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..")
h = open(os.path.join(ROOT, "src/node/training.h")).read()
cpp = open(os.path.join(ROOT, "src/node/training.cpp")).read()

models = list(dict.fromkeys(m for m, _ in P.STAGES))
table = re.findall(r'\{(nullptr|"([0-9a-f]{64})"), (\d+), (\d+)(, \d+)?\}', h.split("TRAINING_MODELS[]")[1].split("};")[0])
assert len(table) == len(models), (len(table), models)
for i, (model, (_, fp, size, tokens, pieced)) in enumerate(zip(models, table)):
    assert int(size) == ptrain.node_size(model) and bool(pieced) == ptrain.pieced(model), (model, size, pieced)
    # the highest possible score and the real size of pieced checkpoints (file sharing refuses anything else)
    assert P.max_score(next(k for k, (m, _) in enumerate(P.STAGES) if m == model), P.PARAMS["main"]) == int(tokens) * 4 << 15, (model, tokens)
    assert not pieced or int(pieced[2:]) == ptrain.checkpoint_size(model), (model, pieced)
    if i:
        assert fp == P.init_fp(model, compute=True), (model, fp, P.init_fp(model, compute=True))
        assert model not in P.INIT_FPS or P.INIT_FPS[model] == fp, model
    print(f"  {model:8s} fresh {P.init_fp(model)[:16]}  checkpoint {ptrain.checkpoint_size(model):,} bytes"
          + (f" as {len(ptrain.pieces(bytes(ptrain.checkpoint_size(model))))} pieces (index {int(size)} bytes)" if pieced else "")
          + "  ok")
assert int(re.search(r"TRAINING_STAGES\{(\d+)\}", h).group(1)) == len(P.STAGES) == P.CONTINUAL
stage_model = [int(x) for x in re.search(r"TRAINING_STAGE_MODEL\[TRAINING_STAGES\]\{([^}]*)\}", h).group(1).split(",")]
assert [models[i] for i in stage_model] == [m for m, _ in P.STAGES], stage_model
names = re.findall(r'"([^"]+)"', cpp.split("NAMES[TRAINING_STAGES]{")[1].split("};")[0])
assert names == [P.phase_name(i) for i in range(len(P.STAGES))], names
subjects = re.findall(r'"([^"]+)"', cpp.split("SUBJECTS[]{")[1].split("};")[0])
assert subjects == P.SUBJECTS, subjects
assert P.phase_name(P.CONTINUAL) == "Shbeeb AI AI" and P.phase_name(P.CONTINUAL + 9) == "Shbeeb AI Crypto 2"
assert "TrainingBeatsPrevious(int phase) { return phase == 11 || phase == 12; }" in h and P.BEAT_PREVIOUS == {11, 12}
assert "TrainingHasFloor(int phase) { return phase == 10; }" in h and P.FLOOR_PHASES == {10}
# training texts: the node's table = ptrain.CORPORA, the ones after tok-t3 flagged, sizes of the frozen files
texts = re.findall(r'\{"([0-9a-f]{64})", (\d+)(, true)?\}', h.split("TRAINING_TEXT[]")[1].split("};")[0])
assert [t[0] for t in texts] == [sha for _, sha in ptrain.CORPORA.values()], texts
late = {"shbeeb-v1", "talk-v1", "wiki-v1", "ai-v1", "crypto-v1", "retail-v1", "science-v1", "math-v1", "finance-v1", "history-v1"}
assert [bool(t[2]) for t in texts] == [n in late for n in ptrain.CORPORA], texts
used = {c for m in ptrain.MIXES.values() for c, _ in m}
assert used <= set(ptrain.CORPORA) and late <= used, used
for (sha, size, _), (name, (fname, _)) in zip(texts, ptrain.CORPORA.items()):
    for d in (os.path.dirname(os.path.abspath(__file__)), os.path.expanduser("~/shbeeb-data/corpora")):
        if os.path.exists(os.path.join(d, fname)):
            assert os.path.getsize(os.path.join(d, fname)) == int(size) <= 128 * 1024 * 1024, (name, size)
assert all(ptrain.pieced(m) or ptrain.checkpoint_size(m) <= 128 * 1024 * 1024 for m in models)   # BLOB_MAX_SIZE
assert ptrain.PIECE <= 128 * 1024 * 1024 and all(len(ptrain.pieces(bytes(ptrain.checkpoint_size(m)))) <= 64 for m in models)
# activation gates: phases 0-1 always, 2-3 from MODEL2, 4-6 from LADDER, 7 from TRANSFORMER, 8 from TOKT2, 9 from TOKT3
# and every phase after tok-t3 from SLM (the final schedule: block 8,400 on main and testnet)
p = dict(P.PARAMS["main"])
L = p["L"]
for e, want in [(0, 2), (p["MODEL2"] // L, 4), (p["LADDER"] // L, 7), (p["TRANSFORMER"] // L - 1, 7),
                (p["TRANSFORMER"] // L, 8), (p["TOKT2"] // L - 1, 8), (p["TOKT2"] // L, 9),
                (p["TOKT3"] // L - 1, 9), (p["TOKT3"] // L, 10), (p["SLM"] // L - 1, 10), (p["SLM"] // L, P.UNLIMITED)]:
    assert P.stages_for(e, p) == want, (e, P.stages_for(e, p), want)
assert p["MODEL2"] < p["LADDER"] < p["MERGE"] < p["TRANSFORMER"] == P.PARAMS["testnet4"]["TRANSFORMER"]
assert p["TRANSFORMER"] < p["TOKT2"] == P.PARAMS["testnet4"]["TOKT2"]
assert p["TOKT2"] < p["TOKT3"] == P.PARAMS["testnet4"]["TOKT3"]
assert P.slice_len(9, p) == p["SLICE3"] and P.slice_len(8, p) == p["SLICE2"] and P.slice_len(7, p) == p["SLICE"]
assert [P.slice_len(ph, p) for ph in (10, 11, 12, 13, 50)] == [p["SLICE2"], p["SLICE3"], p["SLICE4"], p["SLICE4"], p["SLICE4"]]
assert P.PARAMS["main"]["SLM"] == P.PARAMS["testnet4"]["SLM"] == 8400 > p["TOKT3"], "the final schedule (v0.2.1)"
# the floor: 100 tokens per weight of slm-1, in accepted commits (each is STEPS/SLICE slices of SLICE2 steps)
a = ptrain.ARCHS["slm-1"]
per_commit = p["STEPS"] // p["SLICE"] * p["SLICE2"] * a["CTX"] * a["B"]
weights = sum(int(__import__("numpy").prod(sh)) for _, sh in ptrain.shapes("slm-1"))
assert p["FLOOR"] == -(-100 * weights // per_commit) == P.PARAMS["testnet4"]["FLOOR"], (p["FLOOR"], weights, per_commit)
assert p["FOREVER"] == 20_000_000 == P.PARAMS["testnet4"]["FOREVER"]
chainparams = open(os.path.join(ROOT, "src/kernel/chainparams.cpp")).read()
assert chainparams.count("training_transformer_height = 4800") == 2, "main and testnet"
assert chainparams.count(f"training_tokt2_height = {p['TOKT2']};") == 2, "main and testnet"
assert chainparams.count(f"training_tokt3_height = {p['TOKT3']};") == 2, "main and testnet"
assert chainparams.count(f"training_slm_height = {p['SLM']};") == 2, "main and testnet"
assert chainparams.count("training_slm_height = std::numeric_limits<int>::max();") == 1, "regtest"
assert P.PARAMS["main"]["FALLBACK"] == P.PARAMS["testnet4"]["FALLBACK"] == 12000, "v4 (v0.2.2)"
assert chainparams.count(f"training_fallback_height = {P.PARAMS['main']['FALLBACK']};") == 2, "main and testnet"
assert P.fallback_on(12000 // P.PARAMS["main"]["L"], P.PARAMS["main"]) and not P.fallback_on(12000 // P.PARAMS["main"]["L"] - 1, P.PARAMS["main"])
# part C (experts): from block 15,000 on main/testnet; they fork from Shbeeb AI 3 (phase 13); regtest from phase 0
assert P.PARAMS["main"]["EXPERTS"] == P.PARAMS["testnet4"]["EXPERTS"] == 15000, "part C (v0.2.3)"
assert chainparams.count(f"training_experts_height = {P.PARAMS['main']['EXPERTS']};") == 2
assert P.PARAMS["main"]["XPHASE"] == P.PARAMS["testnet4"]["XPHASE"] == P.CONTINUAL == 13
assert chainparams.count(f"training_experts_phase = {P.CONTINUAL};") == 2 and chainparams.count("training_experts_phase = 0;") == 1
assert P.PARAMS["regtest"]["XPHASE"] == 0 and P.LANES == 9 == len(P.SUBJECTS) + 1
# part B (compressed finals): from block 18,000 on main/testnet, from tok-t2 (phase 8) on; regtest from phase 0
assert P.PARAMS["main"]["COMPRESS"] == P.PARAMS["testnet4"]["COMPRESS"] == 18000, "part B (v0.2.4)"
assert chainparams.count(f"training_compress_height = {P.PARAMS['main']['COMPRESS']};") == 2
assert P.PARAMS["main"]["CPHASE"] == P.PARAMS["testnet4"]["CPHASE"] == 8 and P.STAGES[8][0] == "tok-t2"
assert chainparams.count("training_compress_phase = 8;") == 2 and chainparams.count("training_compress_phase = 0;") == 1
assert P.PARAMS["regtest"]["CPHASE"] == 0 and ptrain.QBITS == 4
assert P.compress_on(300, P.PARAMS["main"], 8) and not P.compress_on(299, P.PARAMS["main"], 8) and not P.compress_on(300, P.PARAMS["main"], 7)
# the commit deposit halves with the subsidy (v0.2.4): 10 SHBC on main until block 1,050,000
for net in ("main", "testnet4"):
    q = P.PARAMS[net]
    assert P.deposit_for(0, q) == P.deposit_for(q["HALVING"] - 1, q) == 10 * P.COIN
    assert P.deposit_for(q["HALVING"], q) == 5 * P.COIN and P.deposit_for(2 * q["HALVING"], q) == 25 * P.COIN // 10
    assert P.deposit_for(64 * q["HALVING"], q) == 0
    assert all(P.deposit_for(h, q) * 100 == P.subsidy(h, q) * 100 for h in (0, q["HALVING"], 5 * q["HALVING"]))
assert chainparams.count("training_slm_floor = " + f"{p['FLOOR']:_};".replace("_", "'")) == 2
assert chainparams.count(f"training_slm_floor = {P.PARAMS['regtest']['FLOOR']};") == 1
assert chainparams.count("training_forever_height = 20'000'000;") == 2
print(f"phases {[P.phase_name(i) for i in range(len(P.STAGES) + 9)]}")
print("tables_test: node tables = reference")
