// Deterministic host replay. Model the receive queue separately from I2S.
#include "../pt-leg-controller/voice_timing.h"
#include <cassert>
#include <cstdio>
#include <vector>

struct Stats { int first = -1, gaps = 0, silent = 0, frames = 0; };

static Stats replay(const std::vector<int>& arrivals, int micMs, bool updated) {
  Stats s;
  PlaybackTiming timing;
  size_t delivered = 0, read = 0;
  int queued = 0, waitAt = -1, empty = 0;
  bool running = false;
  for (int now = 0; now < 60000; ++now) {
    while (delivered < arrivals.size() && arrivals[delivered] <= now) ++delivered;
    if (now % micMs == 0 && delivered > read) {
      unsigned frames = 1;
      while (updated && frames < delivered - read &&
             PlaybackTiming::catchUp(running, frames, 0, 1924, (queued+40*frames)*48)) ++frames;
      read += frames;
      queued += 40 * frames;
      assert(queued <= 4000);
    }
    if (running && !queued) {
      if (read == arrivals.size()) {
        s.frames = int(read);
        return s;
      }
      if (++empty >= 20) {
        running = false;
        ++s.gaps;
        timing.gap();
      }
    }
    if (!running && queued) {
      if (waitAt < 0) waitAt = now;
      int goal = timing.target();
      if (queued >= goal || now - waitAt >= goal || read == arrivals.size()) {
        running = true;
        waitAt = -1;
        if (s.first < 0) s.first = now;
      }
    }
    if (running && queued) {
      --queued;
      empty = 0;
    } else if (s.first >= 0) ++s.silent;
  }
  assert(false);
  return s;
}

int main() {
  assert(!PlaybackTiming::catchUp(true, 1, 0, 1923, 3000));
  assert(!PlaybackTiming::catchUp(true, 4, 0, 1924, 3000));
  assert(!PlaybackTiming::catchUp(true, 1, 3, 1924, 3000));
  assert(!PlaybackTiming::catchUp(true, 1, 0, 1924, 7680));
  assert(!PlaybackTiming::catchUp(false, 1, 0, 1924, 1920));
  assert(PlaybackTiming::catchUp(true, 1, 0, 1924, 1920));
  // 12 seconds of audio per reply. Cases 0/1: steady/bounded jitter.
  // 2: three long network stalls. 3: same stalls with a slow mic loop.
  // 4: slow mic with one second of server lead available from the start.
  // No TLS, DMA or actual task scheduling is simulated.
  for (int scenario = 0; scenario < 5; ++scenario) {
    int before = 0, after = 0, oldGaps = 0, newGaps = 0, oldFirst = 0, newFirst = 0;
    for (int run = 0; run < 100; ++run) {
      std::vector<int> arrivals;
      uint32_t seed = run+1;
      int last = 0;
      for (int i=0; i<300; ++i) {
        seed = seed*1664525u+1013904223u;
        int arrival = i*40;
        if (scenario) arrival += int(seed%101);
        if (scenario >= 2 && (i == 60 || i == 130 || i == 240)) arrival += 480 + int(seed%400);
        if (scenario == 4) arrival = arrival > 1000 ? arrival - 1000 : 0;
        if (arrival > last) last = arrival;
        arrivals.push_back(last);
      }
      int mic = scenario >= 3 ? 45 : 32;
      auto a = replay(arrivals, mic, false), b = replay(arrivals, mic, true);
      assert(a.frames == 300 && b.frames == 300);
      before += a.silent; after += b.silent;
      oldGaps += a.gaps; newGaps += b.gaps;
      oldFirst += a.first; newFirst += b.first;
    }
    printf("case %d: first %.1f->%.1f ms, silent %.1f->%.1f ms, gaps %d->%d per 100 replies\n",
           scenario,oldFirst/100.,newFirst/100.,before/100.,after/100.,oldGaps,newGaps);
    assert(newFirst <= oldFirst);
    assert(after <= before && newGaps <= oldGaps);
    if (scenario >= 3) assert(after < before);
  }
}
