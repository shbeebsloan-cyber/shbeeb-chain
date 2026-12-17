"""Select a verified engine and tune each GPU independently."""
import argparse
import gc
import os
import statistics
import struct
import time

import numpy as np
import gpu_miner as gm


def make_engine(args):
    if args.device == "cuda":
        from turbo import TurboCudaHasher
        engines = [(TurboCudaHasher, 131072), (gm.CudaHasher, 16384)]
    else:
        engines = [(gm.OpenCLHasher, 16384)]
    for cls, limit in engines:
        size = args.batch or limit
        while size >= 4:
            try:
                if cls is gm.OpenCLHasher:
                    h = cls(size, args.platform, args.gpu)
                else:
                    h = cls(size, args.gpu)
                gm.opencl_self_test(h)
                if hasattr(h, "chunk") and size > h.chunk:
                    prefix = bytes(range(76))
                    n = min(size, 2*h.chunk + 8)
                    hashes = h.pow_hashes(prefix, range(n))
                    for i in {0, h.chunk-1, h.chunk, n-1}:
                        if hashes[i] != gm.sh.pow_hash(prefix + struct.pack("<I", i)):
                            raise ValueError("multi-stream hash mismatch")
                print(f"{h.name} {getattr(h, 'engine', args.device)} self-test passed")
                return h
            except (Exception, SystemExit) as exc:
                print(f"{cls.__name__} batch {size} failed: {exc}")
                retry = not args.batch and ("memory" in str(exc).lower() or
                        "alloc" in str(exc).lower() or isinstance(exc, MemoryError))
            h = None
            gc.collect()
            if args.device == "cuda":
                import cupy
                cupy.get_default_memory_pool().free_all_blocks()
            if not retry or cls.__name__ == "TurboCudaHasher":
                break
            size //= 2
    raise SystemExit("No engine passed validation")


def tune(h):
    prefix = os.urandom(76)
    h.set_template(prefix)
    sizes = [s for s in (256, 512, 1024, 2048, 4096, 8192, 16384, 32768, 65536, 131072)
             if s <= h.batch] or [h.batch]
    h.search(prefix, 0, sizes[0], 0)
    rates = {}
    for size in sizes:
        samples = []
        for _ in range(3):
            start = time.perf_counter()
            total = 0
            while True:
                h.search(prefix, total, size, 0)
                total += size
                elapsed = time.perf_counter() - start
                if elapsed >= 0.09:
                    break
            samples.append(total / elapsed)
        rates[size] = statistics.median(samples)
        print(f"GPU tuning: batch {size} = {rates[size]:,.0f} H/s")
        if size / rates[size] >= 0.35:
            break
    best = max(rates, key=rates.get)
    print(f"Selected batch {best} on {h.name}")
    return best


def search_batch(h, prefix, start, count, target):
    """Read all winners only when a batch is likely to contain several."""
    if count * (target + 1) < 1 << 253:
        solved = h.search(prefix, start, count, target)
        if solved:
            nonce = int.from_bytes(solved[76:], "little")
            return nonce - start + 1, [nonce]
        return count, []
    done, first = h._run(start, count, target, True)
    if first == 0xffffffff:
        return done, []
    if hasattr(h, "cl"):
        raw = np.empty(done * 32, dtype=np.uint8)
        h.cl.enqueue_copy(h.q, raw, h.b_hashes)
    else:
        raw = h.d_hashes[:done * 32].get()
    rows = raw.reshape(-1, 32)
    possible = np.flatnonzero(rows[:, -1] <= target >> 248)
    return done, [start + int(i) for i in possible if int.from_bytes(rows[i], "little") <= target]


def mine(args, h, label):
    base = args.pool.rstrip("/")
    identity = dict(address=args.address, worker=args.worker, mode=args.mode)
    accepted = rejected = blocks = hashes = 0
    started = last = time.time()
    print(f"Mining {base} as {args.worker} ({args.mode}) on {label}")
    while True:
        work = gm.pool_post(base + "/api/work", identity)
        prefix = bytes.fromhex(work["prefix"])
        target = int(work["share_target"], 16)
        h.set_template(prefix)
        deadline = time.monotonic() + 15
        start = 0
        refresh = False
        while not refresh and time.monotonic() < deadline:
            count = min(args.batch, 2**32 - start)
            if count < 4:
                break
            done, hits = search_batch(h, prefix, start, count - count % 4, target)
            start += done
            hashes += done
            for nonce in hits:
                result = gm.pool_post(base + "/api/submit", dict(job=work["job"], nonce=nonce))
                if result.get("block"):
                    blocks += 1
                    print(f"Block found: {result['block']}")
                    refresh = True
                    break
                if result.get("ok"):
                    accepted += 1
                else:
                    error = str(result.get("error"))
                    if "stale" in error or "expired" in error:
                        refresh = True
                        break
                    rejected += 1
                    print(f"Rejected: {error}")
            now = time.time()
            if now - last >= args.report_every:
                rate = hashes / (now - last)
                print(f"{args.worker}: {rate:,.0f} H/s, {accepted} accepted, {rejected} rejected")
                gm.write_stats(args, h, label, rate, accepted, rejected, blocks, started)
                hashes, last = 0, now


def main():
    parser = argparse.ArgumentParser()
    for name in ("address", "pool", "worker", "device", "mode", "platform", "stats-file"):
        parser.add_argument("--" + name)
    for name in ("gpu", "batch", "report-every", "bench"):
        parser.add_argument("--" + name, type=int)
    parser.add_argument("--fallback", action="store_true")
    args = parser.parse_args()
    args.blocks = 0
    try:
        h = make_engine(args)
    except (Exception, SystemExit):
        if not args.fallback:
            raise
        print("Switching to OpenCL")
        args.device = "opencl"
        h = make_engine(args)
    args.batch = args.batch or tune(h)
    label = f"{args.device} {h.name}"
    if args.bench:
        return gm.bench(args, h, label)
    mine(args, h, label)


if __name__ == "__main__":
    main()
