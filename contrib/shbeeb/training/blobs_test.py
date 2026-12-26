#!/usr/bin/env python3
"""The node's training file downloader against pretend peers (harness/blobs_check.cpp), about two minutes.

  blobs_test.py [--build build]        needs a finished build (it links the node's own library)
  blobs_test.py --root <checkout>      test another version (its src/ and build/)
"""
import argparse, os, shutil, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", "..", ".."))
sys.path.insert(0, HERE)
from schedule_test import LIBS  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--root", default=ROOT, help="another checkout to test")
ap.add_argument("--build")
ap.add_argument("--blobs", help="another version of blobs.cpp to test")
a = ap.parse_args()
ROOT = os.path.abspath(a.root)
a.build = a.build or os.path.join(ROOT, "build")
a.blobs = a.blobs or os.path.join(ROOT, "src/node/blobs.cpp")
tmp = tempfile.mkdtemp(prefix="shbeeb-blobs-")
try:
    exe = os.path.join(tmp, "check")
    boost = subprocess.run(["brew", "--prefix", "boost"], capture_output=True, text=True).stdout.strip() or "/usr/local"
    r = subprocess.run(["c++", "-O2", "-std=c++20", "-DBOOST_MULTI_INDEX_DISABLE_SERIALIZATION", f"-I{a.build}/src", f"-I{ROOT}/src",
                        f"-I{ROOT}/src/univalue/include", "-isystem", f"{boost}/include",
                        os.path.join(HERE, "harness", "blobs_check.cpp"), a.blobs, "-o", exe,
                        *(os.path.join(a.build, x) for x in LIBS), "-lsqlite3"], capture_output=True, text=True)
    if r.returncode:
        raise SystemExit("building harness/blobs_check.cpp failed:\n" + "\n".join(l for l in r.stderr.splitlines() if "warning" not in l))
    sys.exit(subprocess.run([exe, tmp]).returncode)
finally:
    shutil.rmtree(tmp, ignore_errors=True)
