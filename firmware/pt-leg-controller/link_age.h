#pragma once
#include <stdint.h>

// Only a valid received frame can restore an expired link, even across millis rollover.
class LinkAge {
 public:
  void received(uint32_t now) {
    last = now;
    seen = live = true;
  }
  bool connected(uint32_t now, uint32_t timeout) {
    if (now - last >= timeout) live = false;
    return live;
  }
  uint32_t last = 0;
  bool seen = false;
 private:
  bool live = false;
};
