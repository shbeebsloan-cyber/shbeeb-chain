// ShbeebHash v1 "turbo" engine for NVIDIA cards with int8 tensor cores (compute capability 8.0+:
// RTX 30/40/50, A-series, L4, L40S, A100, H100, Blackwell). Compiled at run time by CuPy (NVRTC); needs no
// CUDA headers because the tensor-core instruction is written as inline PTX.
//
// Why it is faster than the stock CUDA engine (shbeebhash.cl + cuBLAS SGEMM):
//   1. ShbeebHash only keeps the LOW BYTE of every C value, so C only matters mod 256. Inputs are in
//      [-64, 63], so they are exact int8, and an int8 x int8 -> int32 tensor-core product gives exactly the
//      right low byte. Int8 tensor cores run 8-30x the float32 rate the stock engine uses.
//   2. The A tables are never written to memory: each GEMM tile makes its slice of A straight from the
//      nonce's 64-bit seed (SplitMix64) into shared memory. The stock engine writes and reads 64 KB of
//      float A per guess.
//   3. The GEMM writes 1 byte per result (16 KB per guess) instead of a 4-byte float (64 KB), and batches are
//      split into chunks small enough to stay in the L2 cache between the GEMM and the SHA-256 pass.
//   4. The SHA-256 pass reads 16 bytes per load instead of 1 float per byte, and runs on a second stream
//      so it overlaps the next chunk's GEMM.
//
// Kernels (all "extern C"):
//   seeds   one thread per nonce: seedA = SHA256d(header) folded to 64 bits (as the reference)
//   gemm_tc 256 threads make a 128x128 tile of C = A x B with mma.sync m16n8k32 s8, keep low bytes
//   finish  one thread per nonce: digest = SHA256(low bytes), pow = SHA256d(header || digest), compare

typedef unsigned int uint;
typedef unsigned long long u64;
typedef unsigned char uchar;
typedef unsigned short ushort;

#define NROWS 32
#define KDIM 512
#define MDIM 512
#define LOWBYTES (NROWS * MDIM)  // 16384 low bytes per nonce

__constant__ uint SHA_K[64] = {
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2};

__device__ __forceinline__ uint rotr(uint x, int n) { return __funnelshift_r(x, x, n); }
__device__ __forceinline__ uint bswap32(uint x) { return __byte_perm(x, 0, 0x0123); }

__device__ __forceinline__ void sha_init(uint *s) {
    s[0] = 0x6a09e667; s[1] = 0xbb67ae85; s[2] = 0x3c6ef372; s[3] = 0xa54ff53a;
    s[4] = 0x510e527f; s[5] = 0x9b05688c; s[6] = 0x1f83d9ab; s[7] = 0x5be0cd19;
}

// One compression. w: 16 big-endian message words (used as the rolling schedule, overwritten).
__device__ __forceinline__ void sha_block(uint *s, uint *w) {
    uint a = s[0], b = s[1], c = s[2], d = s[3], e = s[4], f = s[5], g = s[6], h = s[7];
    #pragma unroll
    for (int i = 0; i < 64; i++) {
        uint wi;
        if (i < 16) {
            wi = w[i];
        } else {
            uint w15 = w[(i - 15) & 15], w2 = w[(i - 2) & 15];
            uint s0 = rotr(w15, 7) ^ rotr(w15, 18) ^ (w15 >> 3);
            uint s1 = rotr(w2, 17) ^ rotr(w2, 19) ^ (w2 >> 10);
            wi = w[i & 15] = w[i & 15] + s0 + w[(i - 7) & 15] + s1;
        }
        uint S1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
        uint ch = (e & f) ^ (~e & g);
        uint t1 = h + S1 + ch + SHA_K[i] + wi;
        uint S0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
        uint mj = (a & b) ^ (a & c) ^ (b & c);
        h = g; g = f; f = e; e = d + t1; d = c; c = b; b = a; a = t1 + S0 + mj;
    }
    s[0] += a; s[1] += b; s[2] += c; s[3] += d; s[4] += e; s[5] += f; s[6] += g; s[7] += h;
}

// SHA256 of a 32-byte message given as 8 big-endian words
__device__ __forceinline__ void sha_32(const uint *in, uint *out) {
    uint w[16];
    #pragma unroll
    for (int i = 0; i < 8; i++) w[i] = in[i];
    w[8] = 0x80000000;
    #pragma unroll
    for (int i = 9; i < 15; i++) w[i] = 0;
    w[15] = 256;
    sha_init(out);
    sha_block(out, w);
}

