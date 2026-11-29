#ifndef HTTPHDR_H
#define HTTPHDR_H
#include <stddef.h>

/* Parse ONE HTTP/1.1 header line "Name: value" from line[0..len) -- the input
 * is NOT NUL-terminated; never read past len.
 * Returns 0 and writes NUL-terminated name/value, or -1 and writes nothing
 * meaningful, when:
 *   - the line is empty, or starts with SP/HT (obsolete line folding),
 *   - there is no ':' or the name is empty / contains a non-token char
 *     (including whitespace before the colon),
 *   - the value contains CR, LF or NUL,
 *   - name or value (plus its NUL) does not fit in name_cap / value_cap.
 * Leading and trailing SP/HT around the value are stripped. */
int parse_header_line(const char *line, size_t len, char *name, size_t name_cap,
                      char *value, size_t value_cap);
#endif
