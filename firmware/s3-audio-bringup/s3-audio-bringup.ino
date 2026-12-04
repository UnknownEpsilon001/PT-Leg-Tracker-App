// Step 3 of the voice assistant: prove the ESP32-S3 audio wiring before any of
// it moves into the controller. Plays the Thai cues from flash on the MAX98357,
// records from the INMP441, plays the recording back, and meters the mic.
// [TH] ขั้นที่ 3 ของผู้ช่วยเสียง: ทดสอบการต่อสายเสียงของ ESP32-S3 ก่อนย้ายเข้าคอนโทรลเลอร์จริง
//      เล่นเสียงแจ้งภาษาไทยจากแฟลชผ่าน MAX98357 อัดเสียงจาก INMP441 เล่นกลับ และวัดระดับไมค์
//
// Board: any ESP32-S3 N16R8 (16 MB flash, 8 MB octal PSRAM).
//   Tools: Flash Size 16MB, PSRAM "OPI PSRAM", USB CDC On Boot "Enabled",
//   Partition Scheme "ESP SR 16M" (esp_sr_16): it flashes the wake word model
//   and holds the cues in its 6 MB data partition.
//
// Wiring. These pins avoid the strapping pins (0, 3, 45, 46), USB (19, 20),
// flash and octal PSRAM (26-37), UART0 (43, 44) and the RGB LED (48) that S3
// boards commonly put on fixed pins.
// [TH] ขาที่เลือกหลบขาสตแรปปิง ขา USB ขาแฟลชและ PSRAM ขา UART0 และไฟ RGB ที่บอร์ด S3 ส่วนใหญ่ใช้อยู่
//
//   INMP441 mic        S3          MAX98357 amp       S3
//   VDD                3V3         VIN                5V (or 3V3, quieter)
//   GND                GND         GND                GND
//   SCK                GPIO 4      BCLK               GPIO 15
//   WS                 GPIO 5      LRC                GPIO 16
//   SD                 GPIO 6      DIN                GPIO 17
//   L/R                GND         SD, GAIN           leave open
//                                  speaker + / -      4-8 ohm speaker
//
//   Talk button: GPIO 7 to GND, momentary. Saying "Hi ESP" does the same.
//
// Serial monitor at 115200, then type a letter:
//   h  help          c  list cues        1-9  play cue n     a  play all cues
//   t  1 kHz tone    r  record 3 s       p    play recording m  mic meter on/off
//   i  board info    v  talk to the AI (same as the button)
//
// Load the cues first: firmware/tools/load-s3-cues.ps1. For v and the button,
// copy voice_config.example.h to voice_config.h and fill in Wi-Fi and server.

#include <ESP_I2S.h>
#include <ESP_SR.h>
#include <esp_ns.h>
#include <LittleFS.h>
#include <vector>

#include "voice.h"

static constexpr int PIN_TALK_BTN = 7;

static constexpr int PIN_MIC_SCK = 4;
static constexpr int PIN_MIC_WS = 5;
static constexpr int PIN_MIC_SD = 6;
static constexpr int PIN_AMP_BCLK = 15;
static constexpr int PIN_AMP_LRC = 16;
static constexpr int PIN_AMP_DIN = 17;

static constexpr uint32_t MIC_RATE = 16000;  // what Gemini Live takes
static constexpr uint32_t RECORD_SEC = 3;

// Calibration knobs: real parts differ, tune these on the bench.
// [TH] ค่าปรับเทียบ ชิ้นส่วนจริงต่างกัน ให้ปรับที่หน้าโต๊ะทดลอง
// INMP441 sends 24-bit samples in 32-bit slots; the I2S driver keeps the top 16
// bits, the format ESP-SR wants. That is quiet for a voice at arm's length, so
// the copy the sketch and the AI get is multiplied by micGain (4 = +12 dB).
// Lower it if recordings clip. The wake word sees the unamplified signal.
// [TH] INMP441 ส่งตัวอย่าง 24 บิตในช่อง 32 บิต ไดรเวอร์ I2S เก็บไว้ 16 บิตบนตามที่ ESP-SR ต้องการ
//      เสียงจึงเบา สำเนาที่สเก็ตช์และ AI ได้จะคูณด้วย micGain (4 = +12 dB) ถ้าเสียงแตกให้ลดลง
//      ตัวตรวจคำปลุกได้สัญญาณที่ยังไม่ขยาย
static int micGain = 4;
// Output volume, 0-256. The MAX98357 is loud at full scale on a small speaker.
// [TH] ความดังขาออก 0-256 MAX98357 ดังมากที่ค่าเต็มกับลำโพงเล็ก
static int volume = 128;

