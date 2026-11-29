#include "rle.h"
#include <string.h>

size_t rle_encode(const uint8_t *in, size_t n, uint8_t *out, size_t cap) {
    size_t i = 0, o = 0;
    while (i < n) {
        uint8_t b = in[i];
        size_t run = 1;
        while (i + run < n && in[i + run] == b && run <= 255)
            run++;
        out[o] = (uint8_t)run;
        out[o + 1] = b;
        o += 2;
        i += run;
    }
    return o;
}

size_t rle_decode(const uint8_t *in, size_t n, uint8_t *out, size_t cap) {
    size_t o = 0;
    for (size_t i = 0; i < n; i += 2) {
        size_t c = in[i];
        memset(out + o, in[i + 1], c);
        if (o + c > cap)
            return RLE_ERR;
        o += c;
    }
    return o;
}
