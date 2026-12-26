#!/usr/bin/env python3
"""make-packages.sh refuses anything but a clean, signed, freshly built release. Runs in a small copy of the repository with a
throwaway signing key; needs git, gpg and zip."""
import argparse
import glob
import os
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
ap = argparse.ArgumentParser()
ap.add_argument("--root", default=ROOT, help="the checkout whose make-packages.sh is tested")
a = ap.parse_args()
failed = []
d = tempfile.mkdtemp(prefix="shb-rel-", dir="/tmp")            # short: gpg's socket path has a length limit
repo, home = f"{d}/repo", f"{d}/gpg"
os.makedirs(home, 0o700)
env = {**os.environ, "GNUPGHOME": home, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}


def run(*cmd, **more):
    return subprocess.run(cmd, cwd=repo, env={**env, **more}, capture_output=True, text=True)


def git(*args):
    r = run("git", *args)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def key(name):
    r = subprocess.run(["gpg", "--batch", "--passphrase", "", "--quick-gen-key", name, "ed25519", "sign", "never"], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return re.findall(r"^fpr:+([0-9A-F]+):", subprocess.run(["gpg", "--list-keys", "--with-colons", name], env=env, capture_output=True, text=True).stdout, re.M)[0]


def programs(mark):
    for sub in ("build/bin", "lin", "win"):
        os.makedirs(f"{repo}/{sub}", exist_ok=True)
        for p in ("shbeebd", "shbeeb-cli"):
            open(f"{repo}/{sub}/{p}{'.exe' if sub == 'win' else ''}", "wb").write(b"\x00\xffprogram\x00shbeeb-build:" + mark.encode() + b"\x00")


def fake_node(age):
    src = open(f"{repo}/src/kernel/chainparams.cpp").read()
    work, known, height = re.search(r'nMinimumChainWork = uint256\{"([0-9a-f]+)"\};\n\s*consensus.defaultAssumeValid = uint256\{"([0-9a-f]+)"\}; // (\d+)', src).groups()
    genesis = re.search(r'hashGenesisBlock == uint256\{"([0-9a-f]+)"', src)[1]
    tip = int(height) + age
    open(f"{d}/cli", "w").write(f"""#!/bin/sh
case $1 in getblockhash) echo {genesis};; getblockcount) echo {tip};; getblockchaininfo) echo '{{"initialblockdownload": false}}';;
getblockheader) echo '{{"confirmations": {age + 1}, "height": {height}, "chainwork": "{work}", "hash": "{known}"}}';; esac
""")
    os.chmod(f"{d}/cli", 0o755)


def pack(**more):
    shutil.rmtree(f"{repo}/dist", ignore_errors=True)
    r = run("bash", "contrib/shbeeb/install/make-packages.sh", RELEASE_KEY=good, CLI=f"{d}/cli", LINUX_BIN=f"{repo}/lin", WIN_BIN=f"{repo}/win", **more)
    return r.returncode == 0, r.stderr.strip().splitlines()[-1:] or [""]


def expect(what, want, *why):
    ok, msg = pack()
    good_ = ok == want and (want or any(w in msg[0] for w in why))
    print("ok  " if good_ else "FAIL", what, "" if ok == want else "- " + ("packed anyway" if ok else msg[0][:150]))
    if not good_:
        failed.append(what)


try:
    good, other = key("release"), key("somebody")
    keep = ["src/clientversion.h", "src/kernel/chainparams.cpp", "contrib/shbeeb/gpu_miner.py", "contrib/shbeeb/shbeebhash.py", "contrib/shbeeb/shbeebhash.cl",
            *[f"contrib/shbeeb/training/{f}.py" for f in ("shbeeb_trainer", "participant", "protocol", "ptrain", "ptrain_dev")]]
    for f in keep:
        os.makedirs(os.path.dirname(f"{repo}/{f}"), exist_ok=True)
        shutil.copy(f"{a.root}/{f}", f"{repo}/{f}")
    for f in ("install", "release"):
        if os.path.isdir(f"{a.root}/contrib/shbeeb/{f}"):
            shutil.copytree(f"{a.root}/contrib/shbeeb/{f}", f"{repo}/contrib/shbeeb/{f}", ignore=shutil.ignore_patterns("__pycache__"))
    open(f"{repo}/.gitignore", "w").write("/build\n/dist\n/lin\n/win\n__pycache__\n")
    V = "v" + re.search(r'SHBEEB_VERSION\{"([^"]+)"', open(f"{repo}/src/clientversion.h").read())[1]
    git("init", "-q"); git("add", "-A"); git("commit", "-qm", "1")
    programs(V); fake_node(600)
    expect("no tag", False, "no annotated tag")
    git("tag", V)
    expect("a plain tag", False, "no annotated tag")
    git("tag", "-d", V); git("tag", "-a", V, "-m", "x")
    expect("a tag nobody signed", False, "not signed")
    git("tag", "-d", V); git("tag", "-u", other, "-s", V, "-m", "x")
    expect("a tag signed with another key", False, "not signed")
    git("tag", "-d", V); git("tag", "-u", good, "-s", "v9.9.9", "-m", "x"); programs("v9.9.9")
    expect("a tag that isn't the program's version", False, "names another version")
    git("tag", "-d", "v9.9.9"); git("tag", "-u", good, "-s", V, "-m", "x"); programs("0123456789ab-dirty")
    expect("programs built from something else", False, "was built from")
    programs(V); fake_node(50_000)
    expect("an old known good block", False, "need refreshing")
    fake_node(600); open(f"{repo}/contrib/shbeeb/gpu_miner.py", "a").write("# changed\n")
    expect("files changed after the tag", False, "not committed")
    git("checkout", "-q", "."); open(f"{repo}/contrib/shbeeb/install/extra.txt", "w").write("x")
    expect("a file that isn't in the repository", False, "not committed")
    os.remove(f"{repo}/contrib/shbeeb/install/extra.txt")
    expect("the real thing", True)
    zips = sorted(os.path.basename(z) for z in glob.glob(f"{repo}/dist/*.zip"))
    sums = open(f"{repo}/dist/SHA256SUMS").read() if os.path.exists(f"{repo}/dist/SHA256SUMS") else ""
    ok = len(zips) == 3 and all(z in sums for z in zips) and run("gpg", "--verify", "dist/SHA256SUMS.asc", "dist/SHA256SUMS").returncode == 0
    print("ok  " if ok else "FAIL", "three packages, all in the signed checksums")
    if not ok:
        failed.append("sums")
    names = subprocess.run(["unzip", "-Z1", f"{repo}/dist/{zips[0]}"], capture_output=True, text=True).stdout if zips else ""
    ok = "miner/constraints.txt" in names
    print("ok  " if ok else "FAIL", "the packages carry the fixed add-on versions")
    if not ok:
        failed.append("constraints")
    text = open(f"{a.root}/SECURITY.md").read()
    ok = "security@shbeebcoin.com" in text and "security@bitcoincore.org" not in text and "bitcoincore.org/en/lifecycle" not in text
    print("ok  " if ok else "FAIL", "SECURITY.md names our own contact")
    if not ok:
        failed.append("contact")
finally:
    subprocess.run(["gpgconf", "--kill", "all"], env=env, capture_output=True)
    shutil.rmtree(d, ignore_errors=True)
sys.exit(bool(failed))
