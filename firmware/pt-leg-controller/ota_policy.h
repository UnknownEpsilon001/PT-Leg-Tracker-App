#pragma once
#include <stdint.h>
#include <stddef.h>
#include <string.h>

#define OTA_BUILD 4
namespace OtaPolicy {
enum Stage : uint8_t { Standby, Checking, Current, Available, Waiting, Downloading,
                       Verifying, Restarting, Testing, Confirmed, Failed, NoRelease, Blocked };
struct Report {
  uint32_t version = 0, next = 0, request = 0;
  uint8_t stage = Standby, percent = 0, wait = 255;
  bool automatic = false, rollback = false;
};
constexpr uint32_t Scan = 1;
inline bool installable(const Report& r) {
  return r.stage == Available && r.next > r.version && r.next < 0x80000000u;
}
inline bool manualAllowed(uint32_t request, const Report& r, bool eligible, bool mature) {
  return eligible && (request == Scan ||
      (mature && installable(r) && request == r.next));
}
inline bool shouldInstall(bool automatic, uint32_t request, uint32_t manifest) {
  return request == 0 ? automatic : request != Scan && request == manifest;
}
constexpr uint8_t Ready = 1, Want = 2, Trial = 4, GrantS3 = 8, GrantCYD = 16, Healthy = 32;
constexpr uint32_t IdleMs = 120000, PeerMs = 1800, InstallMs = 180000;
constexpr uint32_t BrownoutMs = 600000;
inline bool leaseFresh(uint32_t now, uint32_t grantedAt) {
  return now - grantedAt < PeerMs;
}
inline bool mutual(uint8_t flags) {
  return (flags & (Healthy | 64)) == (Healthy | 64);
}
inline bool inProgress(const Report& r) {
  return r.stage == Checking || (r.stage >= Waiting && r.stage <= Testing);
}
inline bool mayTap(const Report& controller, const Report& display) {
  return controller.version >= 3 && !controller.request && !display.request &&
         !inProgress(controller) && !inProgress(display);
}
inline unsigned focus(const Report& s3, const Report& cyd) {
  // A second requester may still be waiting when the first is writing.
  if (s3.stage >= Downloading && s3.stage <= Testing) return 0;
  if (cyd.stage >= Downloading && cyd.stage <= Testing) return 1;
  if (s3.stage == Waiting) return 0;
  if (cyd.stage == Waiting) return 1;
  return s3.stage == Failed ? 0 : 1;
}
// Wait for a grant observed after the peer's old receive lease has expired.
// This catches a one-way link break even if we still receive the peer's frames.
struct CommitBarrier {
  bool pending = false;
  uint32_t since = 0;
  bool ready(uint32_t now, uint32_t received) {
    if (!pending) { pending = true; since = now; }
    uint32_t age = now - received;
    return age < PeerMs && now - since >= PeerMs + 500 + age;
  }
};

// A partially read block must never reach the flash writer.
template<class Read, class Write, class Alive, class Progress>
bool transfer(uint32_t total, uint8_t* buf, size_t capacity, Read read, Write write,
              Alive alive, Progress progress) {
  if (!total || !capacity) return false;
  uint32_t offset = 0;
  while (offset < total) {
    size_t n = total - offset;
    if (n > capacity) n = capacity;
    if (!alive() || !read(buf,n) || !alive() || !write(buf,n)) return false;
    offset += n;
    progress(uint8_t(uint64_t(offset) * 100 / total));
  }
  return alive();
}
inline bool canCommit(uint32_t version, uint32_t stored, bool held, bool fresh) {
  return held && fresh && version > OTA_BUILD && version < 0x80000000u && stored == version;
}
template<class Read, class Update>
bool readBack(uint32_t size, uint8_t* buffer, size_t capacity, Read read, Update update) {
  if (!size || !capacity) return false;
  for (uint32_t offset = 0; offset < size;) {
    size_t n = size - offset;
    if (n > capacity) n = capacity;
    if (!read(offset, buffer, n) || !update(buffer, n)) return false;
    offset += n;
  }
  return true;
}
constexpr size_t Prefix = 120, Signed = 45;
inline uint32_t read32(const uint8_t* b) {
  return uint32_t(b[0]) << 24 | uint32_t(b[1]) << 16 | uint32_t(b[2]) << 8 | b[3];
}
inline bool accepts(const uint8_t* h, size_t n, uint8_t role, uint32_t floor, size_t slot) {
  if (n != Prefix || memcmp(h,"MFO1",4) || h[4] != role) return false;
  uint32_t version = read32(h+5), size = read32(h+9);
  if (version <= floor || version >= 0x80000000u || size < 65536 || size > slot) return false;
  if (h[Signed] < 8 || h[Signed] > 72) return false;
  for (size_t i = Signed + 1 + h[Signed]; i < Prefix; ++i) if (h[i]) return false;
  return true;
}

struct Delay {
  bool armed = false;
  uint32_t since = 0;
  bool reached(bool eligible, uint32_t now, uint32_t duration) {
    if (!eligible) { armed = false; return false; }
    if (!armed) { armed = true; since = now; }
    return now - since >= duration;
  }
};

enum class Decision { Wait, Confirm, Revert };
struct BootProof {
  Delay stable;
  uint32_t last = 0;
  Decision check(uint32_t boot, uint32_t now, bool healthy) {
    if (now - boot >= 75000) return Decision::Revert;
    if (stable.armed && !leaseFresh(now, last)) stable.armed = false;
    last = now;
    return stable.reached(healthy, now, 15000) ? Decision::Confirm : Decision::Wait;
  }
};

struct Permit {
  uint8_t grant = 0;
  uint32_t started = 0;
  bool timedOut = false;
  uint8_t update(uint32_t now, bool idle, bool s3, bool display) {
    if (!s3 && !display) timedOut = false;
    if (grant && now - started >= InstallMs) timedOut = true;
    if (!idle || timedOut || (grant == GrantS3 && !s3) || (grant == GrantCYD && !display))
      grant = 0;
    else if (!grant && (s3 || display)) {
      grant = s3 ? GrantS3 : GrantCYD;
      started = now;
    }
    return grant;
  }
};
}
