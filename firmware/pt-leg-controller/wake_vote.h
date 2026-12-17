#pragma once
#include <stdint.h>

// Neither a weak primary score nor an auxiliary hit can wake the device alone.
class WakeVote {
 public:
  void reset() { havePrimary = haveExtra = false; }
  bool update(uint32_t now, bool extra, bool primary, bool originalHit) {
    if (originalHit) { reset(); return false; }
    if (primary) { lastPrimary = now; havePrimary = true; }
    if (extra) { lastExtra = now; haveExtra = true; }
    if (now - lastPrimary > 360) havePrimary = false;
    if (now - lastExtra > 360) haveExtra = false;
    if (!(havePrimary && haveExtra)) return false;
    reset();
    return true;
  }
 private:
  uint32_t lastPrimary = 0, lastExtra = 0;
  bool havePrimary = false, haveExtra = false;
};
