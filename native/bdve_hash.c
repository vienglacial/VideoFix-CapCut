/* Fast search for a BDVE Type 1 profile: SHA-256(step, length, key) == target.
 *
 * Optional helper for VideoFix CapCut. The Python code does the same search
 * with hashlib when this library is missing or fails its self-test; this one
 * only makes long searches quick (SHA extensions when the CPU has them).
 *
 * The message is always 9 bytes - step and length as big-endian 32-bit
 * numbers, then the key byte - so it fills one padded block:
 *   W0 = step, W1 = length, W2 = key<<24 | 0x80<<16, W3..W14 = 0, W15 = 72.
 *
 * Build (any C compiler; this is what packaging/build_native.py runs):
 *   zig cc -O3 -s -shared -nostdlib -ffreestanding -target x86_64-windows-gnu -o bdve_hash.dll bdve_hash.c
 *
 * No allocation, no global state that changes after the first call, no I/O.
 */
#include <stdint.h>

#if defined(_WIN32)
#define EXPORT __declspec(dllexport)
/* Built without the C runtime (nothing here needs it), so the library has its own entry point. */
int __stdcall DllMainCRTStartup(void *instance, unsigned long reason, void *reserved)
{
    (void)instance;
    (void)reason;
    (void)reserved;
    return 1;
}
#else
#define EXPORT __attribute__((visibility("default")))
#endif

static const uint32_t K[64] = {
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2};

static const uint32_t IV[8] = {
    0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19};

#define ROTR(x, n) (((x) >> (n)) | ((x) << (32 - (n))))

/* Portable SHA-256 of the one block; out = the 8 digest words. */
static void digest_plain(uint32_t step, uint32_t length, uint32_t key, uint32_t out[8])
{
    uint32_t w[64], s[8], t1, t2;
    int i;
    w[0] = step;
    w[1] = length;
    w[2] = (key << 24) | 0x00800000u;
    for (i = 3; i < 15; i++)
        w[i] = 0;
    w[15] = 72;
    for (i = 16; i < 64; i++) {
        uint32_t a = w[i - 15], b = w[i - 2];
        w[i] = w[i - 16] + (ROTR(a, 7) ^ ROTR(a, 18) ^ (a >> 3)) + w[i - 7] + (ROTR(b, 17) ^ ROTR(b, 19) ^ (b >> 10));
    }
    for (i = 0; i < 8; i++)
        s[i] = IV[i];
    for (i = 0; i < 64; i++) {
        t1 = s[7] + (ROTR(s[4], 6) ^ ROTR(s[4], 11) ^ ROTR(s[4], 25)) + ((s[4] & s[5]) ^ (~s[4] & s[6])) + K[i] + w[i];
        t2 = (ROTR(s[0], 2) ^ ROTR(s[0], 13) ^ ROTR(s[0], 22)) + ((s[0] & s[1]) ^ (s[0] & s[2]) ^ (s[1] & s[2]));
        s[7] = s[6]; s[6] = s[5]; s[5] = s[4]; s[4] = s[3] + t1;
        s[3] = s[2]; s[2] = s[1]; s[1] = s[0]; s[0] = t1 + t2;
    }
    for (i = 0; i < 8; i++)
        out[i] = s[i] + IV[i];
}

#if defined(__x86_64__) || defined(_M_X64)
#include <immintrin.h>
#include <cpuid.h>
#define HAVE_X86 1

__attribute__((target("sha,sse4.1,ssse3")))
static void digest_sha(uint32_t step, uint32_t length, uint32_t key, uint32_t out[8])
{
    __m128i m[4], s0, s1, t;
    int g;
    t = _mm_shuffle_epi32(_mm_loadu_si128((const __m128i *)&IV[0]), 0xB1);  /* CDAB */
    s1 = _mm_shuffle_epi32(_mm_loadu_si128((const __m128i *)&IV[4]), 0x1B); /* EFGH */
    s0 = _mm_alignr_epi8(t, s1, 8);                                         /* ABEF */
    s1 = _mm_blend_epi16(s1, t, 0xF0);                                      /* CDGH */
    m[0] = _mm_set_epi32(0, (int)((key << 24) | 0x00800000u), (int)length, (int)step);
    m[1] = _mm_setzero_si128();
    m[2] = _mm_setzero_si128();
    m[3] = _mm_set_epi32(72, 0, 0, 0);
    for (g = 0; g < 16; g++) {
        if (g >= 4) {
            t = _mm_sha256msg1_epu32(m[g & 3], m[(g + 1) & 3]);
            t = _mm_add_epi32(t, _mm_alignr_epi8(m[(g + 3) & 3], m[(g + 2) & 3], 4));
            m[g & 3] = _mm_sha256msg2_epu32(t, m[(g + 3) & 3]);
        }
        t = _mm_add_epi32(m[g & 3], _mm_loadu_si128((const __m128i *)&K[4 * g]));
        s1 = _mm_sha256rnds2_epu32(s1, s0, t);
        t = _mm_shuffle_epi32(t, 0x0E);
        s0 = _mm_sha256rnds2_epu32(s0, s1, t);
    }
    t = _mm_shuffle_epi32(s0, 0x1B);        /* FEBA */
    s1 = _mm_shuffle_epi32(s1, 0xB1);       /* DCHG */
    s0 = _mm_blend_epi16(t, s1, 0xF0);      /* DCBA */
    s1 = _mm_alignr_epi8(s1, t, 8);         /* HGFE */
    s0 = _mm_add_epi32(s0, _mm_loadu_si128((const __m128i *)&IV[0]));
    s1 = _mm_add_epi32(s1, _mm_loadu_si128((const __m128i *)&IV[4]));
    _mm_storeu_si128((__m128i *)&out[0], s0);
    _mm_storeu_si128((__m128i *)&out[4], s1);
}

