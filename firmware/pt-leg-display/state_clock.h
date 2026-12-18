#pragma once
#include "link_age.h"

// Only State may refresh the displayed session. Other UART messages do not
// confirm that the motion phase, countdown or elapsed time is still current.
// [TH] ยืนยันสถานะเครื่องด้วยเฟรม State เท่านั้น ข้อความอื่นไม่ต่ออายุสถานะ
class StateClock {
 public:
  bool fresh(uint32_t now) { return age.connected(now, 2500); }

  void receive(uint32_t now, bool running, uint32_t seconds) {
    bool continuous = fresh(now) && wasRunning && running && seconds >= reported;
    bool wasMoving = moving;
    uint32_t shown = elapsed(now);
    if (!continuous || seconds != reported) {
      moving = continuous;
      changedAt = now;
    } else if (now - changedAt > 1500) {
      moving = false;
    }
    // Whole-second frames can differ by one tick without needing a resync.
    if (!wasMoving || !moving || seconds > shown + 1 || shown > seconds + 1) {
      anchor = seconds;
      anchorAt = now;
    }
    age.received(now);
    reported = seconds;
    wasRunning = running;
  }

  uint32_t elapsed(uint32_t now) {
    return fresh(now) && moving ? anchor + (now - anchorAt) / 1000 : reported;
  }

 private:
  LinkAge age;
  bool moving = false, wasRunning = false;
  uint32_t anchor = 0, anchorAt = 0, reported = 0, changedAt = 0;
};
