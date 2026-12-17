#include "audio.h"
#include <atomic>

#include <ESP_I2S.h>
// Not called yet (the wake word is off), but esp_sr_16 uploads srmodels.bin to
// the model partition, and the core only puts that file in the build when the
// ESP_SR library is part of it. Without this include, the upload fails.
// [TH] ยังไม่ได้เรียกใช้ (คำปลุกปิดอยู่) แต่ esp_sr_16 ต้องอัปโหลด srmodels.bin
//      และคอร์จะใส่ไฟล์นั้นในบิลด์เฉพาะเมื่อมีไลบรารี ESP_SR ถ้าไม่ include ไว้ การอัปโหลดจะล้มเหลว
#include <ESP_SR.h>
#include <LittleFS.h>
#include <esp_ns.h>

#include "config.h"

static constexpr uint32_t MIC_RATE = 16000;  // what Gemini Live takes

// Calibration knobs: real parts differ, tune these on the bench.
// [TH] ค่าปรับเทียบ ชิ้นส่วนจริงต่างกัน ให้ปรับที่หน้าโต๊ะทดลอง
// INMP441 sends 24-bit samples in 32-bit slots; the I2S driver keeps the top 16
// bits, which is quiet for a voice at arm's length, so samples are multiplied
// by micGain. The bench (2026-12-04) chose 1: speech peaked at 4k-18k with no
// clipping, while gain 4 clipped 42% of samples. The g key steps 4/2/1.
// [TH] INMP441 ส่งตัวอย่าง 24 บิตในช่อง 32 บิต ไดรเวอร์ I2S เก็บไว้ 16 บิตบน
//      ตัวอย่างคูณด้วย micGain ที่หน้าโต๊ะเลือก 1 เพราะเสียงพูดสูงสุด 4k-18k ไม่แตก ส่วนเกน 4 แตก 42% ปุ่ม g สลับ 4/2/1
static int micGain = 1;
// Output volume, 0-256 (256 = full scale). Half was too quiet on the bench
// speaker; the + and - keys step it by 32.
// [TH] ความดังขาออก 0-256 (256 = เต็ม) ครึ่งเดียวเบาเกินไปกับลำโพงที่ทดสอบ ปุ่ม + และ - ปรับทีละ 32
static int volume = 256;

static I2SClass micI2s;
static I2SClass ampI2s;
static bool meterOn = false;

void say(const char *fmt, ...) {
  char line[200];
  va_list ap;
  va_start(ap, fmt);
  vsnprintf(line, sizeof line, fmt, ap);
  va_end(ap);
  Serial.print(line);
}

static uint32_t currentRate = 0;
static void setRate(uint32_t rate) {
  if (currentRate == rate) return;
  if (ampI2s.configureTX(rate, I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_MONO)) currentRate = rate;
}

// Never wait for a long WAV on the microphone or motor task.
static std::atomic_flag cueOwner = ATOMIC_FLAG_INIT;
bool ampClaimCue(uint32_t rate) {
  if (cueOwner.test_and_set()) return false;
  setRate(rate);
  return true;
}
void ampReleaseCue() { cueOwner.clear(); }
void ampRate(uint32_t rate) {
  if (ampClaimCue(rate)) ampReleaseCue();
}
struct CueRelease { ~CueRelease() { ampReleaseCue(); } };

size_t ampWrite(int16_t *samples, size_t n) {
  for (size_t i = 0; i < n; i++) samples[i] = (int32_t)samples[i] * volume / 256;
  return ampI2s.write((uint8_t *)samples, n * 2) / 2;
}

