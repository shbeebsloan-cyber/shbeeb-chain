#!/usr/bin/env python3
"""Builds the training texts for Shbeeb SLM, Shbeeb AI 2 and 3 and the subject models (DESIGN.md, "After tok-t3").

  make_corpus_v4.py RAW_DIR OUT_DIR          the downloaded sources -> OUT_DIR/corpus-*.txt (shared peer to peer)
  make_corpus_v4.py --shbeeb                 rebuilds corpus-shbeeb-v1.txt (committed next to this file) from docs

RAW_DIR holds the sources exactly as published (checked by SHA256 below; nothing else is read from it):
  oasst2_ready.trees.jsonl.gz    OpenAssistant oasst2 2023-11-05 "ready" trees, Apache-2.0 (human-written)
  dolly-15k.jsonl                Databricks Dolly 15k, CC BY-SA 3.0 (human-written)
  simplewiki-20231101.parquet    Simple English Wikipedia 2023-11-01 (wikimedia/wikipedia), CC BY-SA 3.0
  arxiv-abstracts.jsonl.gz       arXiv abstracts 2021 (gfissore/arxiv-abstracts-2021), CC0
  EIPs/, ERCs/                   github.com/ethereum/EIPs and ERCs at the commits in GIT_COMMITS, CC0
Reading the parquet file needs pyarrow. Every text is plain UTF-8 with \\n line endings, at most TEXT_MAX bytes
(cut at an item boundary), items in a fixed order, so rebuilding gives the same bytes and SHA256 as ptrain.CORPORA.

Conversations use role lines the word tokenizer already encodes as text (no new tokens):
  <|user|> / <|assistant|> on their own line before each turn, <|end|> after it, a blank line between conversations.
"""
import gzip
import hashlib
import json
import os
import re
import sys
import unicodedata

HERE = os.path.dirname(os.path.abspath(__file__))
TEXT_MAX = 120 << 20          # under the node's 128 MiB file limit (node/blobs.h BLOB_MAX_SIZE)
SOURCES = {   # SHA256 of each file as published (Hugging Face's own LFS hashes)
    "oasst2_ready.trees.jsonl.gz": "7a886a16ccfc1173c4f00a6897523e3c95b2785a86ee44a18a98f4f2807ee29b",
    "dolly-15k.jsonl": "2df9083338b4abd6bceb5635764dab5d833b393b55759dffb0959b6fcbf794ec",
    "simplewiki-20231101.parquet": "31bded16768a47c286becd292079122f5d7d4397a17b87d4250a00ccd581e6f0",
    "arxiv-abstracts.jsonl.gz": "72d5dc60838fbad492805c2aa35c9d208bff8ae1270660cc213bc01de1aa682b",
}
GIT_COMMITS = {"EIPs": "3af21509df4a2fa9f3fda3fcdd7950192d412535", "ERCs": "5e3b94f9487900962002d7daa7b3310e799a78e3"}


def clean(s):
    s = unicodedata.normalize("NFC", s).replace("\r\n", "\n").replace("\r", "\n")
    s = "".join(c for c in s if c in "\n\t" or unicodedata.category(c)[0] != "C")
    return re.sub(r"\n{3,}", "\n\n", s).strip()


def turn(role, text):
    return f"<|{role}|>\n{clean(text)}\n<|end|>\n"


def write(out_dir, name, items, header):
    """items: strings in order. Writes header + items, stopping before TEXT_MAX. Returns (path, sha256, size, n)."""
    path = os.path.join(out_dir, f"corpus-{name}.txt")
    parts, size, n = [header.rstrip("\n") + "\n\n"], 0, 0
    size = len(parts[0].encode())
    for it in items:
        b = len(it.encode()) + 1
        if size + b > TEXT_MAX:
            break
        parts.append(it + "\n")
        size += b
        n += 1
    data = "".join(parts).encode()
    with open(path, "wb") as f:
        f.write(data)
    sha = hashlib.sha256(data).hexdigest()
    print(f"corpus-{name}.txt: {len(data):,} bytes, {n:,} items, sha256 {sha}")
    return path, sha, len(data), n