__device__ __forceinline__ void header_words(const uchar *prefix, uint nonce, uint *hw) {
    #pragma unroll
    for (int i = 0; i < 19; i++)
        hw[i] = ((uint)prefix[4 * i] << 24) | ((uint)prefix[4 * i + 1] << 16) | ((uint)prefix[4 * i + 2] << 8) | prefix[4 * i + 3];
    hw[19] = bswap32(nonce);
}

extern "C" __global__ void seeds(const uchar *prefix, uint start, u64 *seed_out, uint count) {
    uint n = blockIdx.x * blockDim.x + threadIdx.x;
    if (n >= count) return;
    uint hw[20], s1[8], s2[8], w[16];
    header_words(prefix, start + n, hw);
    sha_init(s1);
    #pragma unroll
    for (int i = 0; i < 16; i++) w[i] = hw[i];
    sha_block(s1, w);
    #pragma unroll
    for (int i = 0; i < 4; i++) w[i] = hw[16 + i];
    w[4] = 0x80000000;
    #pragma unroll
    for (int i = 5; i < 15; i++) w[i] = 0;
    w[15] = 80 * 8;
    sha_block(s1, w);
    sha_32(s1, s2);
    u64 v = 0;
    #pragma unroll
    for (int q = 0; q < 4; q++) v ^= (u64)bswap32(s2[2 * q]) | ((u64)bswap32(s2[2 * q + 1]) << 32);
    seed_out[n] = v;
}

// 8 table values of word w (values w*8 .. w*8+7) packed as int8 bytes, little-endian.
__device__ __forceinline__ u64 splitmix_word(u64 seed, uint w) {
    u64 z = seed + (u64)(w + 1) * 0x9E3779B97F4A7C15ULL;
    z = (z ^ (z >> 30)) * 0xBF58476D1CE4E5B9ULL;
    z = (z ^ (z >> 27)) * 0x94D049BB133111EBULL;
    z ^= z >> 31;
    // per byte: (b & 0x7F) - 64 as int8, without borrows between bytes
    u64 x = z & 0x7F7F7F7F7F7F7F7FULL;
    return ((x | 0x8080808080808080ULL) - 0x4040404040404040ULL) ^ 0x8080808080808080ULL;
}

__device__ __forceinline__ void mma_s8(int *c, const uint *a, const uint *b) {
    asm volatile(
        "mma.sync.aligned.m16n8k32.row.col.s32.s8.s8.s32 "
        "{%0,%1,%2,%3}, {%4,%5,%6,%7}, {%8,%9}, {%0,%1,%2,%3};\n"
        : "+r"(c[0]), "+r"(c[1]), "+r"(c[2]), "+r"(c[3])
        : "r"(a[0]), "r"(a[1]), "r"(a[2]), "r"(a[3]), "r"(b[0]), "r"(b[1]));
}

#define BM 128   // rows per block tile (= 4 nonces)
#define BN 128   // columns per block tile
#define BK 64    // k per shared-memory stage
#define LDS 80   // bytes per shared row: 64 + 16 padding, makes fragment reads bank-conflict free

