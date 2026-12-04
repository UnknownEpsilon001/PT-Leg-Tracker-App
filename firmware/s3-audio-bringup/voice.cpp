#include "voice.h"

#include <ArduinoJson.h>
#include <HTTPClient.h>
#include <LittleFS.h>
#include <Preferences.h>
#include <WebSocketsClient.h>
#include <WiFi.h>
#include <freertos/stream_buffer.h>

#if __has_include("voice_config.h")
#include "voice_config.h"
#else
#warning "voice_config.h missing: copy voice_config.example.h and fill in Wi-Fi and server"
#include "voice_config.example.h"
#endif
// A voice_config.h made before the tunnel has neither: it keeps working on the LAN.
// [TH] voice_config.h ที่สร้างก่อนมีทันเนลจะไม่มีสองค่านี้ จึงยังใช้กับ LAN ได้ตามเดิม
#ifndef SERVER_TLS
#define SERVER_TLS 0
#endif
#ifndef SERVER_TOKEN
#define SERVER_TOKEN ""
#endif
#include <WiFiClientSecure.h>
#include "server_ca.h"

// The token rides only on TLS with the certificate checked against server_ca.h,
// and in a header, never the URL, where proxies and logs would keep it.
// [TH] ส่งโทเคนเฉพาะตอนใช้ TLS ที่ตรวจใบรับรองกับ server_ca.h แล้ว และส่งในส่วนหัว ไม่ใส่ใน URL ที่ถูกบันทึกไว้ได้
static const bool SEND_TOKEN = SERVER_TLS && SERVER_TOKEN[0];
#define AUTH_HEADER "Bearer " SERVER_TOKEN

// The server sends 16-bit mono at 24 kHz in 40 ms frames, paced to stay at most
// 0.5 s ahead of playback, so 2 s of buffer never fills in normal use.
// [TH] เซิร์ฟเวอร์ส่งเสียง 24 kHz เป็นเฟรมละ 40 ms และคุมให้นำหน้าการเล่นไม่เกิน 0.5 วินาที
//      บัฟเฟอร์ 2 วินาทีจึงไม่เต็มในการใช้งานปกติ
static constexpr uint32_t PLAY_RATE = 24000;
static constexpr size_t PLAY_BUF_BYTES = PLAY_RATE * 2 * 2;
static constexpr size_t SEND_SAMPLES = 800;  // 50 ms of 16 kHz mic audio per message
static constexpr uint32_t SILENCE_CLOSE_MS = 5000;
static constexpr uint32_t CONNECT_TIMEOUT_MS = 10000;
// Keep the mic shut this long after the speaker stops, so its tail is not sent
// back as the patient's words.
// [TH] ปิดไมค์ต่ออีกเท่านี้หลังลำโพงหยุด เพื่อไม่ให้หางเสียงถูกส่งกลับไปเป็นคำพูดของผู้ป่วย
static constexpr uint32_t ECHO_TAIL_MS = 300;
// Calibration knob: mic peak that counts as speech for the silence timer. A
// noisy room needs it higher, or the room keeps the conversation open. The l key
// steps it, and the choice is saved, so it survives a power cycle.
// [TH] ค่าปรับเทียบ: ระดับเสียงไมค์ที่ถือว่ามีคนพูด ใช้กับตัวจับเวลาความเงียบเท่านั้น
//      ห้องที่เสียงดังต้องตั้งสูงขึ้น ไม่อย่างนั้นเสียงห้องจะทำให้บทสนทนาไม่ปิด
//      ปุ่ม l สลับค่า และค่าที่เลือกถูกบันทึกไว้ ปิดเปิดเครื่องแล้วยังอยู่
static constexpr int16_t VOICE_LEVELS[] = {800, 1300, 2000, 3000, 5000, 8000};
static int16_t voiceLevel = 1300;

enum class State { Idle, Connecting, Listening };
static State state = State::Idle;
static WebSocketsClient ws;
static StreamBufferHandle_t playBuf;
static volatile uint32_t lastPlayMs = 0;
static uint32_t lastActivityMs = 0;
static uint32_t startedMs = 0;
static bool gotReady = false;
static int16_t micBuf[SEND_SAMPLES];
static size_t micFill = 0;

