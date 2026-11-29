#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#define CHECK(cond) do { if (!(cond)) { printf("CHECK failed %s:%d: %s\n", __FILE__, __LINE__, #cond); return 1; } } while (0)
#include "httphdr.h"

/* exact-size, NOT NUL-terminated copy so ASan catches reads past len */
static char *raw(const char *s, size_t *len) {
    *len = strlen(s);
    char *p = malloc(*len ? *len : 1);
    memcpy(p, s, *len);
    return p;
}

static int parse(const char *s, char *name, size_t ncap, char *value, size_t vcap) {
    size_t n; char *p = raw(s, &n);
    int rc = parse_header_line(p, n, name, ncap, value, vcap);
    free(p);
    return rc;
}

static int case_basic_and_ows(void) {
    char n[32], v[64];
    CHECK(parse("Content-Type:   text/html; charset=utf-8 \t", n, 32, v, 64) == 0);
    CHECK(!strcmp(n, "Content-Type") && !strcmp(v, "text/html; charset=utf-8"));
    CHECK(parse("X-Empty:", n, 32, v, 64) == 0 && !strcmp(v, ""));
    return 0;
}

static int case_rejects_malformed(void) {
    char n[32], v[64];
    CHECK(parse(" Folded: continuation", n, 32, v, 64) == -1);
    CHECK(parse("\tFolded: x", n, 32, v, 64) == -1);
    CHECK(parse("NoColon", n, 32, v, 64) == -1);
    CHECK(parse(": no-name", n, 32, v, 64) == -1);
    CHECK(parse("Bad Name: x", n, 32, v, 64) == -1);
    CHECK(parse("Name : x", n, 32, v, 64) == -1);
    CHECK(parse("X-Inj: a\r\nSet-Cookie: x", n, 32, v, 64) == -1);
    return 0;
}

static int case_exact_fit_and_overflow(void) {
    char *n = malloc(5), *v = malloc(4);         /* exact sizes */
    CHECK(parse("Host: abc", n, 5, v, 4) == 0 && !strcmp(n, "Host") && !strcmp(v, "abc"));
    CHECK(parse("Hosts: abc", n, 5, v, 4) == -1);   /* name needs 6 */
    CHECK(parse("Host: abcd", n, 5, v, 4) == -1);   /* value needs 5 */
    free(n); free(v);
    return 0;
}

static int case_never_reads_past_len(void) {
    char n[32], v[64];
    const char *s = "Accept: */*GARBAGE-AFTER-LEN";
    char *p = malloc(11);
    memcpy(p, s, 11);                            // the first 11 bytes only -- no NUL
    CHECK(parse_header_line(p, 11, n, 32, v, 64) == 0);
    CHECK(!strcmp(n, "Accept") && !strcmp(v, "*/*"));
    free(p);
    return 0;
}

int main(int argc, char **argv) {
    if (argc < 2) return 2;
    if (!strcmp(argv[1], "basic_and_ows")) return case_basic_and_ows();
    if (!strcmp(argv[1], "rejects_malformed")) return case_rejects_malformed();
    if (!strcmp(argv[1], "exact_fit_and_overflow")) return case_exact_fit_and_overflow();
    if (!strcmp(argv[1], "never_reads_past_len")) return case_never_reads_past_len();
    return 2;
}
