#pragma once
#include <stdint.h>
#include <string.h>

// Keep Thai vowels and tone marks on the same line as their base character.
inline size_t captionCluster(const char* s) {
  size_t n = 1;
  while ((s[n] & 0xc0) == 0x80) ++n;
  while ((uint8_t)s[n] == 0xe0 && (uint8_t)s[n+1] == 0xb8 && s[n+2]) {
    uint8_t b = s[n+2];
    if (b != 0xb1 && (b < 0xb4 || b > 0xba)) break;
    n += 3;
  }
  while ((uint8_t)s[n] == 0xe0 && (uint8_t)s[n+1] == 0xb9 &&
         (uint8_t)s[n+2] >= 0x87 && (uint8_t)s[n+2] <= 0x8e) n += 3;
  return n;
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
