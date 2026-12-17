#pragma once
#include <stdint.h>
#include <string.h>

// Keep each JSON frame within the UART FIFO, including CRC.
struct VoiceCaption {
  char text[85] = {};
  uint8_t turn = 0;
  bool ai = false;
};

// Pack consecutive deltas into fragments. Preserve unsent turns in order.
struct CaptionPair {
  static constexpr unsigned capacity = 32;
  VoiceCaption queue[capacity];
  unsigned head = 0, count = 0;
  bool nextTurn = true;
  uint8_t id = 0;

  void clear() {
    head = count = 0;
    nextTurn = true;
  }

  void add(bool ai, const char* part) {
    if (!part || !*part) return;
    if (nextTurn) {
      ++id;
      nextTurn = false;
    }
    auto* tail = &queue[(head + count + capacity - 1) % capacity];
    size_t n = count ? strlen(tail->text) : 0;
    while (*part) {
      size_t bytes = 1;
      while (bytes < 4 && (part[bytes] & 0xc0) == 0x80) ++bytes;
      if (!count || tail->ai != ai || tail->turn != id || n + bytes >= sizeof tail->text) {
        if (count == capacity) {
          head = (head + 1) % capacity;
          --count;
        }
        tail = &queue[(head + count++) % capacity];
        tail->ai = ai;
        tail->turn = id;
        n = 0;
      }
      for (size_t i = 0; i < bytes; ++i) {
        unsigned char ch = *part++;
        tail->text[n++] = ch < 32 || ch == 34 || ch == 92 ? ' ' : ch;
      }
      tail->text[n] = 0;
    }
  }

  bool take(VoiceCaption& out) {
    if (!count) return false;
    out = queue[head];
    head = (head + 1) % capacity;
    --count;
    return true;
  }
};
