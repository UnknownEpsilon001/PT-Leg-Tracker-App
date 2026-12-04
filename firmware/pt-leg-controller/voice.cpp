#include "voice.h"

#include <ArduinoJson.h>
#include <LittleFS.h>
#include <Preferences.h>
#include <WebSocketsClient.h>
#include <WiFi.h>
#include <esp_aec.h>
#include <esp_heap_caps.h>
#include <freertos/semphr.h>
#include <freertos/stream_buffer.h>

#include "audio.h"
#include "config.h"
#include "net.h"
#include "server_ca.h"

#if __has_include("secrets.h")
#include "secrets.h"
#else
#include "secrets.example.h"
#endif

// The server sends 16-bit mono at 24 kHz in 40 ms frames, paced to stay at most
// 0.5 s ahead of playback, so 2 s of buffer never fills in normal use.
// [TH] เซิร์ฟเวอร์ส่งเสียง 24 kHz เป็นเฟรมละ 40 ms และคุมให้นำหน้าการเล่นไม่เกิน 0.5 วินาที
static constexpr uint32_t PLAY_RATE = 24000;
static constexpr size_t PLAY_BUF_BYTES = PLAY_RATE * 2 * 2;
static constexpr size_t SEND_SAMPLES = 800;  // 50 ms of 16 kHz mic audio per message
static constexpr uint32_t SILENCE_CLOSE_MS = 5000;
static constexpr uint32_t CONNECT_TIMEOUT_MS = 10000;
static constexpr uint32_t MAX_TALK_MS = 120000;  // 2 min per conversation
// Keep the mic shut this long after the speaker stops, so its tail is not sent
// back as the patient's words.
// [TH] ปิดไมค์ต่ออีกเท่านี้หลังลำโพงหยุด เพื่อไม่ให้หางเสียงถูกส่งกลับไปเป็นคำพูดของผู้ป่วย
static constexpr uint32_t ECHO_TAIL_MS = 300;
// Calibration knob: mic peak that counts as speech for the silence timer. A
// noisy room needs it higher, or the room keeps the conversation open. The l key
// steps it, and the choice is saved, so it survives a power cycle.
// [TH] ค่าปรับเทียบ: ระดับเสียงไมค์ที่ถือว่ามีคนพูด ใช้กับตัวจับเวลาความเงียบเท่านั้น
//      ห้องที่เสียงดังต้องตั้งสูงขึ้น ปุ่ม l สลับค่า และค่าที่เลือกถูกบันทึกไว้
static constexpr int16_t VOICE_LEVELS[] = {800, 1300, 2000, 3000, 5000, 8000};
static int16_t voiceLevel = 1300;

// Barge-in: while the reply plays, the mic keeps streaming through ESP-SR's echo
// canceller, which subtracts a 16 kHz copy of what the speaker is playing. The
// user's voice survives, Gemini hears it and interrupts itself, and the
// "interrupted" message clears the reply buffer. The e key turns it off, which
// brings back the old half-duplex mute.
// [TH] พูดแทรกได้: ระหว่างเล่นเสียงตอบ ไมค์ยังส่งต่อผ่านตัวตัดเสียงสะท้อนของ ESP-SR ซึ่งลบสำเนา 16 kHz
//      ของเสียงที่ลำโพงเล่นอยู่ออก เสียงผู้ใช้จึงเหลืออยู่ Gemini ได้ยินแล้วหยุดพูดเอง
//      ข้อความ "interrupted" จะล้างบัฟเฟอร์เสียงตอบ ปุ่ม e ปิดฟีเจอร์นี้ กลับไปปิดไมค์ระหว่างเล่นแบบเดิม
static bool aecOn = true;
static aec_handle_t* aec = nullptr;
static int aecChunk = 0;
static int16_t *aecMic, *aecRef, *aecOut;
static StreamBufferHandle_t refBuf;
static constexpr size_t REF_BUF_BYTES = 16000;  // 0.5 s of 16 kHz speaker copy
// Calibration knob: the most speaker copy allowed to queue ahead of the mic.
// More than the echo canceller's filter covers and it can no longer line up.
// [TH] ค่าปรับเทียบ: สำเนาเสียงลำโพงที่ยอมให้ค้างนำหน้าไมค์มากที่สุด เกินช่วงที่ตัวกรองครอบคลุมจะจับคู่ไม่ได้
static constexpr size_t REF_MAX_LEAD = 1600;  // samples, 100 ms

