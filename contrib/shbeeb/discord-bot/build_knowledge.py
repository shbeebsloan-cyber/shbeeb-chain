#!/usr/bin/env python3
"""Builds the Discord bot's knowledge base from the public Shbeeb sites and the repo's docs.

Writes knowledge/<name>.md (plain text, one file per page or doc). The bot splits these into chunks and sends the
few most relevant ones to the model with each question, along with knowledge/core.md, which is always included.
Only public pages are fetched; nothing private (accounts, admin, keys) goes in.

  python3 build_knowledge.py [--docs DIR]     # DIR holds DESIGN.md, SWAPS.md, README.txt, README.md
"""
import argparse, html.parser, os, re, sys, urllib.request

COIN = "https://shbeebcoin.com"   # the coin site
SEED = "http://16.58.177.144"     # the same server by address, for the AI site (picked by Host header)
AI_HOST = "sloanshbeeb.com"      # Shbeeb AI's site, served from the same box by Host header
POOL = "https://shbeebpool.com"

PAGES = [
    ("coin-home", COIN + "/", None), ("coin-about", COIN + "/about", None), ("coin-mine", COIN + "/mine", None),
("coin-training", COIN + "/training", None),
    ("coin-get-wallet", COIN + "/get-wallet", None), ("coin-api", COIN + "/api", None),
    ("ai-home", SEED + "/", AI_HOST), ("ai-shbeeb-ai", SEED + "/ai.html", AI_HOST), ("ai-about", SEED + "/about.html", AI_HOST),
    ("ai-downloads", SEED + "/downloads.html", AI_HOST), ("ai-projects", SEED + "/projects.html", AI_HOST),
    ("pool-home", POOL + "/", None), ("pool-about", POOL + "/about.html", None), ("pool-docs", POOL + "/docs.html", None),
    ("pool-get-mining", POOL + "/get-mining.html", None), ("pool-setup", POOL + "/setup.html", None),
    ("pool-hardware", POOL + "/hardware.html", None),
    ("pool-calculator", POOL + "/calculator.html", None), ("pool-developers", POOL + "/developers.html", None),
    ("pool-community", POOL + "/community.html", None), ("pool-web-miner", POOL + "/web-miner.html", None),
    ("pool-flash", POOL + "/flash.html", None), ("pool-pico-usb-setup", POOL + "/pico-usb-setup.html", None),
    ("pool-terms", POOL + "/terms.html", None), ("pool-coin", POOL + "/coin/", None),
]
DOCS = [("coin-design", "DESIGN.md"), ("coin-swaps", "SWAPS.md"), ("coin-install", "README.txt"), ("coin-readme", "README.md")]


class Text(html.parser.HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "nav", "footer", "form", "button"}
    BLOCK = {"p", "div", "section", "article", "li", "tr", "br", "h1", "h2", "h3", "h4", "h5", "h6", "table", "ul", "ol", "pre", "header", "main"}

    def __init__(self):
        super().__init__(convert_charrefs=True); self.out = []; self.skip = 0; self.title = ""; self.in_title = False

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP: self.skip += 1
        if tag == "title": self.in_title = True
        if tag in self.BLOCK: self.out.append("\n")
        if tag in ("h1", "h2", "h3"): self.out.append("#" * int(tag[1]) + " ")
        if tag == "li": self.out.append("- ")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip: self.skip -= 1
        if tag == "title": self.in_title = False
        if tag in self.BLOCK: self.out.append("\n")

    def handle_data(self, d):
        if self.in_title: self.title += d
        elif not self.skip: self.out.append(d)


def page_text(url, host):
    req = urllib.request.Request(url, headers={"User-Agent": "shbeeb-knowledge/1", **({"Host": host} if host else {})})
    raw = urllib.request.urlopen(req, timeout=20).read().decode("utf-8", "replace")
    p = Text(); p.feed(raw)
    text = re.sub(r"[ \t\r\f\v]+", " ", "".join(p.out))
    text = "\n".join(l.strip() for l in text.split("\n"))
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    shown = f"https://{host}{url.split(SEED, 1)[1]}" if host else url
    return f"Source: {shown}\nTitle: {p.title.strip()}\n\n{text}\n"


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--docs", default=None); ap.add_argument("--out", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "knowledge"))
    a = ap.parse_args(); os.makedirs(a.out, exist_ok=True); ok = 0
    for name, url, host in PAGES:
        try:
            t = page_text(url, host)
            if len(t) < 300: raise ValueError("almost empty")
            open(os.path.join(a.out, name + ".md"), "w").write(t); ok += 1
        except Exception as e:
            print(f"skip {name}: {e}", file=sys.stderr)
    if a.docs:
        for name, f in DOCS:
            path = os.path.join(a.docs, f)
            if os.path.exists(path):
                open(os.path.join(a.out, name + ".md"), "w").write(f"Source: Shbeeb Chain repository, {f}\n\n" + open(path).read()); ok += 1
    print(f"{ok} files in {a.out}")


if __name__ == "__main__":
    main()
