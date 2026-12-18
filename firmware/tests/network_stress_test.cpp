#include "../pt-leg-controller/control_poll.h"
#include "../pt-leg-display/state_clock.h"
#include "../pt-leg-controller/motion_guard.h"
#include "../pt-leg-display/network_sync.h"
#include "../pt-leg-controller/link_age.h"
#include <cassert>
#include <cstdio>
#include <random>
#include <string>

struct Settings { std::string wifiSsid, wifiPass, serverUrl, deviceCode; };
struct Reply { std::string ssid, pass, server, code; };

int main() {
  for (uint32_t base : {0u, UINT32_MAX - 1500u}) {
    for (uint32_t dt = 0; dt < 10000; ++dt) {
      bool timely = ControlPoll::fresh(base + dt, base);
      assert(timely == (dt <= 5000));
      for (unsigned mask = 0; mask < 32; ++mask) {
        bool admitted = ControlPoll::allowStart(mask & 1, mask & 2, !(mask & 4),
                                                mask & 8, timely, !(mask & 16));
        assert(admitted == (mask == 0 && timely));
      }
    }
  }
  for (uint32_t timeout : {2001u, 2500u}) {
    LinkAge link;
    assert(!link.seen && !link.connected(0, timeout));
    link.received(100);
    assert(link.seen && link.connected(99 + timeout, timeout));
    assert(!link.connected(100 + timeout, timeout));
    assert(!link.connected(0x90000000u, timeout));
    assert(!link.connected(101, timeout));
    link.received(UINT32_MAX - 10);
    assert(link.connected(20, timeout));
    link.received(0);
    assert(link.connected(20, timeout));
    assert(!link.connected(timeout, timeout));
  }
  for (uint32_t base : {0u, UINT32_MAX - 1300u}) {
    StateClock clock;
    assert(!clock.fresh(base));
    for (uint32_t ms = 0; ms <= 4000; ms += 250) {
      clock.receive(base + ms, true, 0);
      assert(clock.elapsed(base + ms) == 0); // safe lower
    }
    clock.receive(base + 5000, true, 1);
    assert(clock.elapsed(base + 6000) == 2);
    clock.receive(base + 6000, true, 2);
    clock.receive(base + 7750, true, 2); // halted clock, still receiving State
    assert(clock.elapsed(base + 8000) == 2);
    assert(clock.fresh(base + 10249));
    assert(!clock.fresh(base + 10250));
    clock.receive(base + 11000, true, 0);
    assert(clock.elapsed(base + 12000) == 0);
  }
  PromptId prompt{UINT32_MAX - 100};
  for (unsigned i = 0; i < 100000; ++i) {
    uint32_t stale = prompt.value;
    prompt.advance();
    assert(prompt.matches(prompt.value) && !prompt.matches(stale) && !prompt.matches(0));
  }
  for (auto kind : {RetryKind::Settings, RetryKind::Target, RetryKind::Sets, RetryKind::Decision}) {
    assert(supersedes(kind, kind));
    assert(!supersedes(kind, RetryKind::Event));
    assert(!supersedes(RetryKind::Event, kind));
  }
  assert(supersedes(RetryKind::Decision, RetryKind::Sets));
  assert(!supersedes(RetryKind::Sets, RetryKind::Decision));
  assert(!supersedes(RetryKind::Target, RetryKind::Settings));
  assert(!supersedes(RetryKind::Event, RetryKind::Event));
  std::mt19937 rng(126);
  uint32_t t = UINT32_MAX - 2999;
  NetworkSync sync;
  Settings edit{"A", "one", "a", "1"};
  unsigned retries = 0, reconnects = 0, stops = 0;
  for (int i = 0; i < 10000; ++i) {
    Reply old{edit.wifiSsid, edit.wifiPass, edit.serverUrl, edit.deviceCode};
    sync.saved(t);
    switch (rng() % 4) {
      case 0: edit.wifiSsid += "b"; break;
      case 1: edit.wifiPass += "x"; break;
      case 2: edit.serverUrl += "s"; break;
      default: edit.deviceCode += "d"; break;
    }
    sync.saved(t);
    assert(!sync.accept(edit, old));
    assert(!sync.retry(t + 2999, true, false));
    assert(!sync.retry(t + 3000, false, false));
    assert(!sync.retry(t + 3000, true, true));
    // Drop all three fast acknowledgements.
    for (int n = 0; n < 3; ++n) {
      t += 3000;
      assert(sync.retry(t, true, false));
      ++retries;
    }
    if (rng() % 2) {
      sync.reconnected(t);
      ++reconnects;
      t += 500;
    } else t += 30000;
    assert(sync.retry(t, true, false));
    ++retries;
    Reply current{edit.wifiSsid, edit.wifiPass, edit.serverUrl, edit.deviceCode};
    assert(sync.accept(edit, current));
    assert(!sync.pending() && !sync.retry(t + 40000, true, false));
    if (i % 20 == 19) edit = {"A", "one", "a", "1"};
    // Change generation or lose connectivity before each timed transition.
    MotionGuard guard;
    SessionSM s;
    s.start(t);
    assert(!guard.lostLink(true, 1, true, false));
    unsigned phase = rng() % 5;
    const uint32_t deadlines[] = {7000, 14000, 24000, 31000, 41000};
    for (unsigned j = 0; j < phase; ++j) s.tick(t + deadlines[j]);
    unsigned fault = rng() % 4;
    assert(guard.lostLink(true, fault == 0 ? 0 : fault == 1 ? 2 : 1, fault != 2, fault == 3));
    t += deadlines[phase];
    guard.stop(s, t);
    s.tick(t);
    assert(s.phase() == Phase::Idle || s.phase() == Phase::SafeLower);
    guard.stop(s, t + 1);
    s.tick(t + 7000);
    guard.lostLink(false, 3, true, false);
    s.tick(t + 50000);
    assert(guard.locked() && s.phase() == Phase::Idle);
    ++stops;
    t += rng();
  }
  printf("%u retries, %u reconnects, %u stops, no automatic restart\n", retries, reconnects, stops);
}