# ---------------------------------------------------------------- conversations
def oasst_conversations(path):
    """Every root-to-leaf path of an English tree made only of kept, human-written messages, best-ranked first."""
    out = []
    ok = lambda m: not m.get("deleted") and m.get("review_result") is not False and not m.get("synthetic") and m.get("lang") == "en"
    with gzip.open(path, "rt", encoding="utf-8") as f:
        trees = [json.loads(line) for line in f]
    trees.sort(key=lambda t: t["message_tree_id"])
    for t in trees:
        root = t["prompt"]
        if not ok(root):
            continue

        def walk(m, path):
            path = path + [m]
            kids = sorted((r for r in m.get("replies", []) if ok(r)), key=lambda r: (r.get("rank") is None, r.get("rank") or 0, r["message_id"]))
            if not kids:
                if len(path) >= 2 and path[-1]["role"] == "assistant":
                    out.append("".join(turn("user" if x["role"] == "prompter" else "assistant", x["text"]) for x in path))
                return
            for k in kids:
                walk(k, path)
        walk(root, [])
    return out


def dolly_conversations(path):
    out = []
    for line in open(path, encoding="utf-8"):
        d = json.loads(line)
        q = d["instruction"] + (("\n\n" + d["context"]) if d.get("context", "").strip() else "")
        out.append(turn("user", q) + turn("assistant", d["response"]))
    return out


# ---------------------------------------------------------------- Simple English Wikipedia and its subjects
SUBJECTS = {   # word lists matched as whole words in the title (x5) and the first 1,500 characters
    "retail": "retail retailer retailers store stores shop shops shopping supermarket supermarkets brand brands customer "
              "customers consumer consumers marketing advertising e-commerce merchandise wholesale mall malls "
              "department sales grocery franchise",
    "science": "science scientist scientists physics physicist chemistry chemist biology biologist atom atoms molecule "
               "molecules cell cells species astronomy planet planets galaxy energy evolution geology protein "
               "bacteria virus experiment theory element elements",
    "math": "mathematics mathematician mathematicians theorem equation equations geometry algebra calculus prime "
            "integer integers fraction function functions matrix probability statistics number numbers arithmetic "
            "polygon triangle",
    "finance": "finance financial bank banks banking money currency currencies stock stocks investment investor "
               "economy economic economics tax taxes inflation loan loans insurance accounting debt market markets "
               "price prices",
    "history": "history historical war wars empire dynasty century revolution king queen battle ancient medieval "
               "kingdom colony treaty emperor civilization",
    "crypto": "bitcoin blockchain cryptocurrency cryptocurrencies ethereum cryptography cryptographic encryption "
              "cipher ciphers hash decentralized",
}
THRESHOLD = 6


def wiki_articles(path):
    import pyarrow.parquet as pq
    t = pq.read_table(path, columns=["id", "title", "text"]).to_pylist()
    t.sort(key=lambda r: int(r["id"]))
    return [(r["title"], clean(r["text"])) for r in t if len(r["text"]) >= 200]


def subject_scores(title, text):
    words = re.findall(r"[a-z][a-z\-]*", title.lower())
    head = re.findall(r"[a-z][a-z\-]*", text[:1500].lower())
    out = {}
    for s, wl in SUBJECTS.items():
        w = set(wl.split())
        out[s] = 5 * sum(x in w for x in words) + sum(x in w for x in head)
    return out


# ---------------------------------------------------------------- arXiv (AI) and Ethereum (crypto)
AI_CATS = {"cs.AI", "cs.LG", "cs.CL", "cs.NE", "stat.ML"}


def arxiv_ai(path):
    out = []
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            d = json.loads(line)
            cats = set(d["categories"][0].split()) if isinstance(d["categories"], list) else set(d["categories"].split())
            if cats & AI_CATS:
                one = lambda x: re.sub(r"\s+", " ", clean(x))   # arXiv wraps lines at ~80 columns
                out.append((d["id"], f"{one(d['title'])}\n{one(d['abstract'])}\n"))
    out.sort()
    return [x for _, x in out]


def ethereum_docs(raw):
    out = []
    for repo, sub in (("EIPs", "EIPS"), ("ERCs", "ERCS")):
        d = os.path.join(raw, repo, sub)
        for name in sorted(os.listdir(d), key=lambda n: (int(re.sub(r"\D", "", n) or 0), n)):
            if name.endswith(".md"):
                out.append(clean(open(os.path.join(d, name), encoding="utf-8").read()) + "\n")
    return out


