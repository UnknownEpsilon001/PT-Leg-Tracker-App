// Closed-loop host replay for the 40 ms voice stream. One ordered TCP
// connection in each direction, independent mic polling and speaker clocks.
// Candidate windows include in-flight data, not just the board's ring.
#include "../pt-leg-controller/voice_timing.h"
#include <cassert>
#include <cstdio>
#include <algorithm>
#include <deque>
#include <vector>

struct Result { int silent=0, gaps=0, peak=0, first=-1; };
static Result simulate(int window, int seed, int scenario) {
  const int mic = (seed % 3 == 0 ? 45 : seed % 3 == 1 ? 32 : 16);
  unsigned rng = 2654435761u * unsigned(seed+1);
  auto jitter = [&]() { rng = rng * 1664525u + 1013904223u; return int(rng >> 24); };
  const int duration = scenario == 0 ? 0 : scenario == 1 ? 700 + jitter()*4 :
                       scenario == 2 ? 1500 + jitter()*5 : scenario == 5 ? 2600 + jitter()*5 : 900 + jitter()*3;
  const int rate = scenario == 3 ? 40 : 8; // time to generate 40 ms of PCM
  auto blocked = [&](int t) {
    return (t>=2700 && t<2700+duration) || (t>=7400 && t<7400+duration);
  };
  std::deque<int> net;
  struct Ack { int time, retired, received; };
  std::deque<Ack> acks;
  PlaybackCredit credit;
  credit.reset(window ? 1 : 0);
  PlaybackTiming timing;
  int sent=0, confirmed=0, received=0, arrived=0, played=0, queued=0, ready=0, next=0;
  int start=-1, empty=0, wire=0, reverse=0;
  bool running=false;
  Result result;
  for (int t=0; t<40000; ++t) {
    if (!blocked(t)) {
      while (!acks.empty() && acks.front().time <= t) {
        confirmed = acks.front().retired;
        received = acks.front().received;
        acks.pop_front();
      }
      while (!net.empty() && net.front()<=t) {
        ++ready;
        net.pop_front();
      }
    }
    // Up to 1.04 s for legacy pacing. The new sender limits its ramp to 4x.
    if (sent < 300 && t >= sent*rate && t >= next &&
        (window ? (sent+1)*40-confirmed <= window && (sent+1)*40-received <= 1000 : sent*40-t <= 1000)) {
      ++sent;
      wire = std::max(wire+1, t+10+jitter()/5);
      net.push_back(wire);
      if (window && sent*40-t >= 400) next = t+10;
    }
    if (t%mic==0) {
      unsigned frames = 0;
      while (ready && (!frames || PlaybackTiming::catchUp(running,frames,0,1924,queued*48,window!=0))) {
        --ready;
        ++frames;
        ++arrived;
        queued += 40;
        credit.received += 1920;
      }
      if (credit.due(t, queued*48)) {
        auto bytes = credit.received - queued*48;
        credit.sent(t,bytes);
        reverse=std::max(reverse+1,t+10+jitter()/5);
        acks.push_back({reverse,int(bytes/48),arrived*40});
      }
    }
    result.peak = std::max(result.peak,queued);
    assert(queued <= 4000 && (!window || queued<=window));
    if (scenario == 4 && t >= 1500 && t < 3250) continue; // local spoken cue
    if (running && !queued && ++empty >= 20) {
      running=false;
      timing.gap();
      ++result.gaps;
    }
    if (!running && queued) {
      if (start < 0) start=t;
      int goal=timing.target();
      if (queued>=goal || t-start>=goal || arrived==300) {
        running=true;
        start=-1;
        if (result.first<0) result.first=t;
      }
    }
    if (running && queued) {
      --queued;
      empty=0;
      if (++played==12000) return result;
    } else if (result.first>=0) ++result.silent;
  }
  assert(false);
  return result;
}

int main() {
  PlaybackCredit credit;
  credit.received = 1920;
  assert(!credit.due(200, 0));
  credit.reset(21);
  credit.received = 1920;
  assert(credit.due(200, 1920));
  credit.sent(200, 0);
  assert(!credit.due(360, 1920) && !credit.due(310, 0));
  assert(credit.due(360, 0));
  credit.sent(0xfffffff0u, 1920);
  credit.received += 1920;
  assert(!credit.due(100, 0) && credit.due(160, 0));
  credit.reset(22);
  assert(!credit.due(1000, 0));
  // 0 steady, 1 moderate and 2 heavy blackouts, 3 real-time source,
  // 4 overlapping local announcement, 5 very long blackouts.
  for (int scenario=0; scenario<6; ++scenario) {
    int baseline = 0, baseFirst = 0, baseGaps = 0;
    for (int window : {0,1600,2000,2400,2800,3200,3600,3800}) {
      int gaps=0, first=0, peak=0, total=0;
      std::vector<int> times;
      for (int seed=0; seed<100; ++seed) {
        auto r=simulate(window,seed,scenario);
        times.push_back(r.silent);
        gaps+=r.gaps;
        total+=r.silent;
        first+=r.first;
        peak=std::max(peak,r.peak);
      }
      if (!window) {
        baseline = total;
        baseFirst = first;
        baseGaps = gaps;
      } else if (window == 3800) {
        assert(first <= baseFirst + 1000 && peak <= window);
        assert(total <= baseline + 1000 && gaps <= baseGaps);
        if (scenario == 2 || scenario == 5) assert(total < baseline / 2);
      }
      std::sort(times.begin(),times.end());
      printf("%d %4d avg=%4d p95=%4d gaps=%3d first=%3d peak=%4d\n",
             scenario,window,total/100,times[94],gaps,first/100,peak);
    }
  }
}
