#include "voice.h"

#include <ArduinoJson.h>
#include <LittleFS.h>
#include <WebSocketsClient.h>
#include <WiFi.h>
#include <freertos/stream_buffer.h>

#if __has_include("voice_config.h")
#include "voice_config.h"
#else
#warning "voice_config.h missing: copy voice_config.example.h and fill in Wi-Fi and server"
#include "voice_config.example.h"
#endif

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
// Calibration knob: mic peak that counts as speech for the silence timer.
// [TH] ค่าปรับเทียบ: ระดับเสียงไมค์ที่ถือว่ามีคนพูด ใช้กับตัวจับเวลาความเงียบเท่านั้น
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
  } else if (!strcmp(type, "transcript")) {
    say("[VOICE] %s: %s\n", (const char *)(doc["role"] | "?"), (const char *)(doc["text"] | ""));
  } else if (!strcmp(type, "interrupted")) {
    xStreamBufferReset(playBuf);
  } else if (!strcmp(type, "error")) {
    say("[VOICE] server error: %s\n", (const char *)(doc["code"] | "?"));
    finish(true);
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

void voiceBegin() {
  uint8_t *storage = (uint8_t *)ps_malloc(PLAY_BUF_BYTES + 1);
  static StaticStreamBuffer_t sb;
  playBuf = xStreamBufferCreateStatic(PLAY_BUF_BYTES, 2, storage, &sb);
  xTaskCreatePinnedToCore(playTask, "voicePlay", 4096, nullptr, 5, nullptr, 1);
  ws.onEvent(onEvent);
  ws.setReconnectInterval(60000);  // one conversation per press, never auto-redial

  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  say("[VOICE] Wi-Fi %s, server ws://%s:%d, device %s\n", WIFI_SSID, SERVER_HOST, SERVER_PORT,
      DEVICE_ID);
}

bool voiceActive() { return state != State::Idle; }

void voiceToggle() {
  if (state != State::Idle) {
    finish(false);
    return;
  }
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
  ws.begin(SERVER_HOST, SERVER_PORT, "/api/voice?deviceId=" DEVICE_ID);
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
    micRead(drop, 160);  // keep the mic DMA drained
    return;
  }
  size_t got = micRead(micBuf + micFill, SEND_SAMPLES - micFill);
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
