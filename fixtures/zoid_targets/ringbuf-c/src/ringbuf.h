#ifndef RINGBUF_H
#define RINGBUF_H
#include <stddef.h>
#include <stdint.h>

/* Fixed-capacity byte ring buffer over caller-provided storage of exactly
 * `cap` bytes. Never reads or writes outside storage[0..cap). */
typedef struct {
    uint8_t *buf;
    size_t cap, head, tail, count;   /* head = next write, tail = next read */
} ringbuf_t;

void rb_init(ringbuf_t *rb, uint8_t *storage, size_t cap);
int rb_push(ringbuf_t *rb, uint8_t b);              /* 0, or -1 when full */
void rb_push_overwrite(ringbuf_t *rb, uint8_t b);   /* when full, drops the OLDEST byte */
int rb_pop(ringbuf_t *rb, uint8_t *out);            /* 0, or -1 when empty */
int rb_peek(const ringbuf_t *rb, size_t i, uint8_t *out); /* i-th oldest; -1 if i >= size */
size_t rb_size(const ringbuf_t *rb);
size_t rb_read(ringbuf_t *rb, uint8_t *dst, size_t n);     /* pops up to n, returns count */
#endif