// Minimal WAV reader: finds fmt and data, accepts 8-bit unsigned or 16-bit
// signed mono PCM. The existing cue files are 8-bit at 22050 Hz.
// [TH] ตัวอ่าน WAV แบบย่อ รับ PCM โมโน 8 บิตไม่มีเครื่องหมาย หรือ 16 บิตมีเครื่องหมาย
void playWav(const char *path) {
  File f = LittleFS.open(path, "r");
  if (!f) {
    say("cannot open %s\n", path);
    return;
  }
  uint8_t hdr[12];
  if (f.read(hdr, 12) != 12 || memcmp(hdr, "RIFF", 4) || memcmp(hdr + 8, "WAVE", 4)) {
    say("%s: not a WAV file\n", path);
    return;
  }
  uint32_t rate = 0, dataLeft = 0;
  uint16_t bits = 0, channels = 0, format = 0;
  while (f.available() >= 8) {
    uint8_t ch[8];
    f.read(ch, 8);
    uint32_t len = ch[4] | ch[5] << 8 | ch[6] << 16 | (uint32_t)ch[7] << 24;
    if (!memcmp(ch, "fmt ", 4)) {
      uint8_t fmt[16];
      f.read(fmt, 16);
      format = fmt[0] | fmt[1] << 8;
      channels = fmt[2] | fmt[3] << 8;
      rate = fmt[4] | fmt[5] << 8 | fmt[6] << 16 | (uint32_t)fmt[7] << 24;
      bits = fmt[14] | fmt[15] << 8;
      f.seek(f.position() + len - 16 + (len & 1));
    } else if (!memcmp(ch, "data", 4)) {
      dataLeft = len;
      break;
    } else {
      f.seek(f.position() + len + (len & 1));
    }
  }
  if (format != 1 || channels != 1 || (bits != 8 && bits != 16) || !rate || !dataLeft) {
    say("%s: need mono 8/16-bit PCM (got fmt %u, %u ch, %u bit, %lu Hz)\n", path, format, channels,
        bits, (unsigned long)rate);
    return;
  }
  if (!ampClaimCue(rate)) return;
  CueRelease release;
  static uint8_t raw[1024];
  static int16_t out[1024];
  while (dataLeft) {
    size_t got = f.read(raw, min((size_t)dataLeft, sizeof raw));
    if (!got) break;
    dataLeft -= got;
    size_t n;
    if (bits == 8) {
      n = got;
      for (size_t i = 0; i < n; i++) out[i] = ((int16_t)raw[i] - 128) << 8;  // unsigned -> signed 16
    } else {
      n = got / 2;
      memcpy(out, raw, n * 2);
    }
    ampWrite(out, n);
  }
  // Flush with silence so the last real samples leave the DMA buffer.
  // [TH] ส่งความเงียบตามท้าย ให้ตัวอย่างเสียงจริงชุดสุดท้ายออกจากบัฟเฟอร์ DMA ให้หมด
  memset(out, 0, sizeof out);
  ampWrite(out, 1024);
}

// 120 ms of f1, then blocks2 x 10 ms of f2 (0 = f1 alone).
// [TH] f1 นาน 120 ms แล้วตามด้วย f2 นาน blocks2 x 10 ms (0 = มีแค่ f1)
static void chirp(float f1, float f2, int blocks2) {
  if (!ampClaimCue(16000)) return;
  CueRelease release;
  static int16_t buf[160];
  for (int block = 0; block < 12 + blocks2; block++) {
    float f = block < 12 ? f1 : f2;
    for (int i = 0; i < 160; i++) buf[i] = (int16_t)(8000 * sinf(2 * PI * f * (block * 160 + i) / 16000));
    ampWrite(buf, 160);
  }
}

void beep() { chirp(880, 1320, 13); }
void beepDown() { chirp(1320, 660, 13); }
void blip() { chirp(660, 0, 0); }

static void tone() {
  say("1 kHz tone, 1 s\n");
  if (!ampClaimCue(16000)) return;
  CueRelease release;
  static int16_t buf[160];  // one 1 kHz period is 16 samples at 16 kHz
  for (int block = 0; block < 100; block++) {
    for (int i = 0; i < 160; i++) buf[i] = (int16_t)(12000 * sinf(2 * PI * (i % 16) / 16.0f));
    ampWrite(buf, 160);
  }
}

// Clipping check: the peak before and after micGain, and how many samples the
// gain pushed past 16 bits. Peaks are int32 so -32768 reads as 32768.
// [TH] ตรวจเสียงแตก: ค่ายอดก่อนและหลังคูณ micGain และจำนวนตัวอย่างที่เกิน 16 บิต
//      เก็บยอดเป็น int32 เพื่อให้ -32768 แสดงเป็น 32768
static int32_t micRawPeak = 0, micOutPeak = 0;
static uint32_t micClipped = 0, micSamples = 0;
static bool micCounting = true;

static void micGainAndCount(int16_t *out, size_t got) {
  for (size_t i = 0; i < got; i++) {
    int32_t raw = out[i], v = raw * micGain;
    if (micCounting) {
      micRawPeak = max(micRawPeak, abs(raw));
      if (v > 32767 || v < -32768) micClipped++;
    }
    v = constrain(v, -32768, 32767);
    if (micCounting) micOutPeak = max(micOutPeak, abs(v));
    out[i] = (int16_t)v;
  }
  if (micCounting) micSamples += got;
}