enum class State { Idle, Connecting, Listening };
static State state = State::Idle;
static WebSocketsClient ws;
static StreamBufferHandle_t playBuf;
static volatile uint32_t lastPlayMs = 0;
// Playback health, printed when a conversation ends: bytes dropped because the
// buffer was full, and gaps where the buffer ran dry mid-reply (heard as
// crackle). Each reply's normal end counts as one gap.
// [TH] สถานะการเล่นเสียง พิมพ์ตอนจบบทสนทนา: ไบต์ที่ทิ้งเพราะบัฟเฟอร์เต็ม และช่วงที่บัฟเฟอร์ว่างกลางคำตอบ (ได้ยินเป็นเสียงแตก)
static volatile uint32_t playDropped = 0, playGaps = 0;
// A reply starts once this much is queued (or after the same time), so network
// jitter does not starve the speaker in its first words.
// [TH] เริ่มเล่นคำตอบเมื่อมีเสียงรอคิวเท่านี้ (หรือรอครบเวลาเท่านี้) เพื่อไม่ให้เสียงขาดช่วงต้นเพราะเครือข่ายกระตุก
static constexpr uint32_t PREBUF_MS = 200;
static constexpr size_t PREBUF_BYTES = PLAY_RATE * 2 * PREBUF_MS / 1000;
static uint32_t lastActivityMs = 0;
static uint32_t startedMs = 0;
static bool gotReady = false;
static int16_t micBuf[SEND_SAMPLES];
static size_t micFill = 0;
static volatile bool checkinWanted = false;

// Where to connect, from the controller's own settings. Written by loop() on
// core 1, read by the voice task, so it sits behind a lock.
// [TH] ปลายทางที่จะเชื่อมต่อ มาจากค่าตั้งค่าของคอนโทรลเลอร์ loop() เขียน งานเสียงอ่าน จึงต้องมีล็อก
static SemaphoreHandle_t cfgLock = nullptr;
static String cfgHost, cfgDevice;
static uint16_t cfgPort = 0;
static bool cfgTls = false;

struct Url {
  bool tls;
  String host;
  uint16_t port;
};

// "https://host[:port][/...]" or "http://..."; port 0 when the URL is unusable.
static Url parseUrl(String u) {
  Url r{u.startsWith("https://"), "", 0};
  int start = r.tls ? 8 : u.startsWith("http://") ? 7 : -1;
  if (start < 0) return r;
  u = u.substring(start);
  int slash = u.indexOf('/');
  if (slash >= 0) u = u.substring(0, slash);
  int colon = u.indexOf(':');
  r.host = colon >= 0 ? u.substring(0, colon) : u;
  r.port = colon >= 0 ? u.substring(colon + 1).toInt() : r.tls ? 443 : 80;
  return r;
}

void voiceConfigure(const DeviceSettings& s) {
  Url u = parseUrl(s.serverUrl);
  xSemaphoreTake(cfgLock, portMAX_DELAY);
  cfgHost = u.host;
  cfgPort = u.port;
  cfgTls = u.tls;
  cfgDevice = s.deviceCode;
  xSemaphoreGive(cfgLock);
}

void voiceSessionEnded() { checkinWanted = true; }

static const char* stateName(State s) {
  return s == State::Idle ? "idle" : s == State::Connecting ? "connecting" : "listening";
}

static void setState(State s) {
  if (s == state) return;
  state = s;
  say("[VOICE] %s\n", stateName(s));
}

static bool playing() {
  return xStreamBufferBytesAvailable(playBuf) > 0 || millis() - lastPlayMs < ECHO_TAIL_MS;
}

// Drains the reply buffer into the amp. Its own task, so playback never waits
// on the WebSocket or the mic.
// [TH] ดึงเสียงตอบจากบัฟเฟอร์ส่งเข้าแอมป์ เป็นงานแยก การเล่นเสียงจึงไม่ต้องรอ WebSocket หรือไมค์
// The echo canceller's reference: what the speaker plays, 24 kHz down to the
// mic's 16 kHz. Every 3 input samples give 2: the first as is, and the point
// halfway between the next two, which is where the second output falls.
// [TH] สัญญาณอ้างอิงของตัวตัดเสียงสะท้อน คือเสียงที่ลำโพงเล่น ลดจาก 24 kHz เป็น 16 kHz ของไมค์
//      ทุก 3 ตัวอย่างได้ 2 ตัว: ตัวแรกตามเดิม และค่ากลางของสองตัวถัดไป ซึ่งตรงกับตำแหน่งของตัวที่สอง
static void pushRef(const int16_t* s, size_t n) {
  static int16_t out[330];  // 480 in -> at most 321 out
  static int phase = 0;
  static int16_t held = 0;
  size_t o = 0;
  for (size_t i = 0; i < n; i++) {
    if (phase == 0) out[o++] = s[i];
    else if (phase == 1) held = s[i];
    else out[o++] = (int16_t)(((int32_t)held + s[i]) / 2);
    phase = (phase + 1) % 3;
  }
  xStreamBufferSend(refBuf, out, o * 2, 0);
}

