"""Compare original and batched share collection on identical offline OpenCL work."""
import sys
import time
from pathlib import Path

sys.path[:0] = [str(Path("shbeeb").resolve()), str(Path("..").resolve())]
from worker import gm, search_batch

prefix = bytes(range(76))
size = 4096
target = (1 << 246) - 1
h = gm.OpenCLHasher(size)
gm.opencl_self_test(h)
h.set_template(prefix)

def measure(collect):
    hits = []
    start = 0
    began = time.perf_counter()
    while start < size * 8:
        count = min(size, size * 8 - start)
        if collect:
            done, batch = search_batch(h, prefix, start, count, target)
            hits.extend(batch)
            start += done
        else:
            solved = h.search(prefix, start, count, target)
            if solved:
                nonce = int.from_bytes(solved[76:], "little")
                hits.append(nonce)
                start = nonce + 1
            else:
                start += count
    print("batched" if collect else "original", len(hits), "shares", round(start/(time.perf_counter()-began)), "unique H/s")
    return hits

original = measure(False)
assert original and original == measure(True)
for n in original:
    assert int.from_bytes(gm.sh.pow_hash(prefix + n.to_bytes(4, "little")), "little") <= target
