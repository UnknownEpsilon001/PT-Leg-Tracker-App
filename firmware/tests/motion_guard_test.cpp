// Host test: compile alongside pt-leg-controller/session.cpp.
#include "../pt-leg-controller/motion_guard.h"
#include <cassert>
#include <initializer_list>
#include <cstdio>

int main() {
  MotionGuard guard;
  assert(!guard.lostLink(true, 0, false, false));  // standalone from boot
  assert(!guard.lostLink(true, 1, true, false));
  assert(guard.lostLink(true, 1, false, false));   // server down
  assert(guard.lostLink(true, 2, true, false));    // reconnected between ticks
  assert(guard.lostLink(true, 0, false, false));   // Wi-Fi down
  assert(!guard.lostLink(false, 0, false, false));
  assert(guard.lostLink(true, 0, false, true));    // display timeout

  const Phase phases[] = {Phase::SafeLower, Phase::Lift, Phase::Hold, Phase::Lower, Phase::Rest};
  const uint32_t at[] = {7000, 10000, 15000, 26000, 41000};
  for (int i = 0; i < 5; ++i) {
    SessionSM s;
    s.start(0);
    if (i >= 1) s.tick(7000);
    if (i >= 2) s.tick(14000);
    if (i >= 3) s.tick(24000);
    if (i >= 4) s.tick(31000);
    assert(s.phase() == phases[i]);
    guard.stop(s, at[i]);  // before tick, including the exact recovery/rest deadline
    s.tick(at[i]);
    assert(s.phase() == Phase::Idle || s.phase() == Phase::SafeLower);
    guard.stop(s, at[i] + 1);
    s.tick(at[i] + 7000);
    assert(s.phase() == Phase::Idle);
    s.tick(at[i] + 50000);
    assert(s.phase() == Phase::Idle);
    guard.lostLink(false, 2, true, false);
    assert(guard.locked());
    assert(!guard.panelStart(s, true) && guard.locked());
    assert(guard.panelStart(s, false) && !guard.locked());
  }

  SessionSM s;
  s.requestStart(0);
  guard.stop(s, 1);
  s.confirmStart(2);
  assert(s.phase() == Phase::Idle);
  s.start(3);
  s.forceFault(500);  // drive cap while lowering
  guard.stop(s, 501);
  s.tick(30000);
  assert(s.faulted() && guard.locked() && !guard.panelStart(s, false));
  assert(!s.finalReachedTarget());
  SessionSM completed;
  completed.start(0);
  completed.setSessionTarget(1);
  for (uint32_t t = 100; t <= 41000; t += 100) completed.tick(t);
  assert(completed.finalReachedTarget() && completed.finalReps() == 1 && !completed.finalFaulted());
  MotionGuard::stopCycle(completed, 41001);
  assert(completed.reps() == 1);
  MotionGuard::stopCycle(s, 30001);
  assert(s.faulted());
  // Sweep every millisecond of the first cycle, including millis() rollover.
  for (uint32_t base : {0u, 0xffffc000u}) {
    for (uint32_t t = 0; t <= 41000; ++t) {
      SessionSM cycle;
      cycle.start(base);
      for (uint32_t edge : {7000u, 14000u, 24000u, 31000u}) {
        if (edge >= t) break;
        cycle.tick(base + edge);
      }
      MotionGuard::stopCycle(cycle, base + t);
      cycle.tick(base + t);
      assert(cycle.phase() == Phase::Idle || cycle.phase() == Phase::SafeLower);
      MotionGuard::stopCycle(cycle, base + t + 1);
      cycle.tick(base + t + 7000);
      assert(cycle.phase() == Phase::Idle);
    }
  }
  puts("motion guard passed (82002 stop timings)");
}