static void playTask(void*) {
  static int16_t buf[480];  // 20 ms at 24 kHz
  bool running = false;
  for (;;) {
    if (!running) {
      if (!xStreamBufferBytesAvailable(playBuf)) {
        vTaskDelay(pdMS_TO_TICKS(5));
        continue;
      }
      uint32_t t = millis();
      while (xStreamBufferBytesAvailable(playBuf) < PREBUF_BYTES && millis() - t < PREBUF_MS)
        vTaskDelay(pdMS_TO_TICKS(5));
      running = true;
    }
    size_t got = xStreamBufferReceive(playBuf, buf, sizeof buf, pdMS_TO_TICKS(20));
    if (got >= 2) {
      ampWrite(buf, got / 2);  // scales buf to the volume in place
      if (aecOn && aec) pushRef(buf, got / 2);
      lastPlayMs = millis();
    } else {
      running = false;  // ran dry: end of the reply, or a gap; rebuffer either way
      playGaps++;
    }
  }
}

// Spoken "AI not available" if the cue is in flash, else the stop cue.
// [TH] เล่นเสียงแจ้งว่า AI ไม่พร้อม ถ้าไม่มีไฟล์นั้นในแฟลชจะใช้เสียง stop แทน
static void playOfflineCue() {
  playWav(LittleFS.exists("/ai_offline.wav") ? "/ai_offline.wav" : "/stop.wav");
}

static void finish(bool offline) {
  if (state == State::Idle) return;
  if (ws.isConnected()) {
    ws.sendTXT("{\"type\":\"end\"}");
    ws.disconnect();
  }
  setState(State::Idle);
  micStatsReport("[VOICE] mic sent");
  say("[VOICE] speaker: %lu gaps (replies included), %lu bytes dropped\n", (unsigned long)playGaps,
      (unsigned long)playDropped);
  // Let a reply still in the buffer finish before the cue changes the rate.
  // [TH] ให้เสียงตอบที่ค้างในบัฟเฟอร์เล่นจบก่อน แล้วค่อยเปลี่ยนอัตราสุ่มสำหรับเสียงแจ้ง
  while (playing()) delay(20);
  if (offline) playOfflineCue();
}

static void onText(const uint8_t* payload, size_t len) {
  JsonDocument doc;
  if (deserializeJson(doc, payload, len)) return;
  const char* type = doc["type"] | "";
  if (!strcmp(type, "ready")) {
    gotReady = true;
    lastActivityMs = millis();
    ampRate(PLAY_RATE);
    setState(State::Listening);
    micStatsReset();
    playGaps = playDropped = 0;
  } else if (!strcmp(type, "transcript")) {
    say("[VOICE] %s: %s\n", (const char*)(doc["role"] | "?"), (const char*)(doc["text"] | ""));
  } else if (!strcmp(type, "interrupted")) {
    xStreamBufferReset(playBuf);
  } else if (!strcmp(type, "error")) {
    const char* code = doc["code"] | "?";
    say("[VOICE] server error: %s\n", code);
    // busy means a conversation for this device is already open (often the
    // app), so the AI is there: no "AI not available" cue.
    // [TH] busy แปลว่ามีบทสนทนาของเครื่องนี้เปิดอยู่แล้ว (มักเป็นในแอป) AI ยังใช้ได้ จึงไม่เล่นเสียงแจ้งว่าไม่พร้อม
    finish(strcmp(code, "busy") != 0);
  }
}