static I2SClass micI2s;
static I2SClass ampI2s;
static int16_t *recording = nullptr;  // in PSRAM
static size_t recordedSamples = 0;
static bool meterOn = false;
static std::vector<String> cues;

// Echo to both the native USB port and UART0, so the output shows up on
// whichever port the board's USB socket is wired to.
// [TH] พิมพ์ออกทั้งพอร์ต USB ในตัวและ UART0 จะได้เห็นผลไม่ว่าช่อง USB ของบอร์ดต่อกับพอร์ตไหน
void say(const char *fmt, ...) {
  char line[160];
  va_list ap;
  va_start(ap, fmt);
  vsnprintf(line, sizeof line, fmt, ap);
  va_end(ap);
  Serial.print(line);
  Serial0.print(line);
}

void ampRate(uint32_t rate) {
  ampI2s.configureTX(rate, I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_MONO);
}

void ampWrite(int16_t *samples, size_t n) {
  for (size_t i = 0; i < n; i++) samples[i] = (int32_t)samples[i] * volume / 256;
  ampI2s.write((uint8_t *)samples, n * 2);
}

static void loadCueList() {
  cues.clear();
  File dir = LittleFS.open("/");
  for (File f = dir.openNextFile(); f; f = dir.openNextFile()) {
    String name = f.name();
    if (name.endsWith(".wav")) cues.push_back("/" + name);
  }
  std::sort(cues.begin(), cues.end());
}

