"""Reference ASERT (aserti3-2d) for Shbeeb Chain, matching src/pow.cpp CalculateASERT."""

POW_LIMIT = int("000fffff" + "f" * 56, 16)
SPACING = 120
HALF_LIFE = 2 * 60 * 60


def bits_to_target(bits):
    exp, mant = bits >> 24, bits & 0x7FFFFF
    return mant >> (8 * (3 - exp)) if exp <= 3 else mant << (8 * (exp - 3))


def target_to_bits(t):
    size = (t.bit_length() + 7) // 8
    mant = t << (8 * (3 - size)) if size <= 3 else t >> (8 * (size - 3))
    if mant & 0x800000:
        mant >>= 8
        size += 1
    return (size << 24) | mant


def asert(ref_target, time_diff, height_diff, pow_limit=None, spacing=SPACING, half_life=HALF_LIFE):
    pow_limit = POW_LIMIT if pow_limit is None else pow_limit
    drift = max(-(1 << 40), min(1 << 40, time_diff - spacing * (height_diff + 1)))
    num = drift * 65536
    exponent = abs(num) // half_life * (1 if num >= 0 else -1)  # C++ truncates toward zero
    shifts = exponent >> 16
    frac = exponent & 0xFFFF
    factor = 65536 + ((195766423245049 * frac + 971821376 * frac**2 + 5127 * frac**3 + (1 << 47)) >> 48)
    if ref_target.bit_length() > 238:
        nxt = ((ref_target >> 16) * factor) & ((1 << 256) - 1)
    else:
        nxt = ref_target * factor
        shifts -= 16
    if shifts < 0:
        nxt >>= -shifts
    elif shifts > 0:
        if nxt.bit_length() + shifts > 256:
            return pow_limit
        nxt <<= shifts
    if nxt == 0:
        return 1
    return min(nxt, pow_limit)


def next_bits(chain, anchor_height=0):
    """chain: list of (time, bits) from genesis to the tip. Returns bits for the next block."""
    anchor_time, anchor_bits = chain[anchor_height]
    parent_time = chain[anchor_height - 1][0] if anchor_height > 0 else anchor_time - SPACING
    tip = len(chain) - 1
    return target_to_bits(asert(bits_to_target(anchor_bits), chain[tip][0] - parent_time, tip - anchor_height))


if __name__ == "__main__":
    ref = POW_LIMIT >> 4
    for drift_blocks in (-120, -60, -1, 0, 1, 60, 120):
        t = asert(ref, SPACING * (11 + drift_blocks), 10)
        print(f"{drift_blocks:+4d} blocks of drift -> target x{t / ref:.4f}")
