/*
 * Software ZFP codec, a line-by-line port of encode_block()/decode_block() in
 * nic-app/tb/zfp_vectors.py (which models the RTL bit for bit, quirks
 * included). Check with scripts/test_zfp_sw.py after changing either side.
 */
#include "zfp_sw.h"

#include <string.h>

#define HDR_BITS 13 /* exponent (8) + max_pos (5) */
#define MASK34 ((1ULL << 34) - 1)

static int zfp_mode(int w) { return w == 21 ? 0 : w == 29 ? 1 : w == 45 ? 2 : -1; }

static int bit_length(uint64_t x) { return x ? 64 - __builtin_clzll(x) : 0; }

/* wrap to a 34-bit two's complement value */
static int64_t wrap34(int64_t v)
{
    uint64_t u = (uint64_t)v & MASK34;
    return (u >> 33) ? (int64_t)u - (int64_t)(1ULL << 34) : (int64_t)u;
}

/* arithmetic shift right (floor), like Python's >> */
static int64_t asr(int64_t v, int n) { return v >= 0 ? v >> n : ~((~v) >> n); }

static int64_t div2_trunc34(int64_t v) { return v < 0 ? asr(wrap34(v + 1), 1) : v >> 1; }

uint64_t zfp_sw_encode_block(const uint32_t vals[4], int w)
{
    int mode = zfp_mode(w);

    /* stage 1: shared exponent and float -> fixed point */
    int emax = 0;
    for (int i = 0; i < 4; i++) {
        int e = (vals[i] >> 23) & 0xFF;
        if (e > emax)
            emax = e;
    }
    int64_t ints[4];
    for (int i = 0; i < 4; i++) {
        uint32_t v = vals[i];
        if ((v & 0x7FFFFFFFu) == 0) {
            ints[i] = 0;
            continue;
        }
        int e = (v >> 23) & 0xFF;
        int sh = emax - e;
        uint64_t m = (1ULL << 30) | ((uint64_t)(v & 0x7FFFFFu) << 7);
        int64_t mag = sh >= 64 ? 0 : (int64_t)(m >> sh);
        ints[i] = (v >> 31) ? -mag : mag;
    }

    /* stage 2: forward transform */
    int64_t s0 = ints[0] + ints[1], s1 = ints[2] + ints[3];
    int64_t d0 = ints[0] - ints[1], d1 = ints[2] - ints[3];
    int64_t coeffs[4] = {asr(s0 + s1, 2), asr(d0 + d1, 2), asr(s0 - s1, 2), asr(d0 - d1, 2)};

    /* stage 3: magnitudes and top bit plane */
    uint64_t mags[4], mx = 0;
    for (int c = 0; c < 4; c++) {
        int64_t a = coeffs[c] < 0 ? -coeffs[c] : coeffs[c];
        mags[c] = (uint64_t)a & 0x7FFFFFFFu;
        if (mags[c] > mx)
            mx = mags[c];
    }
    int max_pos = mx ? bit_length(mx) - 1 : 0;

    /* stage 4: bit-plane coding, LSB first */
    int budget = (8 << mode) & 0x3F;
    uint64_t stream = 0;
    int bit_idx = 0, budget_hit = 0;
    int emitted[4] = {0, 0, 0, 0};
    for (int index = max_pos; index >= 0; index--) {
        for (int c = 0; c < 4; c++) {
            if (!(bit_idx < budget && !budget_hit))
                continue;
            int bit = (mags[c] >> index) & 1;
            if (bit && !emitted[c]) {
                if (bit_idx + 2 <= budget && bit_idx <= 30) {
                    emitted[c] = 1;
                    stream |= 1ULL << bit_idx;
                    stream |= (uint64_t)(coeffs[c] < 0) << (bit_idx + 1);
                    bit_idx += 2;
                } else {
                    budget_hit = 1;
                }
            } else if (bit_idx < 32) {
                stream |= (uint64_t)bit << bit_idx;
                bit_idx++;
            }
        }
    }

    int sb = w - HDR_BITS;
    return ((stream & ((1ULL << sb) - 1)) << HDR_BITS) | ((uint64_t)max_pos << 8) | (uint64_t)emax;
}