size_t micRead(int16_t *out, size_t n) {
  size_t got = micI2s.readBytes((char *)out, n * 2) / 2;
  micGainAndCount(out, got);
  return got;
}

size_t micReadRaw(int16_t *out, size_t n) {
  size_t got = 0;
  while (got < n) {
    size_t r = micI2s.readBytes((char *)(out + got), (n - got) * 2) / 2;
    if (!r) break;
    got += r;
  }
  // Aggregate levels only. Never log or store PCM.
  static uint32_t blocks = 0, silent = 0, shortReads = 0, last = 0;
  static int peak = 0;
  int blockPeak = 0;
  for (size_t i = 0; i < got; ++i) blockPeak = max(blockPeak, abs((int)out[i]));
  ++blocks;
  if (!blockPeak) ++silent;
  if (got != n) ++shortReads;
  peak = max(peak, blockPeak);
  uint32_t now = millis();
  if (now - last >= 5000) {
    say("[MIC] I2S blocks=%lu zero=%lu short=%lu peak=%d\n",
        (unsigned long)blocks, (unsigned long)silent, (unsigned long)shortReads, peak);
    blocks = silent = shortReads = 0;
    peak = 0;
    last = now;
  }
  return got;
}

void micApplyGain(int16_t *s, size_t n) { micGainAndCount(s, n); }

// Noise suppression: ESP-SR's WebRTC suppressor, on the raw samples before
// micGain so a loud noise peak cannot clip first. It only takes 10 ms frames
// (160 samples). Starts at NS_DEFAULT; n steps it.
// [TH] ตัดเสียงรบกวนด้วย WebRTC ของ ESP-SR กับตัวอย่างดิบก่อนคูณ micGain รับเฉพาะเฟรม 10 ms
//      เริ่มที่ NS_DEFAULT ปุ่ม n สลับระดับ
static constexpr size_t NS_FRAME = 160;
static int nsMode = 0;  // 0 off, 1 mild, 2 medium, 3 aggressive
static ns_handle_t ns = nullptr;
static const char *const NS_NAMES[] = {"off", "mild", "medium", "aggressive"};
static constexpr int NS_DEFAULT = 1;  // mild on board, RNNoise runs on the server

static void setNs(int mode) {
  nsMode = mode;
  if (ns) ns_destroy(ns);
  ns = nsMode ? ns_pro_create(10, nsMode - 1, MIC_RATE) : nullptr;
  if (nsMode && !ns) {
    nsMode = 0;
    say("noise suppression: could not create it, staying off\n");
    return;
  }
  say("noise suppression %s, %lu bytes heap free\n", NS_NAMES[nsMode], (unsigned long)ESP.getFreeHeap());
}

static void nextNs() { setNs((nsMode + 1) % 4); }

// What the AI hears. n is rounded down to whole frames, and a read that times
// out mid-frame drops the partial frame, so callers stay frame-aligned.
// [TH] เสียงที่ AI ได้ยิน n ปัดลงเป็นเฟรมเต็ม ถ้าอ่านหมดเวลากลางเฟรมจะทิ้งเฟรมที่ไม่ครบ
size_t micReadClean(int16_t *out, size_t n) {
  n -= n % NS_FRAME;
  size_t got = 0;
  while (got < n) {
    size_t r = micI2s.readBytes((char *)(out + got), (n - got) * 2) / 2;
    if (!r) break;
    got += r;
  }
  got -= got % NS_FRAME;
  micClean(out, got);
  return got;
}

void micClean(int16_t *s, size_t n) {
  n -= n % NS_FRAME;
  if (ns) {
    static int16_t clean[NS_FRAME];
    for (size_t f = 0; f < n; f += NS_FRAME) {
      ns_process(ns, s + f, clean);
      memcpy(s + f, clean, sizeof(clean));
    }
  }
  micGainAndCount(s, n);
}

void micStatsCount(bool on) { micCounting = on; }

void micStatsReset() {
  micRawPeak = micOutPeak = 0;
  micClipped = micSamples = 0;
}

