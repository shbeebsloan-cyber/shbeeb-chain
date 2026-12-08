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
table = re.findall(r'\{(nullptr|"([0-9a-f]{64})"), (\d+)(, true)?\}', h.split("TRAINING_MODELS[]")[1].split("};")[0])
assert len(table) == len(models), (len(table), models)
for i, (model, (_, fp, size, pieced)) in enumerate(zip(models, table)):
    assert int(size) == ptrain.node_size(model) and bool(pieced) == ptrain.pieced(model), (model, size, pieced)
    if i:
        assert fp == P.init_fp(model), (model, fp, P.init_fp(model))
    print(f"  {model:8s} fresh {P.init_fp(model)[:16]}  checkpoint {ptrain.checkpoint_size(model):,} bytes"
          + (f" as {len(ptrain.pieces(bytes(ptrain.checkpoint_size(model))))} pieces (index {int(size)} bytes)" if pieced else "")
          + "  ok")
assert int(re.search(r"TRAINING_STAGES\{(\d+)\}", h).group(1)) == len(P.STAGES) == P.CONTINUAL
stage_model = [int(x) for x in re.search(r"TRAINING_STAGE_MODEL\[TRAINING_STAGES\]\{([^}]*)\}", h).group(1).split(",")]
assert [models[i] for i in stage_model] == [m for m, _ in P.STAGES], stage_model
names = re.findall(r'"([^"]+)"', cpp.split("NAMES[TRAINING_STAGES]{")[1].split("};")[0])
assert names == [P.phase_name(i) for i in range(len(P.STAGES))], names
assert f'"{P.STAGES[-1][0]} continual %d"' in cpp and P.phase_name(P.CONTINUAL) == f"{P.STAGES[-1][0]} continual 1"
assert all(ptrain.pieced(m) or ptrain.checkpoint_size(m) <= 128 * 1024 * 1024 for m in models)   # BLOB_MAX_SIZE
assert ptrain.PIECE <= 128 * 1024 * 1024 and all(len(ptrain.pieces(bytes(ptrain.checkpoint_size(m)))) <= 64 for m in models)
# activation gates: phases 0-1 always, 2-3 from MODEL2, 4-6 from LADDER, 7 from TRANSFORMER, 8+ from TOKT2
p = dict(P.PARAMS["main"])
L = p["L"]
for e, want in [(0, 2), (p["MODEL2"] // L, 4), (p["LADDER"] // L, 7), (p["TRANSFORMER"] // L - 1, 7),
                (p["TRANSFORMER"] // L, 8), (p["TOKT2"] // L - 1, 8), (p["TOKT2"] // L, P.UNLIMITED)]:
    assert P.stages_for(e, p) == want, (e, P.stages_for(e, p), want)
assert p["MODEL2"] < p["LADDER"] < p["MERGE"] < p["TRANSFORMER"] == P.PARAMS["testnet4"]["TRANSFORMER"]
assert p["TRANSFORMER"] < p["TOKT2"] == P.PARAMS["testnet4"]["TOKT2"]
chainparams = open(os.path.join(ROOT, "src/kernel/chainparams.cpp")).read()
assert chainparams.count("training_transformer_height = 4800") == 2, "main and testnet"
assert chainparams.count(f"training_tokt2_height = {p['TOKT2']};") == 2, "main and testnet"
print(f"phases {[P.phase_name(i) for i in range(len(P.STAGES) + 2)]}")
print("tables_test: node tables = reference")