static int cpu_has_sha(void)
{
    static int known = -1; /* the same answer every time, so a race only repeats the question */
    unsigned int a, b, c, d;
    if (known < 0) {
        int has = 0;
        if (__get_cpuid(1, &a, &b, &c, &d) && (c & (1u << 9)) && (c & (1u << 19)) /* SSSE3 and SSE4.1 */
            && __get_cpuid_count(7, 0, &a, &b, &c, &d))
            has = (b >> 29) & 1;
        known = has;
    }
    return known;
}
#endif

typedef void (*digest_fn)(uint32_t, uint32_t, uint32_t, uint32_t *);

static digest_fn pick(int mode)
{
#ifdef HAVE_X86
    if (mode == 2 || (mode == 0 && cpu_has_sha()))
        return digest_sha;
#endif
    (void)mode;
    return digest_plain;
}

/* 1 when the CPU has the SHA extensions this library can use. */
EXPORT int bdve_fast(void)
{
#ifdef HAVE_X86
    return cpu_has_sha();
#else
    return 0;
#endif
}

/* The digest of one profile as 32 bytes. mode: 0 = as the searches run, 1 = portable code, 2 = SHA extensions
 * (only when bdve_fast() is 1). For the self-test on the Python side. */
EXPORT void bdve_digest(uint32_t step, uint32_t length, uint32_t key, int mode, uint8_t *out)
{
    uint32_t words[8];
    int i;
    pick(mode)(step, length, key, words);
    for (i = 0; i < 8; i++) {
        out[4 * i] = (uint8_t)(words[i] >> 24);
        out[4 * i + 1] = (uint8_t)(words[i] >> 16);
        out[4 * i + 2] = (uint8_t)(words[i] >> 8);
        out[4 * i + 3] = (uint8_t)words[i];
    }
}

static void target_words(const uint8_t *target, uint32_t words[8])
{
    int i;
    for (i = 0; i < 8; i++)
        words[i] = ((uint32_t)target[4 * i] << 24) | ((uint32_t)target[4 * i + 1] << 16) |
                   ((uint32_t)target[4 * i + 2] << 8) | target[4 * i + 3];
}

static int same(const uint32_t *a, const uint32_t *b)
{
    int i;
    if (a[0] != b[0])
        return 0;
    for (i = 1; i < 8; i++)
        if (a[i] != b[i])
            return 0;
    return 1;
}

/* Every step in [first, last] with each of the `count` lengths. Returns 1 and fills found[0] = step,
 * found[1] = length on a match, 0 when there is none, -1 when *stop became non-zero meanwhile. */
EXPORT int bdve_search(uint32_t first, uint32_t last, const uint32_t *lengths, uint32_t count, uint32_t key,
                       const uint8_t *target, uint32_t *found, const volatile int32_t *stop)
{
    digest_fn digest = pick(0);
    uint32_t want[8], got[8], step, index;
    target_words(target, want);
    for (step = first;; step++) {
        if (stop && *stop)
            return -1;
        for (index = 0; index < count; index++) {
            digest(step, lengths[index], key, got);
            if (same(got, want)) {
                found[0] = step;
                found[1] = lengths[index];
                return 1;
            }
        }
        if (step == last)
            return 0;
    }
}

/* One step with every length in [low, high]. Returns the matching length, or 0 when there is none. */
EXPORT uint32_t bdve_range(uint32_t step, uint32_t low, uint32_t high, uint32_t key, const uint8_t *target)
{
    digest_fn digest = pick(0);
    uint32_t want[8], got[8], length;
    target_words(target, want);
    for (length = low;; length++) {
        digest(step, length, key, got);
        if (same(got, want))
            return length;
        if (length == high)
            return 0;
    }
}
