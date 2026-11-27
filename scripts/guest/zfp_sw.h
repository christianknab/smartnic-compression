/*
 * Software version of the NIC's ZFP codec, bit-exact with the RTL
 * (nic-app/rtl/zfp_comp.sv / zfp_decomp.sv) via the Python model in
 * nic-app/tb/zfp_vectors.py. Used as the "CPU compression" baseline.
 *
 * Payload format is the same as the NIC's compressed UDP payload
 * (nic-app/rtl/zfp_tx_codec.v):
 *
 *   bytes 0-1  original payload length, big endian
 *   byte  2    W (bits per block of 4 floats: 21, 29 or 45)
 *   byte  3    format version (1)
 *   bytes 4-5  zero
 *   bytes 6-   the blocks, packed LSB first, last byte zero padded
 */
#ifndef ZFP_SW_H
#define ZFP_SW_H

#include <stddef.h>
#include <stdint.h>

#define ZFP_SW_HDR_BYTES 6
#define ZFP_SW_VERSION 1
#define ZFP_SW_MIN_PAYLOAD 16

/* 4 raw fp32 bit patterns (value 0 first) -> W-bit block */
uint64_t zfp_sw_encode_block(const uint32_t vals[4], int w);
/* W-bit block -> 4 raw fp32 bit patterns */
void zfp_sw_decode_block(uint64_t blk, int w, uint32_t out[4]);

/* Compressed size (header included) of a len-byte payload */
size_t zfp_sw_compressed_size(size_t len, int w);

/*
 * len must be a multiple of 4 and >= ZFP_SW_MIN_PAYLOAD (what the NIC
 * accepts). out needs zfp_sw_compressed_size(len, w) bytes. Returns the
 * compressed size, or 0 on bad arguments.
 */
size_t zfp_sw_compress(const uint8_t *in, size_t len, int w, uint8_t *out);

/*
 * Returns the original length written to out (out needs the original length
 * rounded up to 16 bytes), or 0 if in isn't a valid compressed payload.
 */
size_t zfp_sw_decompress(const uint8_t *in, size_t len, uint8_t *out, size_t out_cap);

#endif