static void onEvent(WStype_t type, uint8_t* payload, size_t len) {
  switch (type) {
    case WStype_TEXT:
      onText(payload, len);
      break;
    case WStype_BIN:
      // Drops what does not fit rather than block the socket task.
      // [TH] ส่วนที่ไม่พอที่ใส่จะถูกทิ้ง ดีกว่าทำให้งานซ็อกเก็ตค้าง
      playDropped += (len & ~1u) - xStreamBufferSend(playBuf, payload, len & ~1u, 0);
      break;
    case WStype_CONNECTED:
      say("[VOICE] socket open, waiting for the server's ready\n");
      break;
    case WStype_ERROR:
      say("[VOICE] socket error: %.*s\n", (int)len, payload ? (const char*)payload : "");
      break;
    case WStype_DISCONNECTED:
      if (state != State::Idle) {
        say("[VOICE] disconnected\n");
        finish(!gotReady);
      }
      break;
    default:
      break;
  }
}

static void voiceLevelNext() {
  size_t i = 0;
  while (i < sizeof(VOICE_LEVELS) / sizeof(*VOICE_LEVELS) && VOICE_LEVELS[i] <= voiceLevel) i++;
  voiceLevel = i < sizeof(VOICE_LEVELS) / sizeof(*VOICE_LEVELS) ? VOICE_LEVELS[i] : VOICE_LEVELS[0];
  Preferences prefs;
  prefs.begin("voice", false);
  prefs.putShort("level", voiceLevel);
  prefs.end();
  say("voiceLevel %d (saved): the mic meter's \"out\" value must stay below it when nobody talks\n", voiceLevel);
}

static void start(bool checkin) {
  xSemaphoreTake(cfgLock, portMAX_DELAY);
  String host = cfgHost, device = cfgDevice;
  uint16_t port = cfgPort;
  bool tls = cfgTls;
  xSemaphoreGive(cfgLock);
  if (WiFi.status() != WL_CONNECTED || !port) {
    say(port ? "[VOICE] no Wi-Fi\n" : "[VOICE] no server URL set\n");
    playOfflineCue();
    return;
  }
  gotReady = false;
  micFill = 0;
  xStreamBufferReset(playBuf);
  startedMs = millis();
  setState(State::Connecting);
  say("[VOICE] %s://%s:%u, heap %lu B free, largest block %lu B\n", tls ? "wss" : "ws", host.c_str(), port,
      (unsigned long)ESP.getFreeHeap(), (unsigned long)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL));
  String path = "/api/voice?deviceId=" + netUrlEncode(device);
  if (checkin) path += "&checkin=1";
  // The token goes only to the project's own server over TLS with the
  // certificate checked, and in a header, never the URL. Same rule as net.cpp.
  // [TH] ส่งโทเคนเฉพาะเซิร์ฟเวอร์ของโปรเจกต์ผ่าน TLS ที่ตรวจใบรับรองแล้ว และส่งในส่วนหัว ไม่ใส่ใน URL
  static const Url home = parseUrl(DEFAULT_SERVER_URL);
  bool sendToken = tls && SERVER_TOKEN[0] && host == home.host;
  ws.setExtraHeaders(sendToken ? "Authorization: Bearer " SERVER_TOKEN : "");
  if (tls) ws.beginSslWithCA(host.c_str(), port, path.c_str(), SERVER_ROOT_CA);
  else ws.begin(host.c_str(), port, path.c_str());
}

static void toggle() {
  if (state != State::Idle) finish(false);
  else start(false);
}

// One echo-cancelled chunk of mic audio to the server while the reply plays.
// [TH] ส่งเสียงไมค์ที่ตัดเสียงสะท้อนแล้วหนึ่งช่วงไปเซิร์ฟเวอร์ ระหว่างเล่นเสียงตอบ
static void aecTick() {
  if (micReadRaw(aecMic, aecChunk) < (size_t)aecChunk) return;  // partial chunk: dropped
  size_t avail = xStreamBufferBytesAvailable(refBuf) / 2;
  while (avail > aecChunk + REF_MAX_LEAD) {  // the speaker copy ran ahead: drop its oldest part
    size_t d = min(avail - aecChunk - REF_MAX_LEAD, (size_t)aecChunk);
    xStreamBufferReceive(refBuf, aecRef, d * 2, 0);
    avail -= d;
  }
  size_t r = xStreamBufferReceive(refBuf, aecRef, aecChunk * 2, 0) / 2;
  memset(aecRef + r, 0, (aecChunk - r) * 2);  // before playback starts the speaker is silent
  aec_process(aec, aecMic, aecRef, aecOut);
  micApplyGain(aecOut, aecChunk);
  ws.sendBIN((uint8_t*)aecOut, aecChunk * 2);
}