// Minimal WAV reader: finds fmt and data, accepts 8-bit unsigned or 16-bit
// signed mono PCM. The existing cue files are 8-bit at 22050 Hz.
// [TH] ตัวอ่าน WAV แบบย่อ รับ PCM โมโน 8 บิตไม่มีเครื่องหมาย หรือ 16 บิตมีเครื่องหมาย
void playWav(const String &path) {
  File f = LittleFS.open(path, "r");
  if (!f) {
    say("cannot open %s\n", path.c_str());
    return;
  }
  uint8_t hdr[12];
  if (f.read(hdr, 12) != 12 || memcmp(hdr, "RIFF", 4) || memcmp(hdr + 8, "WAVE", 4)) {
    say("%s: not a WAV file\n", path.c_str());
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
    say("%s: need mono 8/16-bit PCM (got fmt %u, %u ch, %u bit, %lu Hz)\n", path.c_str(), format,
        channels, bits, (unsigned long)rate);
    return;
  }
  say("playing %s: %lu Hz %u-bit, %.2f s\n", path.c_str(), (unsigned long)rate, bits,
      dataLeft / (float)(rate * bits / 8));
  ampRate(rate);
  static uint8_t raw[1024];
  static int16_t out[1024];
  while (dataLeft) {
    size_t want = min((size_t)dataLeft, sizeof raw);
    size_t got = f.read(raw, want);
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

static void tone() {
  say("1 kHz tone, 1 s\n");
  ampRate(16000);
  static int16_t buf[160];  // one 1 kHz period is 16 samples at 16 kHz
  for (int block = 0; block < 100; block++) {
    for (int i = 0; i < 160; i++) buf[i] = (int16_t)(12000 * sinf(2 * PI * (i % 16) / 16.0f));
    ampWrite(buf, 160);
  }
}

// Reads up to n mic samples, scaled to 16-bit. Returns how many it got.
// [TH] อ่านตัวอย่างเสียงไมค์ได้สูงสุด n ค่า ปรับเป็น 16 บิตแล้ว คืนจำนวนที่อ่านได้
// Also counts, for the clipping check, the peak before and after micGain and how
// many samples the gain pushed past 16 bits. Peaks are int32 so -32768 reads as
// 32768. micStatsReport() prints and clears them.
// [TH] นับไว้ตรวจเสียงแตกด้วย: ค่ายอดก่อนและหลังคูณ micGain และจำนวนตัวอย่างที่เกิน 16 บิต
//      เก็บยอดเป็น int32 เพื่อให้ -32768 แสดงเป็น 32768 micStatsReport() พิมพ์แล้วล้างค่า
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

// Noise suppression: ESP-SR's WebRTC suppressor, on the raw samples before
// micGain so a loud noise peak cannot clip first. It only takes 10 ms frames
// (160 samples). Off by default until the bench has chosen a gain; the n key
// steps off -> mild -> medium -> aggressive.
// [TH] ตัดเสียงรบกวน: ใช้ตัวตัดเสียงรบกวน WebRTC ของ ESP-SR กับตัวอย่างดิบก่อนคูณ micGain
//      เสียงรบกวนดัง ๆ จะได้ไม่ทำให้เสียงแตกก่อน รับเฉพาะเฟรม 10 ms (160 ตัวอย่าง)
//      ปิดไว้ก่อนจนกว่าจะเลือกค่าเกนที่หน้าโต๊ะได้ ปุ่ม n สลับ ปิด -> เบา -> กลาง -> แรง
static constexpr size_t NS_FRAME = 160;
static int nsMode = 0;  // 0 off, 1 mild, 2 medium, 3 aggressive
static ns_handle_t ns = nullptr;
static const char *const NS_NAMES[] = {"off", "mild", "medium", "aggressive"};

static void nextNs() {
  nsMode = (nsMode + 1) % 4;
  if (ns) ns_destroy(ns);
  ns = nsMode ? ns_pro_create(10, nsMode - 1, MIC_RATE) : nullptr;
  if (nsMode && !ns) {
    nsMode = 0;
    say("noise suppression: could not create it, staying off\n");
    return;
  }
  say("noise suppression %s, %lu bytes heap free\n", NS_NAMES[nsMode], (unsigned long)ESP.getFreeHeap());
}

// What the AI hears: whole 10 ms frames, suppressed, then amplified and counted.
// n is rounded down to whole frames. A read that times out mid-frame drops the
// partial frame, so callers stay frame-aligned.
// [TH] เสียงที่ AI ได้ยิน: อ่านเป็นเฟรม 10 ms เต็ม ตัดเสียงรบกวน แล้วขยายและนับ
//      n ปัดลงเป็นเฟรมเต็ม ถ้าการอ่านหมดเวลากลางเฟรม จะทิ้งเฟรมที่ไม่ครบ ผู้เรียกจึงได้เฟรมเต็มเสมอ
size_t micReadClean(int16_t *out, size_t n) {
  n -= n % NS_FRAME;
  size_t got = 0;
  while (got < n) {
    size_t r = micI2s.readBytes((char *)(out + got), (n - got) * 2) / 2;
    if (!r) break;
    got += r;
  }
  got -= got % NS_FRAME;
  if (ns) {
    static int16_t clean[NS_FRAME];
    for (size_t f = 0; f < got; f += NS_FRAME) {
      ns_process(ns, out + f, clean);
      memcpy(out + f, clean, sizeof(clean));
    }
  }
  micGainAndCount(out, got);
  return got;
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

// --- wake word ---------------------------------------------------------------
// ESP-SR's WakeNet listens for "Hi ESP" until the custom MedFlex model exists.
// It reads the mic itself, so anything else that reads the mic pauses it first.
// [TH] WakeNet ของ ESP-SR ฟังคำว่า "Hi ESP" ไปก่อนจนกว่าจะมีโมเดล MedFlex ของเราเอง
//      มันอ่านไมค์เอง งานอื่นที่จะอ่านไมค์ต้องหยุดมันก่อน
static volatile bool wakeHeard = false;
static bool srPaused = false;
static bool srReady = false;

static void onSrEvent(sr_event_t event, int, int) {
  if (event == SR_EVENT_WAKEWORD) wakeHeard = true;
}

static void srPause() {
  if (srReady && !srPaused) ESP_SR.pause();
  srPaused = true;
}

static void srResume() {
  if (srReady && srPaused) {
    ESP_SR.setMode(SR_MODE_WAKEWORD);
    ESP_SR.resume();
  }
  srPaused = false;
  wakeHeard = false;
}

// Short rising beep: "I heard you, talk now".
// [TH] เสียงบี๊ปสั้นขาขึ้น บอกว่า "ได้ยินแล้ว พูดได้เลย"
static void wakeBeep() {
  ampRate(16000);
  static int16_t buf[160];
  for (int block = 0; block < 25; block++) {
    float f = block < 12 ? 880 : 1320;
    for (int i = 0; i < 160; i++) buf[i] = (int16_t)(8000 * sinf(2 * PI * f * (block * 160 + i) / 16000));
    ampWrite(buf, 160);
  }
}

static void record() {
  size_t total = MIC_RATE * RECORD_SEC;
  if (!recording) recording = (int16_t *)ps_malloc(total * 2);
  if (!recording) {
    say("no PSRAM: check the PSRAM option is OPI\n");
    return;
  }
  say("recording %lu s, talk now...\n", (unsigned long)RECORD_SEC);
  recordedSamples = 0;
  micStatsReset();
  while (recordedSamples < total) recordedSamples += micReadClean(recording + recordedSamples, total - recordedSamples);
  micStatsReport("recorded");
}

static void playRecording() {
  if (!recordedSamples) {
    say("nothing recorded yet, press r first\n");
    return;
  }
  say("playing back %.1f s\n", recordedSamples / (float)MIC_RATE);
  ampRate(MIC_RATE);
  static int16_t buf[512];
  for (size_t i = 0; i < recordedSamples; i += 512) {
    size_t n = min((size_t)512, recordedSamples - i);
    memcpy(buf, recording + i, n * 2);
    ampWrite(buf, n);
  }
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

// Steps micGain 4 -> 2 -> 1 -> 4 so the bench can compare without a reflash.
// [TH] สลับ micGain 4 -> 2 -> 1 -> 4 เทียบที่หน้าโต๊ะได้โดยไม่ต้องแฟลชใหม่
static void nextGain() {
  micGain = micGain == 4 ? 2 : micGain == 2 ? 1 : 4;
  say("micGain %d (%+.0f dB)\n", micGain, 20 * log10f(micGain));
}

static void info() {
  say("chip %s rev %d, flash %lu MB, PSRAM %lu KB free\n", ESP.getChipModel(), ESP.getChipRevision(),
      (unsigned long)(ESP.getFlashChipSize() >> 20), (unsigned long)(ESP.getFreePsram() >> 10));
  say("LittleFS %lu / %lu KB used, %u cue(s)\n", (unsigned long)(LittleFS.usedBytes() >> 10),
      (unsigned long)(LittleFS.totalBytes() >> 10), (unsigned)cues.size());
}

static void help() {
  say("\nS3 audio bring-up. h help, c cues, 1-9 play cue, a all cues, t tone,\n"
      "r record %lus, p play recording, m mic meter, g mic gain 4/2/1,\n"
      "n noise suppression off/mild/medium/aggressive, l silence level, i info,\n"
      "v talk to the AI (prints its clipping count when it ends)\n",
      (unsigned long)RECORD_SEC);
}

static void listCues() {
  if (cues.empty()) say("no .wav files in flash: run firmware/tools/load-s3-cues.ps1\n");
  for (size_t i = 0; i < cues.size(); i++) say("  %u  %s\n", (unsigned)(i + 1), cues[i].c_str());
}

void setup() {
  Serial.begin(115200);
  Serial0.begin(115200);
  delay(1500);  // give the USB port time to enumerate

  micI2s.setPins(PIN_MIC_SCK, PIN_MIC_WS, -1, PIN_MIC_SD);
  if (!micI2s.begin(I2S_MODE_STD, MIC_RATE, I2S_DATA_BIT_WIDTH_32BIT, I2S_SLOT_MODE_MONO,
                    I2S_STD_SLOT_LEFT))
    say("mic I2S failed to start\n");
  // Keep the top 16 bits of each 32-bit slot: the format ESP-SR reads.
  // [TH] เก็บ 16 บิตบนของแต่ละช่อง 32 บิต ซึ่งเป็นรูปแบบที่ ESP-SR อ่าน
  micI2s.configureRX(MIC_RATE, I2S_DATA_BIT_WIDTH_32BIT, I2S_SLOT_MODE_MONO,
                     I2S_RX_TRANSFORM_32_TO_16);
  ampI2s.setPins(PIN_AMP_BCLK, PIN_AMP_LRC, PIN_AMP_DIN);
  if (!ampI2s.begin(I2S_MODE_STD, 22050, I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_MONO))
    say("amp I2S failed to start\n");

  if (!LittleFS.begin(true)) say("LittleFS mount failed\n");
  loadCueList();
  pinMode(PIN_TALK_BTN, INPUT_PULLUP);
  voiceBegin();
  // ESP-SR wants at least one command phrase. It never leaves wake-word mode
  // here, so the phrase is never listened for.
  // [TH] ESP-SR ต้องมีวลีคำสั่งอย่างน้อยหนึ่งวลี แต่ที่นี่ไม่ออกจากโหมดคำปลุกเลย จึงไม่เคยถูกฟัง
  // WAKE_WORD 0: ESP_SR.begin() on core 3.3.11 panics while building the
  // MultiNet commands (multinet7_quantized.c build_fsts), with heap and PSRAM
  // free, so the S3 boot-looped. Off until that is fixed; the talk button and
  // the v key do not use ESP-SR.
  // [TH] WAKE_WORD 0: ESP_SR.begin() บนคอร์ 3.3.11 แครชตอนสร้างคำสั่ง MultiNet ทั้งที่ RAM และ PSRAM ว่าง
  //      S3 จึงรีบูตวน ปิดไว้จนกว่าจะแก้ได้ ปุ่มพูดและปุ่ม v ไม่ได้ใช้ ESP-SR
#ifndef WAKE_WORD
#define WAKE_WORD 0
#endif
#if WAKE_WORD
  static const sr_cmd_t unused[] = {{0, "hello"}};
  ESP_SR.onEvent(onSrEvent);
  srReady = ESP_SR.begin(micI2s, unused, 1, SR_CHANNELS_MONO, SR_MODE_WAKEWORD, "M");
  say(srReady ? "wake word: say \"Hi ESP\"\n"
              : "wake word failed to start: flash with PartitionScheme=esp_sr_16\n");
#else
  say("wake word off: press the talk button or send v to talk to the AI\n");
#endif
  info();
  help();
  listCues();
}

// True once per press, after 50 ms of steady contact.
// [TH] คืนค่า true ครั้งเดียวต่อการกด เมื่อหน้าสัมผัสนิ่งครบ 50 ms
static bool talkPressed() {
  static bool last = false, stable = false;
  static uint32_t since = 0;
  bool down = digitalRead(PIN_TALK_BTN) == LOW;
  if (down != last) {
    last = down;
    since = millis();
  }
  if (millis() - since < 50 || down == stable) return false;
  stable = down;
  return down;
}

void loop() {
  int c = Serial.available() ? Serial.read() : Serial0.available() ? Serial0.read() : -1;
  bool woke = wakeHeard && !voiceActive();
  // c < 0: a serial command that arrived this pass is handled, not swallowed.
  if (c < 0 && !voiceActive() && !meterOn && voiceCheckinDue()) {
    // The session just ended: the assistant opens by asking about pain.
    // [TH] รอบเพิ่งจบ ผู้ช่วยจะเปิดบทสนทนาด้วยการถามเรื่องความปวด
    srPause();
    wakeBeep();
    voiceStartCheckin();
  } else if (woke || c == 'v' || talkPressed()) {
    meterOn = false;  // the conversation owns the mic
    bool starting = !voiceActive();
    srPause();
    if (woke) say("[WAKE] heard \"Hi ESP\"\n");
    if (starting) wakeBeep();
    voiceToggle();
  } else if (voiceActive()) {
    // other commands wait until the conversation ends
  } else if (c >= '1' && c <= '9') {
    size_t i = c - '1';
    if (i < cues.size()) playWav(cues[i]);
    else say("no cue %c\n", c);
  } else if (c == 'a') {
    for (auto &cue : cues) playWav(cue);
  } else if (c == 't') tone();
  else if (c == 'r') {
    srPause();
    record();
  } else if (c == 'p') playRecording();
  else if (c == 'm') {
    meterOn = !meterOn;
    if (meterOn) srPause();
  } else if (c == 'g') nextGain();
  else if (c == 'n') nextNs();
  else if (c == 'l') voiceLevelNext();
  else if (c == 'i') info();
  else if (c == 'c') listCues();
  else if (c == 'h') help();
  voiceTick();
  if (meterOn && !voiceActive()) meterTick();
  // Back to listening for the wake word once nothing else needs the mic.
  // [TH] กลับไปฟังคำปลุกเมื่อไม่มีงานอื่นใช้ไมค์แล้ว
  if (srPaused && !voiceActive() && !meterOn) srResume();
}
