#!/usr/bin/env python3
"""Turns the miners' stats files into HiveOS's khs and stats JSON (line 1: khs, line 2: stats).

Only the system python3 is used here (no numpy), and anything missing just yields zeros."""
import glob, json, os, sys, time

stats_dir, gpu_stats_path, version = sys.argv[1], sys.argv[2], sys.argv[3]
now = time.time()
miners = []
for path in sorted(glob.glob(os.path.join(stats_dir, "gpu*.json")), key=lambda p: int("".join(c for c in os.path.basename(p) if c.isdigit()) or 0)):
    try:
        d = json.load(open(path))
    except (OSError, ValueError):
        continue
    if now - d.get("updated", 0) > 120:   # that miner stopped reporting
        d["hashrate"] = 0
    miners.append(d)

# temperatures and fans from HiveOS's own GPU list, matched by PCI bus number
temps, fans, gpu_bus = {}, {}, {}
try:
    g = json.load(open(gpu_stats_path))
    for i, bus in enumerate(g.get("busids", [])):
        try:
            n = int(bus.split(":")[0], 16)
        except ValueError:
            continue
        temps[n] = int(g["temp"][i]); fans[n] = int(g["fan"][i])
except (OSError, ValueError, KeyError, IndexError):
    pass

hs = [round(m.get("hashrate", 0)) for m in miners]
bus = [m.get("bus") for m in miners]
out = {
    "hs": hs,
    "hs_units": "hs",
    "temp": [temps.get(b, 0) for b in bus],
    "fan": [fans.get(b, 0) for b in bus],
    "uptime": max([m.get("uptime", 0) for m in miners] or [0]),
    "ver": version,
    "ar": [sum(m.get("shares", 0) for m in miners), sum(m.get("rejected", 0) for m in miners)],
    "algo": "shbeebhash",
}
if all(b is not None for b in bus) and bus:
    out["bus_numbers"] = bus
print(round(sum(hs) / 1000, 3))
print(json.dumps(out, separators=(",", ":")))