// seeds: one 64-bit seed per nonce of this chunk. Bt: B transposed (512 n x 512 k, int8).
// L: low bytes, row-major (chunk*32 rows x 512). grid = (512/BN, chunk*32/BM), block = 256.
extern "C" __global__ void __launch_bounds__(256)
gemm_tc(const u64 *__restrict__ seeds_in, const uchar *__restrict__ Bt, uchar *__restrict__ L) {
    __shared__ __align__(16) uchar As[BM * LDS];
    __shared__ __align__(16) uchar Bs[BN * LDS];
    const int tid = threadIdx.x, lane = tid & 31, warp = tid >> 5;
    const int wm = warp >> 2, wn = warp & 3;  // warp tile: 64 rows x 32 cols
    const int g = lane >> 2, t = lane & 3;
    const int row0 = blockIdx.y * BM, col0 = blockIdx.x * BN;

    // A generation: thread makes word kw (8 k-values) of row i=tid>>3 for each of the tile's 4 nonces.
    const int ai = tid >> 3, akw = tid & 7;
    u64 seed[4];
    #pragma unroll
    for (int q = 0; q < 4; q++) seed[q] = seeds_in[row0 / NROWS + q];
    // B loading: two 16-byte pieces per thread per stage
    const int bn0 = tid >> 2, bc = (tid & 3) * 16;

    int acc[4][4][4];
    #pragma unroll
    for (int mi = 0; mi < 4; mi++)
        #pragma unroll
        for (int ni = 0; ni < 4; ni++)
            #pragma unroll
            for (int r = 0; r < 4; r++) acc[mi][ni][r] = 0;

    for (int kt = 0; kt < KDIM; kt += BK) {
        const uint w = ai * (KDIM / 8) + kt / 8 + akw;
        #pragma unroll
        for (int q = 0; q < 4; q++)
            *(u64 *)&As[(ai + NROWS * q) * LDS + akw * 8] = splitmix_word(seed[q], w);
        #pragma unroll
        for (int p = 0; p < 2; p++) {
            const int n = bn0 + 64 * p;
            *(uint4 *)&Bs[n * LDS + bc] = *(const uint4 *)&Bt[(size_t)(col0 + n) * KDIM + kt + bc];
        }
        __syncthreads();
        #pragma unroll
        for (int ks = 0; ks < BK; ks += 32) {
            uint a[4][4], b[4][2];
            #pragma unroll
            for (int mi = 0; mi < 4; mi++) {
                const int r = wm * 64 + mi * 16 + g;
                a[mi][0] = *(const uint *)&As[r * LDS + ks + t * 4];
                a[mi][1] = *(const uint *)&As[(r + 8) * LDS + ks + t * 4];
                a[mi][2] = *(const uint *)&As[r * LDS + ks + 16 + t * 4];
                a[mi][3] = *(const uint *)&As[(r + 8) * LDS + ks + 16 + t * 4];
            }
            #pragma unroll
            for (int ni = 0; ni < 4; ni++) {
                const int n = wn * 32 + ni * 8 + g;
                b[ni][0] = *(const uint *)&Bs[n * LDS + ks + t * 4];
                b[ni][1] = *(const uint *)&Bs[n * LDS + ks + 16 + t * 4];
            }
            #pragma unroll
            for (int mi = 0; mi < 4; mi++)
                #pragma unroll
                for (int ni = 0; ni < 4; ni++) mma_s8(acc[mi][ni], a[mi], b[ni]);
        }
        __syncthreads();
    }

    #pragma unroll
    for (int mi = 0; mi < 4; mi++) {
        const size_t r = row0 + wm * 64 + mi * 16 + g;
        #pragma unroll
        for (int ni = 0; ni < 4; ni++) {
            const int c = col0 + wn * 32 + ni * 8 + t * 2;
            const int *v = acc[mi][ni];
            *(ushort *)&L[r * MDIM + c] = (ushort)((v[0] & 0xFF) | ((v[1] & 0xFF) << 8));
            *(ushort *)&L[(r + 8) * MDIM + c] = (ushort)((v[2] & 0xFF) | ((v[3] & 0xFF) << 8));
        }
    }
}

// start: nonce of this chunk's first entry; off: index of that entry within the whole batch.
// found[0] = 1 + lowest winning batch index (start it at 0xffffffff). target: 32 bytes little-endian.
extern "C" __global__ void finish(const uchar *prefix, uint start, const uchar *L, const uchar *target,
                                  uint *found, uchar *all_hashes, uint keep_hashes, uint count, uint off) {
    uint n = blockIdx.x * blockDim.x + threadIdx.x;
    if (n >= count) return;
    const uint4 *p = (const uint4 *)(L + (size_t)n * LOWBYTES);
    uint d[8], w[16];
    sha_init(d);
    for (int b = 0; b < LOWBYTES / 64; b++) {
        #pragma unroll
        for (int q = 0; q < 4; q++) {
            uint4 v = __ldg(p + b * 4 + q);
            w[4 * q] = bswap32(v.x); w[4 * q + 1] = bswap32(v.y);
            w[4 * q + 2] = bswap32(v.z); w[4 * q + 3] = bswap32(v.w);
        }
        sha_block(d, w);
    }
    w[0] = 0x80000000;
    #pragma unroll
    for (int i = 1; i < 15; i++) w[i] = 0;
    w[15] = LOWBYTES * 8;
    sha_block(d, w);

    uint hw[20], p1[8], p2[8];
    header_words(prefix, start + n, hw);
    sha_init(p1);
    #pragma unroll
    for (int i = 0; i < 16; i++) w[i] = hw[i];
    sha_block(p1, w);
    #pragma unroll
    for (int i = 0; i < 4; i++) w[i] = hw[16 + i];
    #pragma unroll
    for (int i = 0; i < 8; i++) w[4 + i] = d[i];
    w[12] = 0x80000000; w[13] = 0; w[14] = 0; w[15] = 112 * 8;
    sha_block(p1, w);
    sha_32(p1, p2);

    if (keep_hashes)
        for (int i = 0; i < 32; i++) all_hashes[(size_t)(off + n) * 32 + i] = (uchar)(p2[i >> 2] >> (24 - 8 * (i & 3)));
    int below = 1;
    for (int i = 31; i >= 0; i--) {
        uchar hb = (uchar)(p2[i >> 2] >> (24 - 8 * (i & 3)));
        uchar tb = target[i];
        if (hb < tb) { below = 1; break; }
        if (hb > tb) { below = 0; break; }
    }
    if (below) atomicMin(found, off + n + 1);
}