static const char *stateName(State s) {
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
static void playTask(void *) {
  static int16_t buf[480];  // 20 ms at 24 kHz
  for (;;) {
    size_t got = xStreamBufferReceive(playBuf, buf, sizeof buf, pdMS_TO_TICKS(20));
    if (got >= 2) {
      ampWrite(buf, got / 2);
      lastPlayMs = millis();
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
  // Let a reply still in the buffer finish before the cue changes the rate.
  // [TH] ให้เสียงตอบที่ค้างในบัฟเฟอร์เล่นจบก่อน แล้วค่อยเปลี่ยนอัตราสุ่มสำหรับเสียงแจ้ง
  while (playing()) delay(20);
  if (offline) playOfflineCue();
}

static void onText(const uint8_t *payload, size_t len) {
  JsonDocument doc;
  if (deserializeJson(doc, payload, len)) return;
  const char *type = doc["type"] | "";
  if (!strcmp(type, "ready")) {
    gotReady = true;
    lastActivityMs = millis();
    ampRate(PLAY_RATE);
    setState(State::Listening);
    micStatsReset();
  } else if (!strcmp(type, "transcript")) {
    say("[VOICE] %s: %s\n", (const char *)(doc["role"] | "?"), (const char *)(doc["text"] | ""));
  } else if (!strcmp(type, "interrupted")) {
    xStreamBufferReset(playBuf);
  } else if (!strcmp(type, "error")) {
    const char *code = doc["code"] | "?";
    say("[VOICE] server error: %s\n", code);
    // busy means a conversation for this device is already open (often the
    // app), so the AI is there: no "AI not available" cue.
    // [TH] busy แปลว่ามีบทสนทนาของเครื่องนี้เปิดอยู่แล้ว (มักเป็นในแอป) AI ยังใช้ได้ จึงไม่เล่นเสียงแจ้งว่าไม่พร้อม
    finish(strcmp(code, "busy") != 0);
  }
}

static void onEvent(WStype_t type, uint8_t *payload, size_t len) {
  switch (type) {
    case WStype_TEXT:
      onText(payload, len);
      break;
    case WStype_BIN:
      // Drops what does not fit rather than block the socket task.
      // [TH] ส่วนที่ไม่พอที่ใส่จะถูกทิ้ง ดีกว่าทำให้งานซ็อกเก็ตค้าง
      xStreamBufferSend(playBuf, payload, len & ~1u, 0);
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

void voiceLevelNext() {
  size_t i = 0;
  while (i < sizeof(VOICE_LEVELS) / sizeof(*VOICE_LEVELS) && VOICE_LEVELS[i] <= voiceLevel) i++;
  voiceLevel = i < sizeof(VOICE_LEVELS) / sizeof(*VOICE_LEVELS) ? VOICE_LEVELS[i] : VOICE_LEVELS[0];
  Preferences prefs;
  prefs.begin("voice", false);
  prefs.putShort("level", voiceLevel);
  prefs.end();
  say("voiceLevel %d (saved): the mic meter's \"out\" value must stay below it when nobody talks\n", voiceLevel);
}

void voiceBegin() {
  Preferences prefs;
  prefs.begin("voice", true);
  voiceLevel = prefs.getShort("level", voiceLevel);
  prefs.end();
  uint8_t *storage = (uint8_t *)ps_malloc(PLAY_BUF_BYTES + 1);
  static StaticStreamBuffer_t sb;
  playBuf = xStreamBufferCreateStatic(PLAY_BUF_BYTES, 2, storage, &sb);
  xTaskCreatePinnedToCore(playTask, "voicePlay", 4096, nullptr, 5, nullptr, 1);
  ws.onEvent(onEvent);
  // No long reconnect interval: begin() zeroes the last-failure time, so a 60 s
  // interval blocked every connect in the first minute after boot and for a
  // minute after each conversation. There is no auto-redial anyway, because
  // ws.loop() only runs while a conversation is open.
  // [TH] ไม่ตั้งช่วงรอเชื่อมต่อใหม่ยาว ๆ เพราะ begin() ตั้งเวลาล้มเหลวล่าสุดเป็น 0
  //      ช่วง 60 วินาทีจึงบล็อกการเชื่อมต่อทุกครั้งในนาทีแรกหลังเปิดเครื่อง และหนึ่งนาทีหลังทุกบทสนทนา
  //      และไม่มีการต่อใหม่เองอยู่แล้ว เพราะเรียก ws.loop() เฉพาะตอนมีบทสนทนาเปิดอยู่

  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  say("[VOICE] Wi-Fi %s, server %s://%s:%d, device %s, token %s\n", WIFI_SSID,
      SERVER_TLS ? "wss" : "ws", SERVER_HOST, SERVER_PORT, DEVICE_ID,
      SERVER_TOKEN[0] ? "set" : "none");
}

bool voiceActive() { return state != State::Idle; }

static void start(bool checkin) {
  if (WiFi.status() != WL_CONNECTED) {
    say("[VOICE] no Wi-Fi\n");
    playOfflineCue();
    return;
  }
  gotReady = false;
  micFill = 0;
  xStreamBufferReset(playBuf);
  startedMs = millis();
  setState(State::Connecting);
  const char *path = checkin ? "/api/voice?deviceId=" DEVICE_ID "&checkin=1"
                             : "/api/voice?deviceId=" DEVICE_ID;
  if (SEND_TOKEN) ws.setExtraHeaders("Authorization: " AUTH_HEADER);
  if (SERVER_TLS) ws.beginSslWithCA(SERVER_HOST, SERVER_PORT, path, SERVER_ROOT_CA);
  else ws.begin(SERVER_HOST, SERVER_PORT, path);
}

void voiceToggle() {
  if (state != State::Idle) finish(false);
  else start(false);
}

void voiceStartCheckin() {
  if (state == State::Idle) start(true);
}

// After-session check-in: watch the server's session state while idle, and
// report the moment a session that did reps has just ended. The sketch then
// opens a check-in conversation, where the assistant asks about pain first.
// [TH] การถามอาการหลังจบรอบ: ขณะว่างให้ดูสถานะรอบจากเซิร์ฟเวอร์ เมื่อรอบที่มีการทำซ้ำเพิ่งจบ
//      สเก็ตช์จะเปิดบทสนทนาถามอาการ ซึ่งผู้ช่วยจะเป็นฝ่ายถามเรื่องความปวดก่อน
static constexpr uint32_t CHECKIN_POLL_MS = 3000;
// After a failed poll, wait longer: each attempt blocks loop() for up to the
// connect + read timeouts below, which must not happen every 3 s.
// [TH] ถ้าโพลล้มเหลวให้รอนานขึ้น เพราะแต่ละครั้งบล็อก loop() ได้นานเท่าเวลารอเชื่อมต่อและรออ่าน
static constexpr uint32_t CHECKIN_BACKOFF_MS = 30000;
// A session counts as "just ended" only if it was seen running this recently,
// so an outage mid-session never produces a check-in hours later.
// [TH] นับว่ารอบ "เพิ่งจบ" เฉพาะเมื่อเห็นว่ากำลังทำงานภายในเวลานี้ ช่วงที่เน็ตหลุดจึงไม่ทำให้ถามอาการทีหลังหลายชั่วโมง
static constexpr uint32_t CHECKIN_FRESH_MS = 60000;

bool voiceCheckinDue() {
  static uint32_t lastPoll = 0, waitMs = CHECKIN_POLL_MS, lastRunningMs = 0;
  static bool wasRunning = false;
  static uint16_t lastReps = 0;
  if (state != State::Idle || WiFi.status() != WL_CONNECTED) return false;
  if (millis() - lastPoll < waitMs) return false;
  lastPoll = millis();

  HTTPClient http;
  http.setConnectTimeout(800);
  http.setTimeout(1200);
  static WiFiClientSecure tls;
  static WiFiClient plain;
  String url = String(SERVER_TLS ? "https://" : "http://") + SERVER_HOST ":" + String(SERVER_PORT) +
               "/api/sessions/current?deviceId=" DEVICE_ID;
  if (SERVER_TLS) {
    tls.setCACert(SERVER_ROOT_CA);
    http.begin(tls, url);
  } else {
    http.begin(plain, url);
  }
  if (SEND_TOKEN) http.addHeader("Authorization", AUTH_HEADER);
  int code = http.GET();
  bool due = false;
  JsonDocument doc;
  if (code == 200 && !deserializeJson(doc, http.getStream())) {
    waitMs = CHECKIN_POLL_MS;
    bool running = !strcmp(doc["state"] | "", "running");
    if (running) {
      lastReps = doc["reps"] | 0;
      lastRunningMs = millis();
    }
    due = wasRunning && !running && lastReps > 0 && millis() - lastRunningMs <= CHECKIN_FRESH_MS;
    wasRunning = running;
  } else {
    waitMs = CHECKIN_BACKOFF_MS;
  }
  http.end();
  if (due) say("[VOICE] session finished with %u reps, starting check-in\n", lastReps);
  return due;
}

void voiceTick() {
  if (state == State::Idle) return;
  ws.loop();
  if (state == State::Connecting) {
    if (millis() - startedMs > CONNECT_TIMEOUT_MS) {
      say("[VOICE] server did not answer\n");
      finish(true);
    }
    return;
  }

  // Half-duplex: while the reply plays, the mic mostly hears the speaker.
  // [TH] ฟังทีละฝั่ง ระหว่างเล่นเสียงตอบ ไมค์จะได้ยินแต่เสียงลำโพง
  if (playing()) {
    lastActivityMs = millis();
    micFill = 0;
    int16_t drop[160];
    // Keep the mic DMA drained. The speaker echo is never sent, so it stays out
    // of the clipping stats.
    // [TH] ดึงข้อมูลไมค์ทิ้งไม่ให้ DMA ค้าง เสียงสะท้อนจากลำโพงไม่ได้ส่งออก จึงไม่นับในสถิติเสียงแตก
    micStatsCount(false);
    micRead(drop, 160);
    micStatsCount(true);
    return;
  }
  size_t got = micReadClean(micBuf + micFill, SEND_SAMPLES - micFill);
  for (size_t i = 0; i < got; i++)
    if (abs(micBuf[micFill + i]) > voiceLevel) lastActivityMs = millis();
  micFill += got;
  if (micFill == SEND_SAMPLES) {
    ws.sendBIN((uint8_t *)micBuf, SEND_SAMPLES * 2);
    micFill = 0;
  }
  if (millis() - lastActivityMs > SILENCE_CLOSE_MS) {
    say("[VOICE] 5 s of silence, closing\n");
    finish(false);
  }
}
