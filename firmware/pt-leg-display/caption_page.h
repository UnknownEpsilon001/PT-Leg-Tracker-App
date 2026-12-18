#pragma once
#include <stdint.h>
#include <string.h>

// Keep Thai vowels and tone marks on the same line as their base character.
inline size_t captionCluster(const char* s) {
  size_t n = 1;
  while ((s[n] & 0xc0) == 0x80) ++n;
  // Sara Am can follow a tone mark, as in น้ำ. Inspect the whole
  // sequence instead of requiring the two Unicode ranges in fixed order.
  while ((uint8_t)s[n] == 0xe0 && s[n+1] && s[n+2]) {
    uint8_t row = s[n+1], b = s[n+2];
    if (row == 0xb8 && (b == 0xb1 || b == 0xb3 || (b >= 0xb4 && b <= 0xba))) n += 3;
    else if (row == 0xb9 && b >= 0x87 && b <= 0x8e) n += 3;
    else break;
  }
  return n;
}

// Appending more text invalidates the old end-of-string as a page break.
inline size_t captionBreak(size_t start, size_t next, size_t oldLength) {
  return next >= oldLength ? start : next;
}

template<class Width>
size_t captionPage(const char* s, char* out, size_t capacity, int pixels, int rows, Width width) {
  size_t used = 0, pos = 0;
  int x = 0;
  while (s[pos]) {
    size_t n = captionCluster(s + pos);
    if (used + n + 2 > capacity) break;
    int w = width(s + pos, n);
    if (x && x + w > pixels) {
      if (--rows == 0) break;
      out[used++] = '\n';
      x = 0;
    }
    memcpy(out + used, s + pos, n);
    used += n;
    pos += n;
    x += w;
  }
  out[used] = 0;
  return pos;
}