def check_sources(raw):
    for name, want in SOURCES.items():
        h = hashlib.sha256(open(os.path.join(raw, name), "rb").read()).hexdigest()
        if h != want:
            raise SystemExit(f"{name}: sha256 {h} is not the pinned source")
    import subprocess
    for repo, commit in GIT_COMMITS.items():
        got = subprocess.run(["git", "-C", os.path.join(raw, repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        if got != commit:
            raise SystemExit(f"{repo} is at {got}, not {commit}")


def build(raw, out_dir):
    check_sources(raw)
    os.makedirs(out_dir, exist_ok=True)
    res = {}
    conv = oasst_conversations(os.path.join(raw, "oasst2_ready.trees.jsonl.gz")) + \
        dolly_conversations(os.path.join(raw, "dolly-15k.jsonl"))
    res["talk-v1"] = write(out_dir, "talk-v1", conv,
                           "Conversations from OpenAssistant oasst2 (Apache-2.0) and Databricks Dolly 15k (CC BY-SA 3.0).")
    arts = wiki_articles(os.path.join(raw, "simplewiki-20231101.parquet"))
    fmt = lambda t, x: f"= {t} =\n{x}\n"
    res["wiki-v1"] = write(out_dir, "wiki-v1", [fmt(t, x) for t, x in arts],
                           "Simple English Wikipedia, 2023-11-01 (CC BY-SA 3.0, https://simple.wikipedia.org).")
    by = {s: [] for s in SUBJECTS}
    for t, x in arts:
        for s, v in subject_scores(t, x).items():
            if v >= THRESHOLD:
                by[s].append(fmt(t, x))
    for s in ("retail", "science", "math", "finance", "history"):
        res[f"{s}-v1"] = write(out_dir, f"{s}-v1", by[s],
                               f"Simple English Wikipedia articles about {s} (CC BY-SA 3.0, https://simple.wikipedia.org).")
    res["ai-v1"] = write(out_dir, "ai-v1", arxiv_ai(os.path.join(raw, "arxiv-abstracts.jsonl.gz")),
                         "arXiv abstracts in AI, machine learning and language (CC0 metadata via gfissore/arxiv-abstracts-2021).")
    res["crypto-v1"] = write(out_dir, "crypto-v1", ethereum_docs(raw) + by["crypto"],
                             "Ethereum EIPs and ERCs (CC0) and Simple English Wikipedia articles about cryptocurrency (CC BY-SA 3.0).")
    return res


# ---------------------------------------------------------------- corpus-shbeeb-v1 (committed)
SHBEEB_DOCS = ["README.md", "SHBEEB.md", "contrib/shbeeb/pool/STRATUM.md", "contrib/shbeeb/hiveos/README.md",
               "contrib/shbeeb/wallet/SWAPS.md", "contrib/shbeeb/wallet/ESCROW.md", "contrib/shbeeb/training/DESIGN.md",
               "contrib/shbeeb/discord-bot/knowledge-core.md"]


def scrub(s):
    """No personal details: the developer's name, e-mail addresses, IP addresses or home-folder paths."""
    s = re.sub(r"https?://(www\.)?sloanshbeeb\.com(/[\w./-]*)?", "the Shbeeb AI website", s)
    s = re.sub(r"https?://github\.com/shbeebsloan-cyber/shbeeb-chain[\w./-]*", "the Shbeeb Chain GitHub repository", s)
    s = re.sub(r"\s*\((?i:sloan)\)", "", s)
    s = re.sub(r"(?i)\bsloan\b", "the developer", s)
    s = re.sub(r"[\w.+-]+@[\w-]+\.[\w.]+", "[e-mail]", s)
    s = re.sub(r"\b\d{1,3}(\.\d{1,3}){3}(:\d+)?\b", "[address]", s)
    s = re.sub(r"/Users/\w+", "~", s)
    assert not re.search(r"(?i)sloan", s), "name left in the text"
    return s


def build_shbeeb():
    root = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
    parts = ["Shbeeb Coin, Shbeeb Pool and Shbeeb AI: documentation and conversations (MIT).\n"]
    qa = open(os.path.join(HERE, "shbeeb-qa-v1.txt"), encoding="utf-8").read()
    parts.append(clean(qa) + "\n")
    for rel in SHBEEB_DOCS:
        parts.append(f"= {os.path.basename(os.path.dirname(rel)) or 'Shbeeb Chain'} / {os.path.basename(rel)} =\n"
                     + clean(open(os.path.join(root, rel), encoding="utf-8").read()) + "\n")
    data = scrub("\n".join(parts)).encode()
    path = os.path.join(HERE, "corpus-shbeeb-v1.txt")
    open(path, "wb").write(data)
    print(f"corpus-shbeeb-v1.txt: {len(data):,} bytes, sha256 {hashlib.sha256(data).hexdigest()}")


if __name__ == "__main__":
    if sys.argv[1:] == ["--shbeeb"]:
        build_shbeeb()
    elif len(sys.argv) == 3:
        build(sys.argv[1], sys.argv[2])
    else:
        print(__doc__)
