#!/usr/bin/env python3
"""Rebuild corpus-v2.txt (byte-v2 pretraining text) from Bitcoin Core v32.1's C++ source (MIT license).

  python make_corpus_v2.py            (run inside the shbeeb-chain git checkout)

Takes every .cpp/.h under src/ at upstream commit f0de87f (Bitcoin Core 32.1, before any Shbeeb change), minus
the bundled third-party libraries, tests, benchmarks and the GUI, in sorted path order, each preceded by a
"// ==== path ====" line. The result must match ptrain.CORPORA["v2"]'s sha256 exactly.
"""
import hashlib
import os
import re
import subprocess

UPSTREAM = "f0de87f040621468b956f01f526a43a010310501"
SKIP = re.compile(r"^src/(leveldb|secp256k1|crc32c|minisketch|ipc/libmultiprocess|test|wallet/test|bench|qt|fuzz)/")


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    root = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, check=True,
                          cwd=here).stdout.decode().strip()
    ls = subprocess.run(["git", "ls-tree", "-r", "--name-only", UPSTREAM, "--", "src"], capture_output=True,
                        check=True, cwd=root).stdout.decode().split("\n")
    paths = sorted(p for p in ls if p.endswith((".cpp", ".h")) and not SKIP.match(p))
    out = bytearray()
    for p in paths:
        out += f"// ==== {p} ====\n".encode()
        out += subprocess.run(["git", "show", f"{UPSTREAM}:{p}"], capture_output=True, check=True, cwd=root).stdout
    path = os.path.join(here, "corpus-v2.txt")
    open(path, "wb").write(out)
    print(f"{len(paths)} files, {len(out):,} bytes, sha256 {hashlib.sha256(out).hexdigest()}")


if __name__ == "__main__":
    main()
