#!/usr/bin/env python3
"""One-time move from the old checkpoint files (.npz, served by the seed mirror) to files shared between nodes.

Converts every .npz checkpoint in the given folders to the canonical form (SHA256 = fingerprint) and adds it to
the local node (importtrainingfile), which then passes it to peers.

  import_old_checkpoints.py [--testnet4] FOLDER...
"""
import argparse
import glob
import os
import sys
import shutil

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import ptrain                                  # noqa: E402
from shbeeb_trainer import PORTS, default_datadir, make_rpc    # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--testnet4", action="store_true")
    ap.add_argument("--datadir", default=default_datadir())
    ap.add_argument("folders", nargs="+")
    a = ap.parse_args()
    chain = "testnet4" if a.testnet4 else "main"
    rpc = make_rpc(PORTS[chain], a.datadir, "testnet4" if a.testnet4 else "", None, None, None)
    n = 0
    for folder in a.folders:
        # next to the checkpoints, not in the temp folder: on Windows the temp folder may not be readable by the node
        tmp = os.path.join(folder, "_import")
        os.makedirs(tmp, exist_ok=True)
        try:
            for path in sorted(glob.glob(os.path.join(folder, "*.npz"))):
                try:
                    m = ptrain.load(path)
                except Exception as ex:
                    print(f"skip {path}: {ex}")
                    continue
                fp = m.fingerprint()
                out = os.path.join(tmp, fp)
                open(out, "wb").write(ptrain.to_bytes(m))
                assert rpc("importtrainingfile", out)["hash"] == fp
                os.remove(out)
                n += 1
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    print(f"{chain}: imported {n} checkpoints")


if __name__ == "__main__":
    main()
