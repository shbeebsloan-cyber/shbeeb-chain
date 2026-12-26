#!/usr/bin/env python3
"""Checks install/constraints.txt: every add-on, and everything it brings along, has one fixed version for each system and
Python the installers support, and every place that installs add-ons uses the file.

  constraints_test.py [--offline] [--write YYYY-MM-DD]

--write makes the file again from the newest versions published before that date (choose one about a month back). Needs pip 26+.
"""
import json
import os
import re
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SH = os.path.dirname(HERE)
FILE = os.path.join(HERE, "constraints.txt")
PYTHONS = ("3.10", "3.11", "3.12", "3.13", "3.14")
LINUX = [f"manylinux_2_{n}_x86_64" for n in range(28, 11, -1)] + ["manylinux2014_x86_64"]
SYSTEMS = {"linux": LINUX, "win": ["win_amd64"], "mac": ["macosx_14_0_arm64", "macosx_12_0_arm64", "macosx_11_0_arm64"]}
SETS = [("linux", "cupy-cuda12x[ctk]"), ("linux", "pyopencl"), ("linux", "torch"), ("win", "cupy-cuda12x[ctk]"), ("win", "pyopencl"),
        ("mac", "pyopencl"), ("mac", "torch")]
HEAD = """# The exact versions of the Python add-ons the miner and the trainer are tested with, and of everything those bring along.
# The installers pass this file to pip (pip install -c constraints.txt numpy ...), so a new release of an
# add-on never reaches miners by itself. (These are versions, not checksums: pip and PyPI are still trusted for the files.)
# Changed on purpose only, with a new release: install/constraints_test.py --write
"""
norm = lambda s: re.sub(r"[-_.]+", "-", s).lower()


def pins(python):
    """name -> version for one Python version (pip reads the markers for the Python it runs on, so they are applied here)."""
    out = {}
    for line in open(FILE):
        line = line.split("#")[0].strip()
        if not line:
            continue
        m = re.fullmatch(r'([\w.-]+)==([\w.]+)(?:; python_version (==|>=) "3\.(\d+)")?', line)
        assert m, f"not a fixed version: {line}"
        minor = int(python.split(".")[1])
        if m[3] is None or (minor == int(m[4]) if m[3] == "==" else minor >= int(m[4])):
            assert norm(m[1]) not in out, f"two versions of {m[1]} for Python {python}"
            out[norm(m[1])] = m[2]
    return out


def resolve(system, want, python, *extra):
    r = subprocess.run([sys.executable, "-m", "pip", "install", "--dry-run", "-q", "--ignore-installed", "--only-binary=:all:",
                        "--python-version", python, "--implementation", "cp", "--target", tempfile.mkdtemp(), "--report", "-",
                        *(x for p in SYSTEMS[system] for x in ("--platform", p)), "numpy", want, *extra], capture_output=True, text=True)
    if r.returncode:
        raise SystemExit(f"FAIL {system} Python {python} {want}: {r.stderr.strip()[:300]}")
    return {norm(i["metadata"]["name"]): i["metadata"]["version"] for i in json.loads(r.stdout)["install"]}


def write(before):
    got = {}                                             # name -> {python: version}
    for system, want in SETS:
        for python in PYTHONS:
            for name, v in resolve(system, want, python, "--uploaded-prior-to", before).items():
                old = got.setdefault(name, {}).setdefault(python, v)
                assert old == v, f"{name}: {old} and {v} for Python {python}"
    pip = subprocess.run([sys.executable, "-m", "pip", "index", "versions", "pip", "--uploaded-prior-to", before, "--json"],
                         capture_output=True, text=True)
    lines = [f"pip=={json.loads(pip.stdout)['versions'][0]}"]
    for name in sorted(got):
        by = got[name]
        ps = [p for p in PYTHONS if p in by]
        while ps:                                        # the newest Pythons share one line, older ones get their own
            v = by[ps[0]]
            if len(set(by[p] for p in ps)) == 1:
                lines.append(f"{name}=={v}" if ps[0] == PYTHONS[0] else f'{name}=={v}; python_version >= "{ps[0]}"')
                break
            lines.append(f'{name}=={v}; python_version == "{ps[0]}"')
            ps = ps[1:]
    open(FILE, "w").write(HEAD + "\n".join(lines) + "\n")


def main():
    if "--write" in sys.argv:
        write(sys.argv[sys.argv.index("--write") + 1])
    for python in PYTHONS:
        pins(python)
    print("ok   every line is one fixed version")

    files = [f"install/{f}" for f in ("install-mac.sh", "install-linux.sh", "install-windows.ps1")] + ["rig/setup.sh", "rig/setup.ps1",
             "seed/shbeeb-front.py", "gpu_miner.py"]
    bad = []
    for f in files:
        for n, line in enumerate(open(os.path.join(SH, f), encoding="utf8"), 1):
            if re.search(r"pip install (?!(-q )?-c |torch-directml==[\w.]+|\{PINS\})", line):
                bad.append(f"{f}:{n}: {line.strip()[:110]}")
    print("\n".join(["FAIL add-ons installed without the fixed versions:"] + bad) if bad else "ok   every install command uses them")

    if "--offline" not in sys.argv:
        for python in PYTHONS:
            want = pins(python)
            with tempfile.NamedTemporaryFile("w", suffix=".txt") as t:
                t.write("\n".join(f"{k}=={v}" for k, v in want.items()))
                t.flush()
                for system, name in SETS:
                    got = resolve(system, name, python, "-c", t.name)
                    loose = {k: v for k, v in got.items() if want.get(k) != v}
                    if loose:
                        bad.append(str(loose))
                        print(f"FAIL {system} Python {python} {name}: not fixed: {loose}")
        # DirectML needs an older torch of its own, which it asks for by exact version
        got = resolve("win", "torch-directml==0.2.5.dev240914", "3.12")
        print(f"ok   torch-directml brings its own torch {got['torch']}")
        print("ok   all of them can be installed on Linux, Windows and Mac with Python 3.10 to 3.14")
    sys.exit(bool(bad))


if __name__ == "__main__":
    main()
