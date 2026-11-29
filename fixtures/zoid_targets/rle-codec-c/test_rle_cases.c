#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#define CHECK(cond) do { if (!(cond)) { printf("CHECK failed %s:%d: %s\n", __FILE__, __LINE__, #cond); return 1; } } while (0)
#include "rle.h"

static uint32_t seed = 12345u;
static uint32_t lcg(void) { seed = seed * 1103515245u + 12345u; return seed >> 8; }

static int case_basic(void) {
    const uint8_t in[] = {'a', 'a', 'a', 'b', 'c', 'c'};
    uint8_t *out = malloc(6);
    CHECK(rle_encode(in, 6, out, 6) == 6);
    CHECK(out[0] == 3 && out[1] == 'a' && out[2] == 1 && out[3] == 'b' && out[4] == 2 && out[5] == 'c');
    CHECK(rle_encode(in, 6, out, 5) == RLE_ERR);   /* doesn't fit -> error, no OOB write */
    CHECK(rle_encode(in, 0, out, 0) == 0);
    free(out);
    return 0;
}

static int case_long_runs_split_at_255(void) {
    uint8_t *in = malloc(600), *enc = malloc(6), *dec = malloc(600);
    memset(in, 'z', 600);
    CHECK(rle_encode(in, 600, enc, 6) == 6);
    CHECK(enc[0] == 255 && enc[2] == 255 && enc[4] == 90);
    CHECK(rle_decode(enc, 6, dec, 600) == 600 && !memcmp(in, dec, 600));
    free(in); free(enc); free(dec);
    return 0;
}

static int case_decode_rejects_bad_streams(void) {
    uint8_t *odd = malloc(3), *zero = malloc(2), *big = malloc(4), out[8];
    odd[0] = 2; odd[1] = 'x'; odd[2] = 5;
    CHECK(rle_decode(odd, 3, out, 8) == RLE_ERR);          /* truncated pair */
    zero[0] = 0; zero[1] = 'q';
    CHECK(rle_decode(zero, 2, out, 8) == RLE_ERR);
    big[0] = 5; big[1] = 'a'; big[2] = 4; big[3] = 'b';
    CHECK(rle_decode(big, 4, out, 8) == RLE_ERR);          /* 9 bytes into 8 */
    free(odd); free(zero); free(big);
    return 0;
}

static int case_roundtrip_fuzz(void) {
    for (int iter = 0; iter < 300; iter++) {
        size_t n = lcg() % 700;
        uint8_t *in = malloc(n ? n : 1);
        size_t i = 0;
        while (i < n) {                    /* random runs, some longer than 255 */
            size_t run = 1 + lcg() % ((lcg() % 4 == 0) ? 400 : 6);
            uint8_t b = (uint8_t)(lcg() % 4);
            for (size_t k = 0; k < run && i < n; k++) in[i++] = b;
        }
        size_t cap = 2 * n + 2;
        uint8_t *enc = malloc(cap), *dec = malloc(n ? n : 1);
        size_t e = rle_encode(in, n, enc, cap);
        CHECK(e != RLE_ERR && e % 2 == 0);
        CHECK(rle_decode(enc, e, dec, n) == n);
        CHECK(n == 0 || !memcmp(in, dec, n));
        free(in); free(enc); free(dec);
    }
    return 0;
}

int main(int argc, char **argv) {
    if (argc < 2) return 2;
    if (!strcmp(argv[1], "basic")) return case_basic();
    if (!strcmp(argv[1], "long_runs_split_at_255")) return case_long_runs_split_at_255();
    if (!strcmp(argv[1], "decode_rejects_bad_streams")) return case_decode_rejects_bad_streams();
    if (!strcmp(argv[1], "roundtrip_fuzz")) return case_roundtrip_fuzz();
    return 2;
}