void zfp_sw_decode_block(uint64_t blk, int w, uint32_t out[4])
{
    int mode = zfp_mode(w);
    int emax = blk & 0xFF;
    int max_pos = (blk >> 8) & 0x1F;
    uint64_t stream = (blk >> HDR_BITS) & 0xFFFFFFFFu;

    /* stage 1: bit-plane decode */
    int budget = 8 << mode;
    int64_t coeffs[4] = {0, 0, 0, 0};
    int signs[4] = {0, 0, 0, 0}, found[4] = {0, 0, 0, 0};
    int bit_idx = 0, budget_hit = 0;
    for (int index = max_pos; index >= 0; index--) {
        for (int c = 0; c < 4; c++) {
            int used = bit_idx;
            if (!(used < budget && !budget_hit))
                continue;
            int bit = bit_idx < 64 ? (stream >> bit_idx) & 1 : 0;
            if (bit && !found[c]) {
                if (used + 2 <= budget) {
                    found[c] = 1;
                    coeffs[c] |= 1LL << index;
                    signs[c] = bit_idx + 1 < 64 ? (stream >> (bit_idx + 1)) & 1 : 0;
                    bit_idx += 2;
                } else {
                    budget_hit = 1;
                }
            } else {
                coeffs[c] |= (int64_t)bit << index;
                bit_idx++;
            }
        }
    }

    /* stage 2: signs, undo >> 2, first inverse butterfly (34-bit arithmetic) */
    int64_t cv[4];
    for (int c = 0; c < 4; c++)
        cv[c] = wrap34(wrap34(signs[c] ? -coeffs[c] : coeffs[c]) * 4);
    int64_t s[2] = {div2_trunc34(wrap34(cv[0] + cv[2])), div2_trunc34(wrap34(cv[0] - cv[2]))};
    int64_t d[2] = {div2_trunc34(wrap34(cv[1] + cv[3])), div2_trunc34(wrap34(cv[1] - cv[3]))};

    /* stage 3: second inverse butterfly */
    int64_t xs[4] = {div2_trunc34(wrap34(s[0] + d[0])), div2_trunc34(wrap34(s[0] - d[0])),
                     div2_trunc34(wrap34(s[1] + d[1])), div2_trunc34(wrap34(s[1] - d[1]))};

    /* stage 4: fixed point -> IEEE 754 */
    for (int i = 0; i < 4; i++) {
        int64_t x = xs[i];
        uint32_t sign = x < 0;
        uint64_t mag = (uint64_t)(sign ? -x : x) & 0x7FFFFFFFu;
        if (mag == 0 || emax == 0) {
            out[i] = 0;
            continue;
        }
        int pos = bit_length(mag) - 1;
        int true_exp = emax + pos - 30;
        uint32_t exp = true_exp <= 0 ? 0 : true_exp >= 255 ? 255 : (uint32_t)true_exp;
        uint64_t shifted = pos >= 23 ? mag >> (pos - 23) : (mag << (23 - pos)) & 0x7FFFFFFFu;
        out[i] = (sign << 31) | (exp << 23) | (uint32_t)(shifted & 0x7FFFFFu);
    }
}

static size_t n_blocks(size_t len) { return (len + 15) / 16; }

static size_t packed_bytes(size_t len, int w) { return (n_blocks(len) * (size_t)w + 7) / 8; }

size_t zfp_sw_compressed_size(size_t len, int w)
{
    return ZFP_SW_HDR_BYTES + packed_bytes(len, w);
}

static uint32_t load32(const uint8_t *p)
{
    uint32_t v;
    memcpy(&v, p, 4); /* little-endian host, like the wire format */
    return v;
}

size_t zfp_sw_compress(const uint8_t *in, size_t len, int w, uint8_t *out)
{
    if (zfp_mode(w) < 0 || len % 4 || len < ZFP_SW_MIN_PAYLOAD || len > 0xFFFF)
        return 0;
    out[0] = len >> 8;
    out[1] = len & 0xFF;
    out[2] = (uint8_t)w;
    out[3] = ZFP_SW_VERSION;
    out[4] = out[5] = 0;

    uint8_t *p = out + ZFP_SW_HDR_BYTES;
    uint64_t acc = 0;
    int nacc = 0;
    size_t nb = n_blocks(len);
    for (size_t b = 0; b < nb; b++) {
        uint32_t vals[4] = {0, 0, 0, 0}; /* partial last block: zero padded */
        for (int i = 0; i < 4; i++) {
            size_t off = b * 16 + (size_t)i * 4;
            if (off < len)
                vals[i] = load32(in + off);
        }
        acc |= zfp_sw_encode_block(vals, w) << nacc;
        nacc += w;
        while (nacc >= 8) {
            *p++ = acc & 0xFF;
            acc >>= 8;
            nacc -= 8;
        }
    }
    if (nacc > 0)
        *p++ = acc & 0xFF;
    return (size_t)(p - out);
}

size_t zfp_sw_decompress(const uint8_t *in, size_t len, uint8_t *out, size_t out_cap)
{
    if (len < ZFP_SW_HDR_BYTES)
        return 0;
    size_t orig = ((size_t)in[0] << 8) | in[1];
    int w = in[2];
    if (zfp_mode(w) < 0 || in[3] != ZFP_SW_VERSION || orig % 4 || orig < ZFP_SW_MIN_PAYLOAD ||
        len != zfp_sw_compressed_size(orig, w) || n_blocks(orig) * 16 > out_cap)
        return 0;

    const uint8_t *p = in + ZFP_SW_HDR_BYTES;
    const uint8_t *end = in + len;
    uint64_t acc = 0;
    int nacc = 0;
    uint64_t wmask = (1ULL << w) - 1;
    size_t nb = n_blocks(orig);
    for (size_t b = 0; b < nb; b++) {
        while (nacc < w) {
            acc |= (uint64_t)(p < end ? *p++ : 0) << nacc;
            nacc += 8;
        }
        uint32_t vals[4];
        zfp_sw_decode_block(acc & wmask, w, vals);
        acc >>= w;
        nacc -= w;
        memcpy(out + b * 16, vals, 16);
    }
    return orig;
}
