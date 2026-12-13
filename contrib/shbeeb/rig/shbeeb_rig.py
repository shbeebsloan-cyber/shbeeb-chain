#!/usr/bin/env python3
"""Shbeeb GPU rental: rent out this computer's GPU (and CPU) on shbeebcoin.com/gpu-rental.

    python3 shbeeb_rig.py            set up on the first run, then the dashboard
    python3 shbeeb_rig.py --setup    change name, payout addresses or prices
    python3 shbeeb_rig.py --remove   take this rig off the market for good

How it works: the rig mines Shbeeb Coin through the Shbeeb pool. When nobody rents it, it either mines for you or
rests (rent-only mode, your choice; [M] switches). When someone rents it, it mines to the renter's address for the hours they paid for; their payment waits at the escrow
and is paid to you when the rental ends, for the work the pool saw your rig deliver (downtime isn't charged).
You can end a rental at any time ([T]): you're paid for the work so far and the renter gets the rest back.
Renters never get access to this computer: the only thing the server ever tells this program is which address to
mine to. It never runs commands from anyone. Standard library only; the miners are gpu_miner.py next to this file.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from decimal import Decimal, InvalidOperation

HERE = os.path.dirname(os.path.abspath(__file__))
API = "https://shbeebcoin.com/api/e"
POOL = "https://shbeebpool.com/coin"
CONF_DIR = os.path.join(os.path.expanduser("~"), ".shbeeb-rig")
CONF = os.path.join(CONF_DIR, "config.json")
COINS = [("shbc", "SHBC", 10**8, "Shbeeb Coin"), ("btc", "BTC", 10**8, "Bitcoin"), ("ltc", "LTC", 10**8, "Litecoin"),
         ("usdcpol", "USDC", 10**6, "USDC on Polygon")]
ADDRESS_RE = re.compile(r"[A-Za-z0-9]{20,90}")
WORKER_RE = re.compile(r"[A-Za-z0-9_.-]{1,30}")

# ------------------------------------------------------------------ terminal
WIN = os.name == "nt"
if WIN:
    import msvcrt
    os.system("")                     # turns on ANSI colours in the Windows console
else:
    import select
    import termios
    import tty

B, DIM, GRN, YEL, RED, CYN, RST = "\033[1m", "\033[2m", "\033[32m", "\033[33m", "\033[31m", "\033[36m", "\033[0m"
CLEAR = "\033[2J\033[H"


def width():
    try:
        return max(60, min(110, os.get_terminal_size().columns))
    except OSError:
        return 80


def strip_ansi(s):
    return re.sub(r"\033\[[0-9;]*m", "", s)


def box(title, lines):
    w = width() - 2                       # every row is w + 1 columns wide
    out = [f"{CYN}╭─ {B}{title}{RST}{CYN} " + "─" * max(0, w - len(title) - 4) + f"╮{RST}"]
    for ln in lines:
        room = w - 2
        if len(strip_ansi(ln)) > room:    # too long for this terminal: cut it (colours dropped on that row)
            ln = strip_ansi(ln)[:room - 1] + "…"
        out.append(f"{CYN}│{RST} {ln}{' ' * max(0, room - len(strip_ansi(ln)))}{CYN}│{RST}")
    out.append(f"{CYN}╰" + "─" * (w - 1) + f"╯{RST}")
    return "\n".join(out)


class Keys:
    """Single key presses without Enter, without blocking (Windows console or a Unix terminal)."""
    def __enter__(self):
        if not WIN and sys.stdin.isatty():
            self.old = termios.tcgetattr(sys.stdin)
            tty.setcbreak(sys.stdin.fileno())
        return self

    def __exit__(self, *a):
        if not WIN and sys.stdin.isatty():
            termios.tcsetattr(sys.stdin, termios.TCSADRAIN, self.old)

    def get(self, timeout):
        if WIN:
            if not sys.stdin.isatty():
                time.sleep(timeout)
                return None
            end = time.time() + timeout
            while time.time() < end:
                if msvcrt.kbhit():
                    return msvcrt.getwch().lower()
                time.sleep(0.05)
            return None
        if not sys.stdin.isatty():
            time.sleep(timeout)       # no keyboard (run from a service or a pipe): just keep the rig going
            return None
        r, _, _ = select.select([sys.stdin], [], [], timeout)
        return sys.stdin.read(1).lower() if r else None


def ask(prompt, default="", check=None):
    while True:
        shown = f" [{default}]" if default else ""
        try:
            v = input(f"  {prompt}{DIM}{shown}{RST}: ").strip()
        except EOFError:
            sys.exit(1)
        v = v or default
        err = check(v) if check else None
        if not err:
            return v
        print(f"  {RED}{err}{RST}")


def yes(prompt, default=True):
    v = ask(f"{prompt} (y/n)", "y" if default else "n").lower()
    return v.startswith("y")


# ------------------------------------------------------------------ server
def call(path, body=None, token=None):
    req = urllib.request.Request(API + path, json.dumps(body).encode() if body is not None else None,
                                 {"Content-Type": "application/json", "User-Agent": "shbeeb-rig/1"})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            msg = json.load(e).get("error")
        except Exception:
            msg = None
        raise RuntimeError(msg or f"HTTP {e.code}") from None


def load():
    try:
        with open(CONF) as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def save(conf):
    os.makedirs(CONF_DIR, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=CONF_DIR)
    with os.fdopen(fd, "w") as f:
        json.dump(conf, f, indent=1)
    if not WIN:
        os.chmod(tmp, 0o600)          # the rig token: whoever has it can change your payout addresses
    os.replace(tmp, CONF)


def to_units(text, unit):
    try:
        d = Decimal(text)
    except InvalidOperation:
        return None
    return int(d * unit) if d > 0 else None


def fmt(units, unit):
    return f"{Decimal(int(units)) / unit:f}".rstrip("0").rstrip(".") or "0"


def speed(hs):
    for u, n in (("GH/s", 1e9), ("MH/s", 1e6), ("kH/s", 1e3)):
        if hs >= n:
            return f"{hs / n:,.2f} {u}"
    return f"{hs:,.0f} H/s"


# ------------------------------------------------------------------ hardware (read from the system, never typed in)
def has_torch():
    """CPU mining runs on PyTorch; without it only the GPU mines."""
    import importlib.util
    return importlib.util.find_spec("torch") is not None


def _run(cmd, timeout=15):
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return out.stdout if out.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _tidy(name):
    name = re.sub(r"\((R|TM)\)|®|™|\bCPU\b|\bProcessor\b|@.*$|\s+\d+-Core", "", name or "", flags=re.I)
    return re.sub(r"\s+", " ", name).strip()


def detect_gpus():
    """Graphics card names: NVIDIA (nvidia-smi), then the OS's own list. Integrated graphics last."""
    names = [l.strip() for l in _run(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"]).splitlines() if l.strip()]
    if not names:
        if sys.platform == "darwin":
            names = re.findall(r"Chipset Model:\s*(.+)", _run(["system_profiler", "SPDisplaysDataType"]))
        elif WIN:
            names = [l.strip() for l in _run(["powershell", "-NoProfile", "-Command",
                     "(Get-CimInstance Win32_VideoController).Name"]).splitlines() if l.strip()]
        else:
            names = []
            for l in _run(["lspci"]).splitlines():
                m = re.match(r"\S+ (?:VGA compatible controller|3D controller|Display controller): (.+)", l)
                if not m or not re.search(r"NVIDIA|AMD|ATI|Advanced Micro|Intel", m.group(1)):
                    continue                  # server/virtual display chips can't mine
                br = re.findall(r"\[([^\]]+)\]", m.group(1))     # "NVIDIA Corporation GA102 [GeForce RTX 3090]"
                vendor = "NVIDIA " if "NVIDIA" in m.group(1) else "AMD " if re.search(r"AMD|ATI", m.group(1)) else ""
                names.append(vendor + br[-1] if br else re.sub(r"\s*\(rev \w+\)", "", m.group(1)))
    names = [n for n in names if not re.search(r"Microsoft Basic|Remote Display|Virtual|llvmpipe", n, re.I)]
    names.sort(key=lambda n: bool(re.search(r"UHD|Iris|\bHD Graphics|Radeon(\(TM\))? Graphics$", n)))   # dedicated cards first
    return [_tidy(n) for n in names]


def detect_cpu():
    name = ""
    if sys.platform == "darwin":
        name = _run(["sysctl", "-n", "machdep.cpu.brand_string"]).strip()
    elif WIN:
        name = _run(["powershell", "-NoProfile", "-Command", "(Get-CimInstance Win32_Processor | Select-Object -First 1).Name"]).strip()
    else:
        try:
            with open("/proc/cpuinfo") as f:
                m = re.search(r"model name\s*:\s*(.+)", f.read())
                name = m.group(1) if m else ""
        except OSError:
            pass
    import platform
    name = _tidy(name) or platform.processor() or platform.machine()
    return f"{name} ({os.cpu_count() or '?'} threads)"


def hardware(gpu, cpu):
    """What renters see: the detected GPU(s) and CPU, for the parts this rig mines with."""
    g = detect_gpus() if gpu else []
    if not g:
        gtxt = ""
    elif len(set(g)) == 1:
        gtxt = g[0] if len(g) == 1 else f"{len(g)}x {g[0]}"
    else:
        gtxt = " + ".join(g)
    return {"gpu": gtxt[:60], "cpu": (detect_cpu() if cpu else "")[:60]}


# ------------------------------------------------------------------ set-up screen
def setup(conf):
    print(CLEAR + box("Shbeeb GPU rental · set up this rig", [
        "Rent out this computer's GPU (and CPU) for Shbeeb Coin, Bitcoin, Litecoin or USDC.",
        "Renters only choose where the mined coins go; they never get access to this computer.",
        f"Payments wait at the escrow and are paid to you when each rental ends {DIM}(3% fee){RST}.",
        f"Downtime isn't charged to the renter, so keep the rig running while it's rented."]))
    old = (conf or {}).get("rig", {})
    body = {"addresses": {}, "prices": {}}
    print(f"\n{B}Rig{RST}")
    import platform
    body["name"] = ask("Name shown to renters", old.get("name") or platform.node().split(".")[0] or "My rig")
    print(f"\n{B}This computer{RST} {DIM}(read automatically){RST}")
    found_gpu, found_cpu = hardware(True, True).values()
    print(f"  GPU  {found_gpu or YEL + 'none found (NVIDIA, AMD, Intel and Apple GPUs are supported)' + RST}")
    print(f"  CPU  {found_cpu}")
    gpu = yes("Mine on the GPU", (conf or {}).get("gpu", bool(found_gpu)))
    if has_torch():
        cpu = yes("Mine on the CPU too (much slower than a GPU)", (conf or {}).get("cpu", False))
    else:
        cpu = False
        print(f"  {DIM}CPU mining is off: it needs PyTorch (pip install torch into this rig's Python), and a GPU is far faster.{RST}")
    print(f"\n{B}While nobody is renting{RST}")
    print("  1  mine Shbeeb Coin to my SHBC address (earns while you wait for renters)")
    print("  2  rent only: the GPU rests until someone rents it")
    print(f"  {DIM}(rent-only rigs still mine for you for about 10 minutes now and then, so the pool can measure their speed){RST}")
    body["idle"] = "off" if ask("Choose 1 or 2", "2" if old.get("idle") == "off" else "1",
                                lambda v: None if v in ("1", "2") else "type 1 or 2") == "2" else "mine"
    body["hardware"] = {"gpu": found_gpu if gpu else "", "cpu": found_cpu if cpu else ""}
    print(f"\n{B}Payout addresses and prices{RST} {DIM}(leave a coin's address empty to not accept it){RST}")
    addr_ok = lambda v: None if not v or ADDRESS_RE.fullmatch(v) or v.startswith("0x") else "that doesn't look like an address"
    for c, sym, unit, name in COINS:
        cur_a = old.get("addresses", {}).get(c, "")
        a = ask(f"{name} ({sym}) address" + (" (required: SHBC payouts and mining for you go here)" if c == "shbc" else ""), cur_a,
                (lambda v: None if v and ADDRESS_RE.fullmatch(v) else "an SHBC address is required") if c == "shbc" else addr_ok)
        body["addresses"][c] = a
        if a:
            cur_p = old.get("prices", {}).get(c)
            p = ask(f"  Price per hour in {sym}", fmt(cur_p, unit) if cur_p else "",
                    lambda v: None if to_units(v, unit) else "enter a price above zero, e.g. 0.5")
            body["prices"][c] = str(to_units(p, unit))
        else:
            body["prices"][c] = None
    print()
    try:
        if conf and conf.get("token"):
            rig = call("/rent/rig", body, conf["token"])
            conf.update(rig=rig, gpu=gpu, cpu=cpu)
        else:
            r = call("/rent/rigs", body)
            conf = {"token": r["token"], "rig": r["rig"], "gpu": gpu, "cpu": cpu}
    except RuntimeError as e:
        print(f"  {RED}The server said: {e}{RST}")
        input("  Press Enter to try again.")
        return setup(conf)
    save(conf)
    print(f"  {GRN}Saved.{RST} The rig is listed once the pool has measured its speed (a few minutes of mining).")
    time.sleep(2)
    return conf


# ------------------------------------------------------------------ miners
class Miners:
    """The GPU and CPU miners (gpu_miner.py). Both restart when the address or worker name changes; one that stops on
    its own is restarted by itself (the other keeps going), and one that keeps crashing is switched off with its error."""
    def __init__(self, conf, pool, python):
        self.conf, self.pool, self.python = conf, pool, python
        self.procs, self.job, self.logs = {}, None, {"gpu": [], "cpu": []}
        self.started, self.crashes, self.failed = {}, {}, {}      # kind -> start time / quick crashes / error shown
        self.stats_dir = os.path.join(CONF_DIR, "stats")
        os.makedirs(self.stats_dir, exist_ok=True)

    def kinds(self):
        return [k for k in ("gpu", "cpu") if self.conf.get(k) and not (k == "cpu" and not has_torch())]

    def want(self, address, worker):
        if address is None and worker is None:     # nothing to mine right now (rent only, not rented)
            self.stop()
            self.job = None
            return
        if not ADDRESS_RE.fullmatch(address or "") or not WORKER_RE.fullmatch(worker or ""):
            return                    # never act on anything that isn't a plain address and worker name
        if (address, worker) != self.job:
            self.stop()
            self.job, self.crashes, self.failed = (address, worker), {}, {}
        for kind in self.kinds():
            p = self.procs.get(kind)
            if p and p.poll() is None or kind in self.failed:
                continue
            if p:                                  # it stopped on its own
                quick = time.time() - self.started.get(kind, 0) < 120
                self.crashes[kind] = self.crashes.get(kind, 0) + 1 if quick else 0
                if self.crashes[kind] >= 3:
                    self.failed[kind] = (self.logs[kind] or ["stopped"])[-1]
                    continue
            self._start(kind, address, worker)

    def _start(self, kind, address, worker):
        cmd = [self.python, "-u", os.path.join(HERE, "gpu_miner.py"), "--pool", self.pool, "--mode", "public",
               "--address", address, "--worker", f"{worker}{kind[0]}", "--report-every", "15",
               "--stats-file", os.path.join(self.stats_dir, f"{kind}.json")]
        if kind == "cpu":
            cmd += ["--device", "cpu"]
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.procs[kind], self.started[kind] = p, time.time()
        threading.Thread(target=self._read, args=(kind, p), daemon=True).start()

    def _read(self, kind, p):
        for line in p.stdout:
            self.logs[kind] = (self.logs[kind] + [line.rstrip()])[-3:]

    def stop(self):
        for p in self.procs.values():
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(10)
                except subprocess.TimeoutExpired:
                    p.kill()
        self.procs = {}

    def rates(self):
        out = {}
        for kind in self.procs:
            try:
                with open(os.path.join(self.stats_dir, f"{kind}.json")) as f:
                    d = json.load(f)
                out[kind] = d["hashrate"] if time.time() - d.get("updated", 0) < 120 else 0
            except (OSError, ValueError, KeyError):
                out[kind] = 0
        return out


# ------------------------------------------------------------------ dashboard
def dashboard(conf, miners):
    job, err, last = None, None, 0
    with Keys() as keys:
        while True:
            if time.time() - last >= 15:
                last = time.time()
                try:
                    job = call("/rent/agent", {"stats": miners.rates()}, conf["token"])
                    err = None
                    conf["rig"] = job["rig"]
                    miners.want(job["address"], job["worker"])
                except (RuntimeError, OSError, ValueError) as e:
                    err = str(e)
                    if "invalid rig token" in err:
                        miners.stop()
                        print(f"{RED}This rig's token was refused (removed?). Run with --setup to list it again.{RST}")
                        return
            draw(conf, job, err, miners)
            k = keys.get(1.0)
            if k == "q":
                return
            if k == "p":
                try:
                    conf["rig"] = call("/rent/rig", {"listed": not conf["rig"].get("listed", True)}, conf["token"])
                    save(conf)
                except RuntimeError as e:
                    err = str(e)
            if k == "e":
                miners.stop()
                return "setup"
            if k == "m":              # mine for me while free <-> rent only
                try:
                    idle = "mine" if conf["rig"].get("idle") == "off" else "off"
                    conf["rig"] = call("/rent/rig", {"idle": idle}, conf["token"])
                    save(conf)
                    last = 0          # ask the server what to do now
                except RuntimeError as e:
                    err = str(e)
            if k == "t" and job and (job.get("rental") or conf["rig"].get("status") == "reserved"):
                print(f"\n  {YEL}End this rental now?{RST} You're paid for the work delivered so far; the renter gets the rest "
                      f"back. {B}[Y]{RST} yes / any other key: no", flush=True)
                if keys.get(30) == "y":
                    try:
                        call("/rent/rig/stop", {}, conf["token"])
                        err, last = None, 0
                    except RuntimeError as e:
                        err = str(e)


def draw(conf, job, err, miners):
    rig = conf.get("rig", {})
    rates, rental = miners.rates(), (job or {}).get("rental")
    sym = {c: (s, u) for c, s, u, _ in COINS}
    if not job:
        status = f"{YEL}connecting…{RST}"
    elif rental:
        s, u = sym.get(rental["coin"], (rental["coin"], 10**8))
        left = max(0, rental["ends"] - time.time())
        status = (f"{GRN}{B}RENTED{RST} until {time.strftime('%H:%M', time.localtime(rental['ends']))} "
                  f"({int(left // 3600)}h {int(left % 3600 // 60)}m left) · up to {fmt(rental['amount'], u)} {s}")
    elif rig.get("status") == "reserved":
        status = f"{YEL}Reserved{RST} · a renter is paying; mining for them starts once the payment confirms"
    elif rig.get("status") == "rented":
        status = f"{YEL}Rental ended{RST} · settling the bill (about 2 minutes)"
    elif job.get("measuring"):
        status = (f"{YEL}Measuring{RST} · mining for you so the pool can measure this rig (about 10 minutes)"
                  + (", then it rests" if rig.get("idle") == "off" else ""))
    elif not rig.get("listed", True):
        status = f"{YEL}Paused{RST} · not listed; " + ("resting" if rig.get("idle") == "off" else "mining for you")
    elif rig.get("idle") == "off":
        status = f"{CYN}Listed{RST} · rent only: resting until a renter pays"
    else:
        status = f"{CYN}Listed{RST} · waiting for a renter; mining for you meanwhile"
    lines = [f"Status    {status}",
             (f"Mining to {job['address']} {DIM}({job['worker']}){RST}" if job and job.get("address")
              else f"Mining    {DIM}{'off: GPU and CPU are resting' if job else '…'}{RST}"),
             f"When free {'rent only (rests)' if rig.get('idle') == 'off' else 'mines Shbeeb Coin for you'}", ""]
    for kind in ("gpu", "cpu"):
        if not conf.get(kind):
            continue
        if kind == "cpu" and not has_torch():
            lines.append(f"CPU       {DIM}off: CPU mining needs PyTorch (pip install torch); the GPU is far faster anyway{RST}")
        elif kind in miners.failed:
            lines.append(f"{kind.upper():<9} {RED}stopped after crashing 3 times:{RST} {miners.failed[kind][:width() - 45]}")
        else:
            note = (miners.logs[kind] or [""])[-1]
            if not rates.get(kind) and kind in miners.procs and time.time() - miners.started.get(kind, 0) < 90:
                note = "starting (self-test, then the first speed report in about 15 s)"
            lines.append(f"{kind.upper():<9} {speed(rates.get(kind, 0))}   {DIM}{note[:width() - 30]}{RST}")
    lines.append(f"Pool says {speed(rig.get('hashrate') or 0)} {DIM}(what renters see and what billing uses){RST}")
    lines.append("")
    for c, s, u, _ in COINS:
        p = rig.get("prices", {}).get(c)
        earned = rig.get("earned", {}).get(c)
        if p:
            lines.append(f"{s:<9} {fmt(p, u)} {s}/hour" + (f"   {GRN}earned {fmt(earned, u)} {s}{RST}" if earned else ""))
    if err:
        lines += ["", f"{RED}{err}{RST}"]
    print(CLEAR + box(f"Shbeeb GPU rental · {rig.get('name', '')}", lines))
    keys_line = [f"{B}[E]{RST} edit prices & addresses",
                 f"{B}[P]{RST} {'resume' if not rig.get('listed', True) else 'pause'} listing",
                 f"{B}[M]{RST} {'mine for me when free' if rig.get('idle') == 'off' else 'rent only (rest when free)'}"]
    if job and (job.get("rental") or rig.get("status") == "reserved"):
        keys_line.append(f"{RED}{B}[T]{RST} take down the renter")
    keys_line.append(f"{B}[Q]{RST} quit")
    print("  " + "   ".join(keys_line))
    if job and job.get("rental"):
        print(f"  {DIM}Quitting stops mining; a rental in progress is then paid only for what was delivered.{RST}")


def main():
    global API, CONF_DIR, CONF
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--setup", action="store_true", help="change name, payout addresses or prices")
    ap.add_argument("--remove", action="store_true", help="take this rig off the market for good")
    ap.add_argument("--api", default=API, help=argparse.SUPPRESS)
    ap.add_argument("--pool", default=POOL, help=argparse.SUPPRESS)
    ap.add_argument("--python", default=sys.executable, help=argparse.SUPPRESS)
    ap.add_argument("--home", default=CONF_DIR, help=argparse.SUPPRESS)
    a = ap.parse_args()
    API = a.api.rstrip("/")
    CONF_DIR, CONF = a.home, os.path.join(a.home, "config.json")
    conf = load()
    if a.remove:
        if not conf:
            return print("This computer has no rig set up.")
        call("/rent/rig/remove", {}, conf["token"])
        os.remove(CONF)
        return print("Removed. This rig is no longer listed.")
    if not conf or a.setup:
        conf = setup(conf)
    else:                                     # the hardware may have changed since set-up (a new card)
        hw = hardware(conf.get("gpu"), conf.get("cpu"))
        if hw != conf.get("rig", {}).get("hardware"):
            try:
                conf["rig"] = call("/rent/rig", {"hardware": hw}, conf["token"])
                save(conf)
            except (RuntimeError, OSError):
                pass
    miners = Miners(conf, a.pool, a.python)
    try:
        while dashboard(conf, miners) == "setup":
            conf = setup(conf)
            miners.conf = conf
    except KeyboardInterrupt:
        pass
    finally:
        miners.stop()
        try:                                  # tell the site this rig is offline, so renters stop seeing it right away
            call("/rent/agent", {"bye": True}, conf["token"])
        except Exception:
            pass                              # no network: it drops off the list a minute after its last check-in
        print(RST + "\nMining stopped. This rig is no longer shown to renters until you start it again.")


if __name__ == "__main__":
    main()
