"""Flight sheet validation and GPU process supervision for Hive OS."""
import argparse
import importlib
import json
import os
from pathlib import Path
import re
import shlex
import signal
import socket
import subprocess
import sys
import time
from urllib.parse import urlsplit


def configure(path):
    # Invalidate the old wallet if a replacement flight sheet fails validation.
    if path.exists():
        path.unlink()
    env = os.environ
    address, _, worker = env.get("CUSTOM_TEMPLATE", "").strip().partition(".")
    if not re.fullmatch(r"shb1[02-9ac-hj-np-z]{20,86}|[Ss][1-9A-HJ-NP-Za-km-z]{25,40}", address):
        sys.exit("Expected a Shbeeb mainnet address in the wallet field")
    worker = worker or env.get("WORKER_NAME") or socket.gethostname()
    worker = re.sub(r"[^A-Za-z0-9_-]", "", worker) or "rig"
    mode = env.get("CUSTOM_PASS") or "public"
    if mode not in ("public", "solo"):
        sys.exit("Pass must be public or solo")
    pool = (env.get("CUSTOM_URL", "").strip() or "https://shbeebpool.com/coin").split()[0]
    url = urlsplit(pool)
    if url.scheme not in ("http", "https") or not url.hostname or url.username or url.query or url.fragment:
        sys.exit("Use an HTTP(S) pool base URL without credentials, query or fragment")
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--device", choices=["auto", "opencl", "cuda"], default="auto")
    parser.add_argument("--platform")
    parser.add_argument("--batch", type=int)
    parser.add_argument("--gpus")
    args = parser.parse_args(shlex.split(env.get("CUSTOM_USER_CONFIG", "")))
    if args.platform and args.device == "cuda":
        parser.error("--platform requires OpenCL")
    if args.batch is not None and (args.batch < 4 or args.batch % 4):
        parser.error("--batch must be a positive multiple of four")
    if args.gpus is not None:
        if not re.fullmatch(r"[0-9]+(,[0-9]+)*", args.gpus):
            parser.error("expected --gpus 0,2")
        args.gpus = list(map(int, args.gpus.split(",")))
        if len(set(args.gpus)) != len(args.gpus):
            parser.error("duplicate GPU index")
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(dict(vars(args), address=address, worker=worker, pool=pool, mode=mode)))
    tmp.replace(path)


def gpu_count(cfg):
    cuda = cfg["device"] == "cuda"
    module = "cupy" if cuda else "pyopencl"
    try:
        importlib.import_module("numpy")
        importlib.import_module(module)
    except ImportError:
        package = "cupy-cuda12x" if cuda else module
        subprocess.check_call([sys.executable, "-m", "pip", "install", "--upgrade", "pip"])
        subprocess.check_call([sys.executable, "-m", "pip", "install", "numpy", package])
    if cuda:
        import cupy
        return cupy.cuda.runtime.getDeviceCount()
    import pyopencl as cl
    name = (cfg["platform"] or "").lower()
    return sum(len(p.get_devices(device_type=cl.device_type.GPU))
               for p in cl.get_platforms() if name in p.name.lower())


def run(cfg, stats):
    stats.mkdir(parents=True, exist_ok=True)
    for old in stats.glob("gpu*.json"):
        old.unlink()
    fallback = False
    if cfg["device"] == "auto":
        cfg["device"] = "opencl"
        count = gpu_count(cfg)
        import pyopencl as cl
        devices = [d for p in cl.get_platforms() for d in p.get_devices(device_type=cl.device_type.GPU)]
        # Preserve explicit OpenCL numbering and mixed-vendor rigs.
        if (count and not cfg["platform"] and not cfg["gpus"] and
                all("nvidia" in d.vendor.lower() for d in devices)):
            try:
                if gpu_count(dict(cfg, device="cuda")) == count:
                    cfg["device"] = "cuda"
                    fallback = True
            except Exception as exc:
                print(f"CUDA unavailable, keeping OpenCL: {exc}")
    else:
        count = gpu_count(cfg)
    cards = cfg["gpus"] or list(range(count))
    if not cards or max(cards) >= count:
        sys.exit(f"Found {count} matching GPUs. Check drivers, --platform and --gpus")
    cmd = [sys.executable, "-u", str(Path(__file__).with_name("worker.py")), "--report-every", "15"]
    for key in ("address", "pool", "mode", "device", "platform", "batch"):
        if cfg[key] is not None:
            cmd.append(f"--{key}={cfg[key]}")
    if fallback:
        cmd.append("--fallback")
    workers = []
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        for card in cards:
            if stopping:
                break
            suffix = f"g{card}"
            name = cfg["worker"][:32-len(suffix)] + suffix
            print(f"Starting GPU {card} as {name}")
            workers.append(subprocess.Popen(cmd + [f"--worker={name}", "--gpu", str(card),
                                                   "--stats-file", str(stats / f"gpu{card}.json")]))
        while not stopping:
            for card, proc in zip(cards, workers):
                if proc.poll() is not None:
                    sys.exit(f"GPU {card} stopped with status {proc.returncode}. Restart required")
            time.sleep(0.5)
    finally:
        for proc in workers:
            proc.terminate()
        for proc in workers:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        for card in cards:
            file = stats / f"gpu{card}.json"
            if file.exists():
                file.unlink()


if __name__ == "__main__":
    config = Path(sys.argv[2])
    if sys.argv[1] == "configure":
        configure(config)
    elif sys.argv[1] == "run":
        run(json.loads(config.read_text()), Path(sys.argv[3]))