static void tick() {
  if (state == State::Idle) return;
  ws.loop();
  if (state == State::Connecting) {
    if (millis() - startedMs > CONNECT_TIMEOUT_MS) {
      say("[VOICE] server did not answer\n");
      finish(true);
    }
    return;
  }
  // Hard cap: noise or echo can keep the silence timer from ever firing, and
  // every second open is billed by the AI provider.
  // [TH] จำกัดเวลาสูงสุด เสียงรบกวนหรือเสียงสะท้อนอาจทำให้ตัวจับเวลาความเงียบไม่ทำงาน และทุกวินาทีที่เปิดอยู่เสียค่าใช้จ่าย
  if (millis() - startedMs > MAX_TALK_MS) {
    say("[VOICE] %lu s limit reached, closing\n", (unsigned long)(MAX_TALK_MS / 1000));
    finish(false);
    return;
  }
  // While the reply plays: echo-cancelled streaming (barge-in), or with e off,
  // half-duplex: the mic mostly hears the speaker, so its DMA is drained and the
  // echo is never sent, which keeps it out of the stats.
  // [TH] ระหว่างเล่นเสียงตอบ: ส่งเสียงที่ตัดเสียงสะท้อนแล้ว (พูดแทรกได้) หรือถ้าปิดด้วย e จะฟังทีละฝั่ง
  //      ดึงข้อมูลไมค์ทิ้ง เสียงสะท้อนไม่ได้ส่งออก จึงไม่นับในสถิติ
  if (playing()) {
    lastActivityMs = millis();
    micFill = 0;
    if (aecOn && aec) {
      aecTick();
      return;
    }
    int16_t drop[160];
    micStatsCount(false);
    micRead(drop, 160);
    micStatsCount(true);
    return;
  }
  if (refBuf && xStreamBufferBytesAvailable(refBuf)) xStreamBufferReset(refBuf);
  size_t got = micReadClean(micBuf + micFill, SEND_SAMPLES - micFill);
  for (size_t i = 0; i < got; i++)
    if (abs(micBuf[micFill + i]) > voiceLevel) lastActivityMs = millis();
  micFill += got;
  if (micFill == SEND_SAMPLES) {
    ws.sendBIN((uint8_t*)micBuf, SEND_SAMPLES * 2);
    micFill = 0;
  }
  if (millis() - lastActivityMs > SILENCE_CLOSE_MS) {
    say("[VOICE] 5 s of silence, closing\n");
    finish(false);
  }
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

static void help() {
  say("voice keys: v talk to the AI, l silence level, m mic meter, g mic gain 4/2/1,\n"
      "n noise suppression off/mild/medium/aggressive, t tone, +/- volume, e barge-in on/off, i info, w Wi-Fi check, h help\n");
}

// Wi-Fi state plus a scan, so "no Wi-Fi" can be told apart: network not
// visible, visible but too weak, or visible and refusing the password.
// [TH] สถานะ WiFi พร้อมสแกน แยกได้ว่าไม่เห็นเครือข่าย สัญญาณอ่อน หรือเห็นแต่รหัสผ่านไม่ผ่าน
static void wifiCheck() {
  say("[WIFI] status %d (3 = connected), SSID \"%s\", RSSI %d dBm, IP %s\n", (int)WiFi.status(),
      WiFi.SSID().c_str(), WiFi.RSSI(), WiFi.localIP().toString().c_str());
  int n = WiFi.scanNetworks();
  say("[WIFI] %d networks:\n", n);
  for (int i = 0; i < n; i++)
    say("  %-32s %4d dBm ch %2d\n", WiFi.SSID(i).c_str(), WiFi.RSSI(i), WiFi.channel(i));
  WiFi.scanDelete();
}

static void voiceTask(void*) {
  for (;;) {
    int c = Serial.available() ? Serial.read() : -1;
    // Offline, the check-in is dropped: the "AI not available" cue after every
    // session would only be noise.
    // [TH] ถ้าออฟไลน์จะข้ามการถามอาการ เสียงแจ้งว่า AI ไม่พร้อมหลังทุกรอบมีแต่จะรบกวน
    if (checkinWanted && WiFi.status() != WL_CONNECTED) checkinWanted = false;
    if (c < 0 && state == State::Idle && checkinWanted) {
      checkinWanted = false;
      say("[VOICE] session finished, starting check-in\n");
      audioMeterOff();
      beep();
      start(true);
    } else if (c == 'v' || talkPressed()) {
      audioMeterOff();  // the conversation owns the mic
      if (state == State::Idle) beep();
      toggle();
    } else if (state != State::Idle) {
      // other keys wait until the conversation ends
    } else if (c == 'l') {
      voiceLevelNext();
    } else if (c == 'h') {
      help();
    } else if (c == 'w') {
      wifiCheck();
    } else if (c == 'e') {
      aecOn = !aecOn;
      say("[VOICE] barge-in (echo canceller) %s\n", aecOn && aec ? "on" : "off");
    } else if (c >= 0) {
      audioKey(c);
    }
    tick();
    if (state == State::Idle) audioTick();
    vTaskDelay(1);  // let the core-0 idle task feed the watchdog
  }
}

void voiceBegin(const DeviceSettings& s) {
  cfgLock = xSemaphoreCreateMutex();
  voiceConfigure(s);
  pinMode(PIN_TALK_BTN, INPUT_PULLUP);
  audioBegin();
  Preferences prefs;
  prefs.begin("voice", true);
  voiceLevel = prefs.getShort("level", voiceLevel);
  prefs.end();
  uint8_t* storage = (uint8_t*)ps_malloc(PLAY_BUF_BYTES + 1);
  static StaticStreamBuffer_t sb;
  playBuf = xStreamBufferCreateStatic(PLAY_BUF_BYTES, 2, storage, &sb);
  refBuf = xStreamBufferCreate(REF_BUF_BYTES, 2);
  // filter_length 4 is Espressif's recommended size; FD = full duplex.
  // [TH] filter_length 4 เป็นค่าที่ Espressif แนะนำ FD คือคุยสองทางพร้อมกัน
  aec = aec_create(16000, 4, 1, AEC_MODE_FD_LOW_COST);
  if (aec) {
    aecChunk = aec_get_chunksize(aec);
    aecMic = (int16_t*)heap_caps_aligned_alloc(16, aecChunk * 2, MALLOC_CAP_8BIT);
    aecRef = (int16_t*)heap_caps_aligned_alloc(16, aecChunk * 2, MALLOC_CAP_8BIT);
    aecOut = (int16_t*)heap_caps_aligned_alloc(16, aecChunk * 2, MALLOC_CAP_8BIT);
  }
  if (!aec || !refBuf || !aecMic || !aecRef || !aecOut) {
    aec = nullptr;
    say("[VOICE] echo canceller could not start, barge-in off\n");
  } else {
    say("[VOICE] echo canceller on, %d-sample chunks, heap %lu B free\n", aecChunk,
        (unsigned long)ESP.getFreeHeap());
  }
  ws.onEvent(onEvent);
  // No long reconnect interval: begin() zeroes the last-failure time, so a 60 s
  // interval blocked every connect in the first minute after boot and for a
  // minute after each conversation. There is no auto-redial anyway, because
  // ws.loop() only runs while a conversation is open.
  // [TH] ไม่ตั้งช่วงรอเชื่อมต่อใหม่ยาว ๆ เพราะ begin() ตั้งเวลาล้มเหลวล่าสุดเป็น 0
  //      ช่วง 60 วินาทีจึงบล็อกการเชื่อมต่อทุกครั้งในนาทีแรกหลังเปิดเครื่อง และหนึ่งนาทีหลังทุกบทสนทนา
  //      และไม่มีการต่อใหม่เองอยู่แล้ว เพราะเรียก ws.loop() เฉพาะตอนมีบทสนทนาเปิดอยู่
  xTaskCreatePinnedToCore(playTask, "voicePlay", 4096, nullptr, 5, nullptr, 1);
  // 16 KB: the TLS handshake runs on this stack.
  // [TH] 16 KB เพราะการจับมือ TLS ทำงานบนสแตกนี้
  xTaskCreatePinnedToCore(voiceTask, "voice", 16384, nullptr, 1, nullptr, 0);
  say("[VOICE] server %s:%u%s, device %s, token %s. Talk button GPIO %d or v; h for keys\n",
      cfgHost.c_str(), cfgPort, cfgTls ? " (TLS)" : "", cfgDevice.c_str(), SERVER_TOKEN[0] ? "set" : "none",
      PIN_TALK_BTN);
}
