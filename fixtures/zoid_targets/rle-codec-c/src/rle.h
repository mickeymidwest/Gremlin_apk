#ifndef RLE_H
#define RLE_H
#include <stddef.h>
#include <stdint.h>

#define RLE_ERR ((size_t)-1)

/* Encoding: a sequence of (count, byte) pairs with 1 <= count <= 255; longer
 * runs are split. Both functions write at most `cap` bytes and return the
 * number written, or RLE_ERR when:
 *   encode: the output does not fit in cap
 *   decode: n is odd (truncated stream), a count is 0, or the decoded data
 *           would not fit in cap (checked BEFORE writing; no size_t overflow) */
size_t rle_encode(const uint8_t *in, size_t n, uint8_t *out, size_t cap);
size_t rle_decode(const uint8_t *in, size_t n, uint8_t *out, size_t cap);
#endif
