#pragma once
#include <atomic>
#include <stddef.h>
#include <stdint.h>

enum class SessionCue : uint8_t { None, Start, Stop, Target, Boot };

// Decide once on the first local display ping. A settings change or reconnect
// must never announce readiness in the middle of a session.
class BootAnnouncement {
 public:
  void cancel() { decided = true; }
  bool pending() const { return !decided; }
  bool take(bool gotPing, bool enabled, bool ready) {
    if (decided || !gotPing) return false;
    decided = true;
    return enabled && ready;
  }
 private:
  bool decided = false;
};
struct SessionClip {
  const uint8_t* data;
  size_t size;
};
SessionClip sessionClip(SessionCue cue);

// Controller posts events without touching I2S. A stop supersedes an
// unfinished start at the next 20 ms block. Only the player owns the cursor.
class SessionPlayer {
 public:
  void request(SessionCue cue) { pending.store(cue); }
  bool busy() const { return active.load() || pending.load() != SessionCue::None; }
  size_t render(int16_t* out, size_t capacity) {
    active.store(true);
    SessionCue cue = pending.exchange(SessionCue::None);
    if (cue != SessionCue::None) clip = sessionClip(cue);
    size_t n = clip.size < capacity ? clip.size : capacity;
    for (size_t i = 0; i < n; ++i) out[i] = (int16_t(clip.data[i]) - 128) * 256;
    if (n) clip.data += n;
    clip.size -= n;
    if (!n) active.store(false);
    return n;
  }
 private:
  std::atomic<SessionCue> pending{SessionCue::None};
  std::atomic<bool> active{false};
  SessionClip clip{nullptr, 0};
};
