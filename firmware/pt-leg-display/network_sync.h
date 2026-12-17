#pragma once
#include <stdint.h>

// Keep the last local network edit authoritative until S3 echoes it.
// Three fast retries, then one probe every 30 s while the link is healthy.
class NetworkSync {
 public:
  bool pending() const { return waiting; }
  void saved(uint32_t now) {
    waiting = true;
    remaining = 3;
    due = now + 3000;
  }
  void reconnected(uint32_t now) {
    if (waiting) {
      remaining = 3;
      due = now + 500;
    }
  }
  bool retry(uint32_t now, bool connected, bool busy) {
    if (!waiting || !connected || busy || (int32_t)(now - due) < 0) return false;
    if (remaining) --remaining;
    due = now + (remaining ? 3000 : 30000);
    return true;
  }
  template<typename Settings, typename Echo>
  bool accept(const Settings& local, const Echo& reply) {
    if (!waiting) return true;
    if (reply.ssid != local.wifiSsid || reply.pass != local.wifiPass ||
        reply.server != local.serverUrl || reply.code != local.deviceCode) return false;
    waiting = false;
    return true;
  }
 private:
  bool waiting = false;
  unsigned remaining = 0;
  uint32_t due = 0;
};
