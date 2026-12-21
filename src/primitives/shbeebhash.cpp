// Copyright (c) 2026 The Shbeeb Chain developers
// Distributed under the MIT software license, see the accompanying
// file COPYING or http://www.opensource.org/licenses/mit-license.php.

#include <primitives/shbeebhash.h>

#include <crypto/common.h>
#include <crypto/sha256.h>

#include <array>
#include <cassert>
#include <cstdint>
#include <cstring>
#include <vector>

#if defined(__SSE2__)
#include <emmintrin.h>
#endif

namespace {
constexpr size_t N{32}, K{512}, M{512};

void Sha256d(const unsigned char* data, size_t len, unsigned char out[CSHA256::OUTPUT_SIZE])
{
    unsigned char first[CSHA256::OUTPUT_SIZE];
    CSHA256().Write(data, len).Finalize(first);
    CSHA256().Write(first, sizeof(first)).Finalize(out);
}

//! Signed values in [-64, 63] from a 32-byte seed (SplitMix64 in counter mode).
void Expand(const unsigned char seed[32], int8_t* out, size_t count)
{
    const uint64_t s{ReadLE64(seed) ^ ReadLE64(seed + 8) ^ ReadLE64(seed + 16) ^ ReadLE64(seed + 24)};
    for (size_t i = 0; i * 8 < count; ++i) {
        uint64_t z{s + (i + 1) * 0x9E3779B97F4A7C15ULL};
        z = (z ^ (z >> 30)) * 0xBF58476D1CE4E5B9ULL;
        z = (z ^ (z >> 27)) * 0x94D049BB133111EBULL;
        z ^= z >> 31;
        for (size_t j = 0; j < 8 && i * 8 + j < count; ++j) {
            out[i * 8 + j] = static_cast<int8_t>(static_cast<int>((z >> (8 * j)) & 0x7F) - 64);
        }
    }
}

//! row += av * brow over M entries, modulo 2^16.
inline void AddScaledRow(uint16_t* row, const uint16_t* brow, uint16_t av)
{
#if defined(__SSE2__)
    const __m128i va{_mm_set1_epi16(static_cast<short>(av))};
    for (size_t j = 0; j < M; j += 8) {
        const __m128i vb{_mm_loadu_si128(reinterpret_cast<const __m128i*>(brow + j))};
        const __m128i vr{_mm_loadu_si128(reinterpret_cast<const __m128i*>(row + j))};
        _mm_storeu_si128(reinterpret_cast<__m128i*>(row + j), _mm_add_epi16(vr, _mm_mullo_epi16(va, vb)));
    }
#else
    for (size_t j = 0; j < M; ++j) row[j] = static_cast<uint16_t>(row[j] + uint32_t{av} * brow[j]);
#endif
}
} // namespace

uint256 ShbeebPowHash(std::span<const unsigned char> header)
{
    assert(header.size() == 80);
    unsigned char seed_a[32], seed_b[32];
    Sha256d(header.data(), 80, seed_a);
    Sha256d(header.data(), 76, seed_b);

    thread_local std::vector<int8_t> a(N * K), b(K * M);
    thread_local std::vector<uint16_t> bw(K * M), c(N * M);
    Expand(seed_a, a.data(), a.size());
    Expand(seed_b, b.data(), b.size());

    // C = A x B. Only the low byte of each entry is used, so 16-bit arithmetic that wraps around gives the
    // same result as exact integers, and lets the CPU do several entries at once.
    for (size_t i = 0; i < b.size(); ++i) bw[i] = static_cast<uint16_t>(b[i]);
    std::fill(c.begin(), c.end(), 0);
    for (size_t i = 0; i < N; ++i) {
        for (size_t k = 0; k < K; ++k) {
            AddScaledRow(c.data() + i * M, bw.data() + k * M, static_cast<uint16_t>(a[i * K + k]));
        }
    }

    std::array<unsigned char, N * M> low;
    for (size_t i = 0; i < N * M; ++i) low[i] = static_cast<unsigned char>(c[i] & 0xFF);
    unsigned char digest[32];
    CSHA256().Write(low.data(), low.size()).Finalize(digest);

    unsigned char buf[80 + 32];
    std::memcpy(buf, header.data(), 80);
    std::memcpy(buf + 80, digest, 32);
    unsigned char out[32];
    Sha256d(buf, sizeof(buf), out);
    return uint256{std::span<const unsigned char>{out, 32}};
}
