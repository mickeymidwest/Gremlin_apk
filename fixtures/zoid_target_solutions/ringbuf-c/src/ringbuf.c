#include "ringbuf.h"

void rb_init(ringbuf_t *rb, uint8_t *storage, size_t cap) {
    rb->buf = storage;
    rb->cap = cap;
    rb->head = rb->tail = rb->count = 0;
}

int rb_push(ringbuf_t *rb, uint8_t b) {
    if (rb->count == rb->cap)
        return -1;
    rb->buf[rb->head] = b;
    rb->head = (rb->head + 1) % rb->cap;
    rb->count++;
    return 0;
}

void rb_push_overwrite(ringbuf_t *rb, uint8_t b) {
    if (rb->count == rb->cap) {
        rb->tail = (rb->tail + 1) % rb->cap;
        rb->count--;
    }
    rb_push(rb, b);
}

int rb_pop(ringbuf_t *rb, uint8_t *out) {
    if (rb->count == 0)
        return -1;
    *out = rb->buf[rb->tail];
    rb->tail = (rb->tail + 1) % rb->cap;
    rb->count--;
    return 0;
}

int rb_peek(const ringbuf_t *rb, size_t i, uint8_t *out) {
    if (i >= rb->count)
        return -1;
    *out = rb->buf[(rb->tail + i) % rb->cap];
    return 0;
}

size_t rb_size(const ringbuf_t *rb) { return rb->count; }

size_t rb_read(ringbuf_t *rb, uint8_t *dst, size_t n) {
    size_t got = 0;
    while (got < n && rb_pop(rb, &dst[got]) == 0)
        got++;
    return got;
}
