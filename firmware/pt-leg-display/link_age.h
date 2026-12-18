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

enum class RetryKind : uint8_t { Event, Settings, Target, Sets, Decision };

inline bool supersedes(RetryKind newer, RetryKind older) {
  return newer != RetryKind::Event &&
         (newer == older || (newer == RetryKind::Decision && older == RetryKind::Sets));
}

// Every confirm screen belongs to one controller request, even if the
// intervening idle frame was lost. Zero is reserved for legacy senders.
struct PromptId {
  uint32_t value = 0;
  void advance() {
    if (++value == 0) ++value;
  }
  bool matches(uint32_t incoming) const { return value && value == incoming; }
};
