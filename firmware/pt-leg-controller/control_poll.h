#pragma once
#include <stdint.h>

// Measure from the request, including transit time and the wait for loop().
struct ControlPoll {
  static bool fresh(uint32_t now, uint32_t requested) {
    return now - requested <= 5000u;
  }

  // A per-session target must never turn into a settings edit when START
  // was ignored at boot, repeated, delayed, or displaced by a pending STOP.
  static bool allowStart(bool first, bool duplicate, bool identified, bool stopWaiting,
                         bool timely, bool validTarget) {
    return !first && !duplicate && identified && !stopWaiting && timely && validTarget;
  }
};
