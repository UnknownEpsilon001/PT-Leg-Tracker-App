#pragma once
#include <stdint.h>
#include <stddef.h>
#include <string.h>

#define OTA_BUILD 2
namespace OtaPolicy {
constexpr uint8_t Ready = 1, Want = 2, Trial = 4, GrantS3 = 8, GrantCYD = 16, Healthy = 32;
constexpr uint32_t IdleMs = 120000, PeerMs = 1800, InstallMs = 180000;
constexpr uint32_t BrownoutMs = 600000;
inline bool leaseFresh(uint32_t now, uint32_t grantedAt) {
  return now - grantedAt < PeerMs;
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
  Decision check(uint32_t boot, uint32_t now, bool healthy) {
    if (now - boot >= 75000) return Decision::Revert;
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
