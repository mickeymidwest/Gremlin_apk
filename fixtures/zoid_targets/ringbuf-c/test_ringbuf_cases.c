#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#define CHECK(cond) do { if (!(cond)) { printf("CHECK failed %s:%d: %s\n", __FILE__, __LINE__, #cond); return 1; } } while (0)
#include "ringbuf.h"

static uint8_t *mk(ringbuf_t *rb, size_t cap) {
    uint8_t *s = malloc(cap);   /* exact size: ASan catches any OOB */
    rb_init(rb, s, cap);
    return s;
}

static int case_fill_and_full(void) {
    ringbuf_t rb; uint8_t *s = mk(&rb, 4);
    for (int i = 0; i < 4; i++) CHECK(rb_push(&rb, (uint8_t)i) == 0);
    CHECK(rb_size(&rb) == 4);
    CHECK(rb_push(&rb, 9) == -1);
    CHECK(rb_size(&rb) == 4);
    free(s); return 0;
}

static int case_fifo_wraparound(void) {
    ringbuf_t rb; uint8_t *s = mk(&rb, 3); uint8_t v;
    for (int round = 0; round < 10; round++) {
        CHECK(rb_push(&rb, (uint8_t)(round * 2)) == 0);
        CHECK(rb_push(&rb, (uint8_t)(round * 2 + 1)) == 0);
        CHECK(rb_pop(&rb, &v) == 0 && v == (uint8_t)(round * 2));
        CHECK(rb_pop(&rb, &v) == 0 && v == (uint8_t)(round * 2 + 1));
    }
    CHECK(rb_pop(&rb, &v) == -1);
    free(s); return 0;
}

static int case_overwrite_drops_oldest(void) {
    ringbuf_t rb; uint8_t *s = mk(&rb, 3); uint8_t out[8];
    for (int i = 1; i <= 5; i++) rb_push_overwrite(&rb, (uint8_t)i);
    CHECK(rb_size(&rb) == 3);
    CHECK(rb_read(&rb, out, 8) == 3);
    CHECK(out[0] == 3 && out[1] == 4 && out[2] == 5);
    free(s); return 0;
}

static int case_peek_across_wrap(void) {
    ringbuf_t rb; uint8_t *s = mk(&rb, 4); uint8_t v;
    for (int i = 0; i < 4; i++) rb_push(&rb, (uint8_t)(10 + i));
    rb_pop(&rb, &v); rb_pop(&rb, &v); rb_pop(&rb, &v);
    rb_push(&rb, 20); rb_push(&rb, 21);                /* tail=3, wraps */
    CHECK(rb_peek(&rb, 0, &v) == 0 && v == 13);
    CHECK(rb_peek(&rb, 2, &v) == 0 && v == 21);
    CHECK(rb_peek(&rb, 3, &v) == -1);
    free(s); return 0;
}

static int case_capacity_one(void) {
    ringbuf_t rb; uint8_t *s = mk(&rb, 1); uint8_t v;
    CHECK(rb_push(&rb, 7) == 0 && rb_push(&rb, 8) == -1);
    rb_push_overwrite(&rb, 9);
    CHECK(rb_pop(&rb, &v) == 0 && v == 9 && rb_size(&rb) == 0);
    free(s); return 0;
}

int main(int argc, char **argv) {
    if (argc < 2) return 2;
    if (!strcmp(argv[1], "fill_and_full")) return case_fill_and_full();
    if (!strcmp(argv[1], "fifo_wraparound")) return case_fifo_wraparound();
    if (!strcmp(argv[1], "overwrite_drops_oldest")) return case_overwrite_drops_oldest();
    if (!strcmp(argv[1], "peek_across_wrap")) return case_peek_across_wrap();
    if (!strcmp(argv[1], "capacity_one")) return case_capacity_one();
    return 2;
}
