#pragma once
#include <stdint.h>
#include <string.h>

// One self-contained UTF-8 tail per speaker. Replace line breaks and JSON
// escapes with spaces to bound the entire frame below the UART FIFO size.
struct VoiceCaption {
  char text[85] = {};
  uint8_t turn = 0;
  bool ai = false;

  void append(const char* part) {
    while (*part) {
      unsigned char ch = *part++;
      if (ch < 32 || ch == '"' || ch == '\\') ch = ' ';
      size_t n = strlen(text);
      if (n == sizeof(text)-1) {
        size_t skip = 1;
        while ((text[skip] & 0xc0) == 0x80) ++skip;
        memmove(text, text + skip, n + 1 - skip);
        n -= skip;
      }
      text[n] = ch;
      text[n+1] = 0;
    }
  }
};

struct CaptionPair {
  VoiceCaption user, reply;
  bool dirty[2] = {};
  bool nextTurn = true;
  uint8_t id = 0;
  bool nextAI = false;

  void clear() {
    user = reply = VoiceCaption{};
    nextTurn = true;
    dirty[0] = dirty[1] = false;
    nextAI = false;
  }

  void add(bool ai, const char* part) {
    if (!part || !*part) return;
    if (nextTurn) {
      clear();
      nextTurn = false;
      user.turn = reply.turn = ++id;
      reply.ai = true;
    }
    (ai ? reply : user).append(part);
    dirty[ai] = true;
  }

  bool take(VoiceCaption& out) {
    if (!dirty[0] && !dirty[1]) return false;
    bool ai = dirty[nextAI] ? nextAI : !nextAI;
    out = ai ? reply : user;
    dirty[ai] = false;
    nextAI = !ai;
    return true;
  }
};
