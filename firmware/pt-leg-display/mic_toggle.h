#pragma once
#include <stdint.h>

// Send an absolute value. A lost state frame must never turn a retry
// into a second toggle. Never carry an unmute across a lost UART link.
struct MicToggle {
  int8_t confirmed = -1, pending = -1;
  uint32_t started = 0, lastSent = 0;

  void report(int8_t value) {
    confirmed = value;
    if (value < 0 || value == pending) pending = -1;
  }
  bool tap(uint32_t now) {
    if (confirmed < 0 || pending >= 0) return false;
    pending = !confirmed;
    started = lastSent = now;
    return true;
  }
  bool retry(uint32_t now, bool connected) {
    if (!connected) report(-1);
    if (pending < 0) return false;
    if (now - started >= 2000) {
      report(-1);
      return false;
    }
    if (now - lastSent < 350) return false;
    lastSent = now;
    return true;
  }
};