void micStatsReport(const char *what) {
  say("%s: noise suppression %s, gain %d, raw peak %ld, final peak %ld (%.1f dBFS), clipped %lu of %lu samples (%.2f%%)%s\n", what,
      NS_NAMES[nsMode], micGain, (long)micRawPeak, (long)micOutPeak, 20 * log10f(max(micOutPeak, (int32_t)1) / 32768.0f),
      (unsigned long)micClipped, (unsigned long)micSamples, micSamples ? 100.0f * micClipped / micSamples : 0.0f,
      micClipped ? " - CLIPPING: press g for a lower gain" : micOutPeak < 300 ? " - very quiet: check SD/WS/SCK and L/R to GND" : "");
  micStatsReset();
}

void audioBegin() {
  micI2s.setPins(PIN_MIC_SCK, PIN_MIC_WS, -1, PIN_MIC_SD);
  if (!micI2s.begin(I2S_MODE_STD, MIC_RATE, I2S_DATA_BIT_WIDTH_32BIT, I2S_SLOT_MODE_MONO, I2S_STD_SLOT_LEFT))
    say("audio: mic I2S failed to start\n");
  // Keep the top 16 bits of each 32-bit slot.
  // [TH] เก็บ 16 บิตบนของแต่ละช่อง 32 บิต
  micI2s.configureRX(MIC_RATE, I2S_DATA_BIT_WIDTH_32BIT, I2S_SLOT_MODE_MONO, I2S_RX_TRANSFORM_32_TO_16);
  ampI2s.setPins(PIN_AMP_BCLK, PIN_AMP_LRC, PIN_AMP_DIN);
  if (!ampI2s.begin(I2S_MODE_STD, 22050, I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_MONO))
    say("audio: amp I2S failed to start\n");
  if (!LittleFS.begin(true)) say("audio: LittleFS mount failed\n");
  // On from boot: in a home with a TV or a fan, speech was buried under noise
  // (2026-12-05). n still steps it.
  // [TH] เปิดตั้งแต่บูต เพราะในบ้านที่มีทีวีหรือพัดลม เสียงพูดจมอยู่ในเสียงรบกวน ปุ่ม n ยังสลับระดับได้
  setNs(NS_DEFAULT);
}

static void meterTick() {
  static uint32_t last = 0;
  int16_t buf[160];
  micReadClean(buf, 160);
  if (millis() - last < 200) return;
  last = millis();
  int bars = min(32, (int)(micOutPeak / 1024));
  char bar[33];
  memset(bar, '#', bars);
  bar[bars] = 0;
  say("mic raw %5ld out %5ld clip %4lu |%-32s|\n", (long)micRawPeak, (long)micOutPeak, (unsigned long)micClipped, bar);
  micStatsReset();
}

bool audioKey(int c) {
  if (c == 'g') {
    micGain = micGain == 4 ? 2 : micGain == 2 ? 1 : 4;
    say("micGain %d (%+.0f dB)\n", micGain, 20 * log10f(micGain));
  } else if (c == 'n') {
    nextNs();
  } else if (c == '+' || c == '-') {
    volume = constrain(volume + (c == '+' ? 32 : -32), 0, 256);
    say("volume %d / 256\n", volume);
  } else if (c == 'c') {
    // Every spoken cue in flash, in turn: a speaker test with real speech.
    // [TH] เล่นเสียงพูดทุกไฟล์ในแฟลชทีละไฟล์ ใช้ทดสอบลำโพงด้วยเสียงพูดจริง
    File dir = LittleFS.open("/");
    for (File f = dir.openNextFile(); f; f = dir.openNextFile()) {
      String name = String("/") + f.name();
      f.close();
      if (!name.endsWith(".wav")) continue;
      say("cue %s\n", name.c_str());
      playWav(name.c_str());
    }
  } else if (c == 'm') {
    meterOn = !meterOn;
  } else if (c == 't') {
    tone();
  } else if (c == 'i') {
    say("chip %s rev %d, flash %lu MB, PSRAM %lu KB free, heap %lu KB free, LittleFS %lu / %lu KB used\n",
        ESP.getChipModel(), ESP.getChipRevision(), (unsigned long)(ESP.getFlashChipSize() >> 20),
        (unsigned long)(ESP.getFreePsram() >> 10), (unsigned long)(ESP.getFreeHeap() >> 10),
        (unsigned long)(LittleFS.usedBytes() >> 10), (unsigned long)(LittleFS.totalBytes() >> 10));
  } else {
    return false;
  }
  return true;
}

void audioTick() {
  if (meterOn) meterTick();
}

void audioMeterOff() { meterOn = false; }
