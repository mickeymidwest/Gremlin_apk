#include "httphdr.h"
#include <string.h>

static int is_tchar(unsigned char c) {
    if ((c >= '0' && c <= '9') || (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z'))
        return 1;
    return c != 0 && strchr("!#$%&'*+-.^_`|~", c) != NULL;
}

static int is_ows(char c) { return c == ' ' || c == '\t'; }

int parse_header_line(const char *line, size_t len, char *name, size_t name_cap,
                      char *value, size_t value_cap) {
    if (len == 0 || is_ows(line[0]))
        return -1;
    len = strlen(line);
    const char *colon = memchr(line, ':', len);
    if (!colon)
        return -1;
    size_t nlen = (size_t)(colon - line);
    if (nlen == 0)
        return -1;
    for (size_t i = 0; i < nlen; i++)
        if (!is_tchar((unsigned char)line[i]))
            return -1;
    size_t vs = nlen + 1, ve = len;
    while (vs < ve && is_ows(line[vs])) vs++;
    for (size_t i = vs; i < ve; i++)
        if (line[i] == '\0')
            return -1;
    size_t vlen = ve - vs;
    if (nlen > name_cap || vlen > value_cap)
        return -1;
    memcpy(name, line, nlen);
    name[nlen] = '\0';
    memcpy(value, line + vs, vlen);
    value[vlen] = '\0';
    return 0;
}
