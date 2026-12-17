#include "../pt-leg-controller/voice_timing.h"
#include "../pt-leg-controller/voice_caption.h"
#include "../pt-leg-controller/session_cue.h"
#include <cassert>
#include <cstdio>
#include <vector>
#include <string>
#include "../pt-leg-display/caption_page.h"

int main() {
  BootAnnouncement boot, muted, fault, late;
  for (int i = 0; i < 10000; ++i) assert(!boot.take(false, true, true));
  assert(boot.take(true, true, true));
  assert(!muted.take(true, false, true));
  assert(!fault.take(true, true, false));
  late.cancel();
  for (int i = 0; i < 10000; ++i) {
    assert(!boot.take(true, true, true));
    assert(!muted.take(true, true, true));
    assert(!fault.take(true, true, true));
    assert(!late.take(true, true, true));
  }
  SessionPlayer player;
  int16_t cuePcm[480];
  for (auto cue : {SessionCue::Boot, SessionCue::Start, SessionCue::Stop, SessionCue::Target}) {
    auto clip = sessionClip(cue);
    assert(clip.size > 24000 && clip.size < 48000);
    player.request(cue);
    size_t total = 0;
    int peak = 0;
    while (player.busy()) {
      size_t n = player.render(cuePcm, 480);
      assert(n <= 480 && total + n <= clip.size);
      for (size_t i=0; i<n; ++i) {
        assert(cuePcm[i] == (int(clip.data[total+i])-128)*256);
        if (cuePcm[i] > peak) peak = cuePcm[i];
      }
      total += n;
    }
    assert(total == clip.size && peak > 5000);
  }
  player.request(SessionCue::Boot);
  assert(player.render(cuePcm, 480) == 480);
  player.request(SessionCue::Start);
  assert(player.render(cuePcm, 480) == 480);
  for (int j=0; j<480; ++j)
    assert(cuePcm[j] == (int(sessionClip(SessionCue::Start).data[j])-128)*256);
  for (int i=0; i<10000; ++i) {
    player.request(SessionCue::Start);
    assert(player.render(cuePcm, 480) == 480);
    player.request(SessionCue::Stop);
    assert(player.render(cuePcm, 480) == 480);
    const auto clip = sessionClip(SessionCue::Stop);
    for (int j=0; j<480; ++j) assert(cuePcm[j] == (int(clip.data[j])-128)*256);
  }
  puts("One-shot boot, four embedded cues and 10000 start/stop interruptions passed");
  CaptionPair pair;
  VoiceCaption out;
  pair.add(false, "เจ็");
  pair.add(false, "บแล้ว");
  pair.add(true, "ได้ยินค่ะ");
  assert(pair.take(out) && !out.ai && !strcmp(out.text, "เจ็บแล้ว"));
  auto id = out.turn;
  assert(pair.take(out) && out.ai && out.turn == id && !strcmp(out.text, "ได้ยินค่ะ"));
  assert(!pair.take(out));
  pair.nextTurn = true;
  for (int i=0; i<200; ++i) pair.add(false, "หยุด");
  std::string expected, received;
  for (int i=0; i<200; ++i) expected += "หยุด";
  while (pair.take(out)) {
    assert(out.turn != id && strlen(out.text) <= 84 && (out.text[0] & 0xc0) != 0x80);
    received += out.text;
  }
  assert(received == expected);
  pair.add(true, expected.c_str());
  pair.nextTurn = true;
  pair.add(false, "ใหม่");
  received.clear();
  while (pair.take(out) && out.ai) received += out.text;
  assert(received == expected && !strcmp(out.text, "ใหม่"));
  auto width = [](const char*, size_t) { return 8; };
  char page[768];
  assert(captionPage("กิ่น", page, sizeof page, 8, 1, width) == strlen("กิ่"));
  assert(!strcmp(page, "กิ่"));
  for (int rows : {1, 2, 4}) {
    received.clear();
    for (size_t pos = 0; pos < expected.size();) {
      size_t n = captionPage(expected.c_str()+pos, page, sizeof page, 136, rows, width);
      assert(n > 0);
      for (char* p = page; *p; ++p) if (*p != '\n') received += *p;
      pos += n;
    }
    assert(received == expected);
  }
  pair.add(true, "a\\b\\\"c\\nd");
  pair.clear();
  assert(!pair.take(out));
  WakeDing bell;
  int16_t samples[WakeDing::Samples];
  assert(!bell.render(samples));
  bell.request();
  int peak = 0, blocks = 0;
  while (bell.render(samples)) {
    if (!blocks) assert(samples[0] == 0);
    for (int x : samples) {
      assert(abs(x) < 7000);
      if (abs(x) > peak) peak = abs(x);
    }
    assert(++blocks <= 5);
  }
  assert(blocks * WakeDing::Samples == WakeDing::Rate / 10);
  assert(peak > 4000 && samples[WakeDing::Samples - 1] == 0);
  bell.request();
  assert(bell.render(samples));
  bell.cancel();
  assert(!bell.render(samples));
  for (uint32_t start : {0u, 0xffffff00u}) {
    assert(PlaybackTiming::draining(start, start + 3279, 2000, 300));
    assert(!PlaybackTiming::draining(start, start + 3280, 2000, 300));
  }
  VoicePreroll<2, 2> gate;
  int16_t ring[4] = {};
  std::vector<int> stream;
  auto send = [&](int16_t* samples, bool open) {
    assert(samples[0] == -samples[1]);
    stream.push_back(open ? samples[0] : 0);
    samples[0] = samples[1] = 0;
  };
  auto push = [&](int16_t value, bool speech) {
    int16_t input[] = {value, (int16_t)-value};
    gate.push(ring, input, speech, send);
  };
  for (int i = 1; i <= 10000; ++i) {
    push(i, i % 13 == 0);
    if (i <= 2) { assert(stream.empty()); continue; }
    assert(stream.size() == (size_t)i - 2);
    int old = i - 2;
    bool onset = old % 13 == 0 || (old + 1) % 13 == 0 || i % 13 == 0;
    assert(stream.back() == (onset ? old : 0));
  }
  gate.reset();
  push(1, true);
  push(2, true);
  assert(stream.size() == 9998);
  push(3, false);
  assert(stream.back() == 1);
  int16_t sample[] = {4,-4};
  gate.push(nullptr, sample, true, send);
  assert(stream.back() == 4);
  SpeechEnvelope env;
  int16_t pcm[800];
  for (auto& val : pcm) val = 640;
  env.apply(pcm, 800, false);
  assert(pcm[0] == 637 && pcm[159] == 160 && pcm[799] == 160);
  for (auto& val : pcm) val = -640;
  env.apply(pcm, 800, true);
  assert(pcm[0] == -163 && pcm[159] == -640 && pcm[799] == -640);
  PlaybackTiming t;
  for (uint32_t at : {0u, 50000u, 0xfffffff0u}) {
    assert(!t.conversationExpired(at + 299999, at, at));
    assert(t.conversationExpired(at + 300000, at, at));
    assert(!t.conversationExpired(at + 300000, at + 299000, at));
    assert(!t.conversationExpired(at + 300000, at, at + 299000));
  }
  assert(t.speaking(1510, 1000, false));
  assert(!t.speaking(1510, 1000, true));
  assert(!t.speaking(1950, 1000, false));
  assert(!t.speaking(100, 0, false));
  assert(t.target() == 320);
  t.gap();
  assert(t.target() == 400);
  for (int i = 0; i < 20; i++) t.gap();
  assert(t.target() == 480);
  t.complete();
  t.complete();
  t.complete();
  assert(t.target() == 480);
  t.complete();
  assert(t.target() == 440);
  for (int i = 0; i < 60; i++) t.complete();
  assert(t.target() == 240);
  puts("PCM order, onset, reset, fallback and adaptive buffer passed");
}
