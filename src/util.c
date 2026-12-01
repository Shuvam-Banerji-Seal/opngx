/* util.c — GPU reporting for the CLI/info surfaces.
 * Detection logic lives in port.c so every target gets it. */
#include "opngx.h"
#include "port.h"

#include <stdio.h>

int opngx_detect_gpus(char *buf, size_t cap) {
    return port_detect_gpus(buf, cap);
}

/* Write `s` as a JSON string literal: ", \ and control characters escaped,
 * valid UTF-8 copied, every invalid UTF-8 byte replaced by U+FFFD so the
 * output is always valid JSON in valid UTF-8 (POSIX file names may hold any
 * bytes). v2.2.0's metadata.json wrote paths raw: invalid JSON for every
 * Windows path (backslashes). cycle 30/31. */
void opngx_json_fputs(FILE *fp, const char *s) {
    const unsigned char *p = (const unsigned char *)s;
    fputc('"', fp);
    while (*p) {
        unsigned c = *p;
        if (c < 0x80) {
            switch (c) {
            case '"':  fputs("\\\"", fp); break;
            case '\\': fputs("\\\\", fp); break;
            case '\n': fputs("\\n", fp);  break;
            case '\r': fputs("\\r", fp);  break;
            case '\t': fputs("\\t", fp);  break;
            default:
                if (c < 0x20) fprintf(fp, "\\u%04x", c);
                else fputc((int)c, fp);
            }
            p++;
            continue;
        }
        /* one UTF-8 sequence (RFC 3629: no overlongs, no surrogates, <= U+10FFFF);
         * the continuation check stops at the terminating NUL */
        int n = (c >= 0xC2 && c <= 0xDF) ? 2 : (c >= 0xE0 && c <= 0xEF) ? 3
              : (c >= 0xF0 && c <= 0xF4) ? 4 : 0;
        int ok = n > 0;
        for (int k = 1; ok && k < n; k++)
            if ((p[k] & 0xC0) != 0x80) ok = 0;
        if (ok && n == 3 && ((c == 0xE0 && p[1] < 0xA0) || (c == 0xED && p[1] > 0x9F))) ok = 0;
        if (ok && n == 4 && ((c == 0xF0 && p[1] < 0x90) || (c == 0xF4 && p[1] > 0x8F))) ok = 0;
        if (ok) { fwrite(p, 1, (size_t)n, fp); p += n; }
        else    { fputs("\\ufffd", fp); p++; }
    }
    fputc('"', fp);
}
