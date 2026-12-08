#!/usr/bin/env python3
"""Builds corpus-v3.txt: the training text for the model ladder (byte-v3, byte-v4, byte-v5).

Two parts, both freely redistributable:
  1. English: public-domain books from Project Gutenberg (BOOKS below). The Project Gutenberg header and licence
     footer are cut off (everything outside the "*** START OF ..." / "*** END OF ..." lines), as Project Gutenberg
     asks when its texts are redistributed without its trademark.
  2. Code: the Python 3.14 standard library's .py files (PSF License), without tests and demos.
Line endings become \n and each part starts with a short header line. The result is pinned by SHA256 in
ptrain.CORPORA["v3"]; nodes share it peer to peer like the other training texts.

  make_corpus_v3.py [--python /path/to/lib/python3.14] [--cache DIR]
Rebuilding byte for byte needs the same book files (cached in --cache after the first download) and Python 3.14.6's
standard library.
"""
import argparse
import hashlib
import os
import sys
import time
import urllib.request

# Project Gutenberg ebook numbers (all public domain in the US).
BOOKS = [
    (1342, "Pride and Prejudice"), (84, "Frankenstein"), (2701, "Moby Dick"), (11, "Alice's Adventures in Wonderland"),
    (1661, "The Adventures of Sherlock Holmes"), (98, "A Tale of Two Cities"), (1400, "Great Expectations"),
    (345, "Dracula"), (1260, "Jane Eyre"), (120, "Treasure Island"), (76, "Adventures of Huckleberry Finn"),
    (74, "The Adventures of Tom Sawyer"), (2600, "War and Peace"), (1228, "On the Origin of Species"),
    (3300, "The Wealth of Nations"), (514, "Little Women"), (158, "Emma"), (768, "Wuthering Heights"),
    (1184, "The Count of Monte Cristo"), (2591, "Grimms' Fairy Tales"), (35, "The Time Machine"),
    (36, "The War of the Worlds"), (215, "The Call of the Wild"), (174, "The Picture of Dorian Gray"),
    (5200, "Metamorphosis"), (16, "Peter Pan"), (55, "The Wonderful Wizard of Oz"), (132, "The Art of War"),
    (236, "The Jungle Book"), (161, "Sense and Sensibility"), (45, "Anne of Green Gables"), (219, "Heart of Darkness"),
    (1497, "The Republic"), (3207, "Leviathan"), (2680, "Meditations"), (1404, "The Federalist Papers"),
    (20203, "Autobiography of Benjamin Franklin"), (205, "Walden"), (1232, "The Prince"), (4300, "Ulysses"),
]
SKIP_DIRS = {"test", "tests", "idlelib", "turtledemo", "site-packages", "__pycache__", "lib2to3"}
HERE = os.path.dirname(os.path.abspath(__file__))


def book_text(num, cache):
    path = os.path.join(cache, f"pg{num}.txt")
    if not os.path.exists(path):
        url = f"https://www.gutenberg.org/cache/epub/{num}/pg{num}.txt"
        req = urllib.request.Request(url, headers={"User-Agent": "shbeeb-corpus-builder"})
        with urllib.request.urlopen(req, timeout=60) as r:
            data = r.read()
        with open(path + ".tmp", "wb") as f:
            f.write(data)
        os.replace(path + ".tmp", path)
        time.sleep(2)   # be polite to gutenberg.org
    raw = open(path, "rb").read().decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    lines = raw.split("\n")
    start = next(i for i, l in enumerate(lines) if l.startswith("*** START OF"))
    end = next(i for i, l in enumerate(lines) if l.startswith("*** END OF"))
    return "\n".join(lines[start + 1:end]).strip("\n") + "\n"


def python_sources(lib):
    out = []
    for root, dirs, files in os.walk(lib):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith("test"))
        for name in sorted(files):
            if name.endswith(".py") and not name.startswith("test_"):
                out.append(os.path.join(root, name))
    return sorted(out, key=lambda p: os.path.relpath(p, lib))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--python", default=None, help="the Python 3.14 standard library folder (lib/python3.14)")
    ap.add_argument("--cache", default=os.path.join(HERE, ".corpus-v3-cache"))
    args = ap.parse_args()
    lib = args.python or os.path.dirname(os.__file__)
    if not os.path.basename(lib.rstrip("/")).startswith("python3.14"):
        sys.exit(f"{lib} is not a Python 3.14 standard library; pass --python")
    os.makedirs(args.cache, exist_ok=True)
    parts = []
    for num, title in BOOKS:
        parts.append(f"=== {title} ===\n\n" + book_text(num, args.cache))
        print(f"  book {num:5d}  {title}", flush=True)
    for path in python_sources(lib):
        src = open(path, "rb").read().decode("utf-8", "replace").replace("\r\n", "\n")
        parts.append(f"=== python/{os.path.relpath(path, lib)} ===\n\n" + src.rstrip("\n") + "\n")
    data = "\n".join(parts).encode("utf-8")
    out = os.path.join(HERE, "corpus-v3.txt")
    with open(out, "wb") as f:
        f.write(data)
    print(f"{out}: {len(data):,} bytes, sha256 {hashlib.sha256(data).hexdigest()}")


if __name__ == "__main__":
    main()
