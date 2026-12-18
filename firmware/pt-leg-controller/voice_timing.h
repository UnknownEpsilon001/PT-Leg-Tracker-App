#pragma once
#include <stdint.h>
#include <string.h>
#include <math.h>
#include <atomic>

// A partial raw read means the I2S read loop stopped making progress.
// During a cycle the stop-word monitor must never silently lose this input.
struct MonitorHealth {
  static bool needsMic(bool model, bool moving, bool serverAudio) {
    return model || moving || serverAudio;
  }
  static bool fault(bool active, size_t received, size_t expected) {
    return active && received != expected;
  }
};

// Only the voice task owns this handshake. Keep its clock independent
// of watchAt, which is refreshed continuously while the motor is active.
struct WatchHandshake {
  bool waiting = false;
  bool failed = false;
  uint32_t sentAt = 0;
  void begin(uint32_t now) { waiting = true; failed = false; sentAt = now; }
  void sent(bool ok) { if (!ok) failed = true; }
  void ready() { waiting = false; }
  bool resume(bool ok) {
    sent(ok);
    if (failed) return false;
    waiting = false;
    return true;
  }
  bool expired(uint32_t now, uint32_t timeout) const {
    return failed || (waiting && now - sentAt >= timeout);
  }
};

// One short bell at the reply sample rate. The player owns the PCM buffer.
// The voice task only requests or cancels it, and never stops mic capture.
class WakeDing {
 public:
  static constexpr int Rate = 24000, Samples = 480, Blocks = 5;
  void request() { remaining.store(Blocks); }
  void cancel() { remaining.store(0); }

  bool render(int16_t (&out)[Samples]) {
    int left = remaining.load();
    if (!left || !remaining.compare_exchange_strong(left, left - 1)) return false;
    for (int i = 0; i < Samples; ++i) {
      int n = (Blocks - left) * Samples + i;
      float decay = 1.f - n / float(Blocks * Samples - 1);
      float env = (n < 96 ? n / 96.f : 1.f) * decay * decay;
      float phase = 6.2831853f * n / Rate;
      out[i] = int16_t(env * (5300.f * sinf(1175.f * phase) + 1600.f * sinf(2355.f * phase)));
    }
    return true;
  }

 private:
  std::atomic<int> remaining{0};
};

// 100 Hz Butterworth high-pass at 16 kHz. Only the AI uplink uses it,
// after the local stop detector. Preserve state across packet boundaries.
class VoiceRumbleFilter {
 public:
  void reset() { a = b = 0; }
  void apply(int16_t* pcm, size_t count) {
    for (size_t i = 0; i < count; ++i) {
      float x = pcm[i] * 0.9726139f;
      float y = x + a;
      a = b - 2.f * x + 1.9444777f * y;
      b = x - 0.9459779f * y;
      pcm[i] = int16_t(fmaxf(-32768.f, fminf(32767.f, y)));
    }
  }
 private:
  float a = 0, b = 0;
};

// Keep quiet syllables at 25% across short pauses, 12.5% after 400 ms.
class SpeechEnvelope {
 public:
  void reset() { gain = 640; quiet = 0; }
  void apply(int16_t* pcm, size_t count, bool speech) {
    if (speech) quiet = 0;
    for (size_t i = 0; i < count; ++i) {
      if (!speech && quiet < 6401) ++quiet;
      int target = speech ? 640 : quiet > 6400 ? 80 : 160;
      if (gain < target) gain += target - gain < 3 ? target - gain : 3;
      else if (gain > target) gain -= gain - target < 3 ? gain - target : 3;
      pcm[i] = int32_t(pcm[i]) * gain / 640;
    }
  }
 private:
  int gain = 640;
  unsigned quiet = 0;
};

// Fixed lookahead: release one frame per input after filling the ring.
// Mark retained onset frames on speech, without a burst or a later gap.
template <size_t Frames, size_t Samples>
class VoicePreroll {
 public:
  void reset() { count = head = 0; }

  template <typename Send>
  void push(int16_t* storage, int16_t* input, bool open, Send send) {
    if (!storage) {
      send(input, open);
      return;
    }
    if (open) {
      for (size_t i = 0; i < count; ++i) voiced[(head + i) % Frames] = true;
    }
    if (count == Frames) {
      send(storage + head * Samples, voiced[head]);
      head = (head + 1) % Frames;
      --count;
    }
    size_t tail = (head + count) % Frames;
    memcpy(storage + tail * Samples, input, Samples * sizeof(int16_t));
    voiced[tail] = open;
    ++count;
  }

 private:
  bool voiced[Frames] = {};
  size_t count = 0, head = 0;
};

// All counters are bytes of PCM16 on this conversation. Discarded audio
// (interrupt or mute) releases capacity too. Only the socket task writes.
struct PlaybackCredit {
  uint32_t seq = 0, received = 0, reported = 0, seen = 0, lastMs = 0;
  void reset(uint32_t id) {
    seq = id;
    received = reported = seen = lastMs = 0;
  }
  bool due(uint32_t now, size_t queued) const {
    if (!seq || queued > received || now - lastMs < 160) return false;
    uint32_t retired = received - queued;
    return retired > reported || received > seen;
  }
  void sent(uint32_t now, uint32_t bytes) {
    lastMs = now;
    reported = bytes;
    seen = received;
  }
};

// The player adds two network frames after a gap and reduces the reserve
// by one after three uninterrupted replies.
class PlaybackTiming {
 public:
  static constexpr uint32_t ConversationIdleMs = 300000;
  static bool conversationExpired(uint32_t now, uint32_t activity, uint32_t words) {
    return now - activity >= ConversationIdleMs && now - words >= ConversationIdleMs;
  }
  // A dry buffer during a Wi-Fi stall is still part of the current turn.
  static bool muteUntilBoundary(bool muted, bool listening, bool ended) {
    return listening && (muted || !ended);
  }
  static bool speaking(uint32_t now, uint32_t played, bool ended) {
    return played && now - played < (ended ? 300u : 850u);
  }
  // Allow queued PCM, maximum prebuffer, echo tail and scheduler slack.
  static bool draining(uint32_t start, uint32_t now, uint32_t pcmMs, uint32_t tailMs) {
    return now - start < pcmMs + 480 + tailMs + 500;
  }
  // One server frame is 40 ms of 24 kHz PCM16 plus a four-byte WS header.
  // Never start another read solely for a partial frame, or wait for more data.
  static constexpr size_t FrameBytes = 1920;
  static bool catchUp(bool playing, unsigned frames, uint32_t elapsed, int available, size_t queued, bool credit = false) {
    return playing && frames < 4 && elapsed < 3 && available >= int(FrameBytes + 4) &&
           queued < (credit ? 95 : 4) * FrameBytes;
  }
  uint32_t target() const { return ms; }
  void gap() {
    ms = ms <= 400 ? ms + 80 : 480;
    stable = 0;
    interrupted = true;
  }
  void complete() {
    if (!interrupted && ++stable == 3) {
      if (ms > 240) ms -= 40;
      stable = 0;
    }
    interrupted = false;
  }
 private:
  uint32_t ms = 320;
  unsigned stable = 0;
  bool interrupted = false;
};
