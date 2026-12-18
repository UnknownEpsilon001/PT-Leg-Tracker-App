#include "voice.h"
#include "voice_timing.h"

#include <ArduinoJson.h>
#include <atomic>
#include <LittleFS.h>
#include <Preferences.h>
#include <WebSocketsClient.h>
#include <WiFi.h>
#include <esp_aec.h>
#include <mbedtls/base64.h>
#include <esp_rom_crc.h>
#include <esp_afe_sr_models.h>
#include <esp_heap_caps.h>
#include <model_path.h>
#include <freertos/semphr.h>
#include <freertos/stream_buffer.h>

#include "audio.h"
#include "pain_echo.h"
#include "config.h"
#include "net.h"
#include "wake_mww.h"
#include "server_ca.h"

#if __has_include("secrets.h")
#include "secrets.h"
#else
#include "secrets.example.h"
#endif

// The server sends 16-bit mono at 24 kHz in 40 ms frames, paced to stay at most
// 1 s ahead of playback (plus the adaptive prebuffer), with extra headroom for local announcements.
// [TH] เซิร์ฟเวอร์ส่งเสียง 24 kHz เป็นเฟรมละ 40 ms และคุมให้นำหน้าการเล่นไม่เกิน 1 วินาที (บวกบัฟเฟอร์ก่อนเล่นแบบปรับได้)
static constexpr uint32_t PLAY_RATE = 24000;
static constexpr size_t PLAY_BUF_BYTES = PLAY_RATE * 2 * 4;  // room for replies during a local cue
static constexpr size_t SEND_SAMPLES = 800;  // 50 ms of 16 kHz mic audio per message
static constexpr uint32_t SILENCE_CLOSE_MS = 5000;
// Before anyone has spoken (user or AI), the patient gets this long to start.
// [TH] ก่อนมีใครพูด (ผู้ใช้หรือ AI) ให้เวลาผู้ป่วยเริ่มพูดได้นานเท่านี้
static constexpr uint32_t START_GRACE_MS = 10000;
// Calibration knob: closes this long after the last words either side said
// (a user transcript or AI audio), however loud the room is. The noise gate
// alone kept a session open for good in a home with a TV or people talking
// (2026-12-05: room RMS 300-2100 between words).
// [TH] ค่าปรับเทียบ: ปิดเมื่อพ้นเวลานี้นับจากคำพูดล่าสุดของทั้งสองฝ่าย (ข้อความผู้ใช้หรือเสียง AI)
//      ไม่ว่าห้องจะดังแค่ไหน ประตูเสียงอย่างเดียวทำให้บทสนทนาเปิดค้างในบ้านที่มีทีวีหรือคนคุยกัน
static constexpr uint32_t TALK_IDLE_MS = 30000;  // longer if a slow speaker gets cut off
static bool engaged = false, conversation = false;
// Send boost for the AI; see sendBoost(). [TH] ค่าขยายเสียงที่ส่งให้ AI ดู sendBoost()
static const float SEND_BOOST = 4.0f;
static const float SEND_CEILING = 24000.0f;  // about -2.7 dBFS
static float sendGain = SEND_BOOST;
// Noise gate on the unboosted mic level; see tick(). Bench room hiss read
// RMS 250-800, laptop speech at 1 m 500-1000.
// [TH] ประตูตัดเสียงรบกวน วัดก่อนขยาย ดู tick() เสียงซ่าในห้องทดสอบ RMS 250-800 เสียงลำโพงโน้ตบุ๊กที่ 1 ม. 500-1000
// Values tuned offline on the board's own recording (2026-12-05).
// [TH] ค่าที่ปรับจากเสียงที่บอร์ดอัดเอง (2026-12-05)
static const float GATE_RATIO = 2.0f;
static const float GATE_MIN_RMS = 100.0f;  // a quiet home room read RMS ~50, speech 100-580
static const uint32_t GATE_HANG_MS = 750;
static constexpr uint8_t GATE_PRE = 2;  // fixed 100 ms onset lookahead
static float noiseFloor = 400.0f;
static uint32_t gateOpenUntil = 0;
static SpeechEnvelope uplinkEnvelope;
static int16_t* gateRing = nullptr;  // GATE_PRE blocks, in PSRAM
static VoicePreroll<GATE_PRE, SEND_SAMPLES> preroll;
static constexpr uint32_t CONNECT_TIMEOUT_MS = 10000;
// Keep the server socket open while idle, so a wake word sends "begin" instead
// of paying for the TLS handshake (1-3 s). 0 = connect on each wake, as before.
// [TH] เปิดซ็อกเก็ตไปเซิร์ฟเวอร์ค้างไว้ตอนว่าง คำปลุกจึงแค่ส่ง "begin" ไม่ต้องจับมือ TLS (1-3 วินาที) 0 = ต่อใหม่ทุกครั้งแบบเดิม
#define VOICE_STANDBY 1
static constexpr uint32_t STANDBY_TRY_MS = 12000;    // give up one attempt after this
static constexpr uint32_t STANDBY_RETRY_MS = 30000;  // wait this long after a failed attempt
static constexpr uint32_t MAX_TALK_MS = 600000;  // 10 min per conversation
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
static int16_t voiceLevel = 3000;  // bench room noise read 1000-1800 at gain 1

// Barge-in: while the reply plays, the mic keeps streaming through ESP-SR's echo
// canceller, which subtracts a 16 kHz copy of what the speaker is playing. The
// user's voice survives, Gemini hears it and interrupts itself, and the
// "interrupted" message clears the reply buffer. The e key turns it off, which
// brings back the old half-duplex mute.
// [TH] พูดแทรกได้: ระหว่างเล่นเสียงตอบ ไมค์ยังส่งต่อผ่านตัวตัดเสียงสะท้อนของ ESP-SR ซึ่งลบสำเนา 16 kHz
//      ของเสียงที่ลำโพงเล่นอยู่ออก เสียงผู้ใช้จึงเหลืออยู่ Gemini ได้ยินแล้วหยุดพูดเอง
//      ข้อความ "interrupted" จะล้างบัฟเฟอร์เสียงตอบ ปุ่ม e ปิดฟีเจอร์นี้ กลับไปปิดไมค์ระหว่างเล่นแบบเดิม
// Off by default: when on, leftover echo (boosted x4) reached Gemini as
// the user's own words and it answered itself (2026-12-05). e turns it on.
// [TH] ปิดไว้เป็นค่าเริ่มต้น: ถ้าเปิด เสียงสะท้อนที่เหลือ (ขยาย x4) ถูกส่งไปเหมือนผู้ใช้พูด AI จึงตอบตัวเอง กด e เพื่อเปิด
static bool aecOn = false;  // controls upstream barge-in only
static std::atomic<bool> guardPlayback{false};
static bool muteReply = false;
static aec_handle_t* aec = nullptr;
static int aecChunk = 0;
static int16_t *aecMic, *aecRef, *aecOut;
static StreamBufferHandle_t refBuf;
static constexpr size_t REF_BUF_BYTES = 16000;  // 0.5 s of 16 kHz speaker copy
// Calibration knob: the most speaker copy allowed to queue ahead of the mic.
// More than the echo canceller's filter covers and it can no longer line up.
// [TH] ค่าปรับเทียบ: สำเนาเสียงลำโพงที่ยอมให้ค้างนำหน้าไมค์มากที่สุด เกินช่วงที่ตัวกรองครอบคลุมจะจับคู่ไม่ได้
static constexpr size_t REF_MAX_LEAD = 1600;  // samples, 100 ms

// Wake word: ESP-SR's audio front end with WakeNet only ("Hi ESP" from the
// model partition). ESP_SR.begin() also builds MultiNet's command list, which
// crashes on core 3.3.11, and the controller has no use for spoken commands.
// While idle the voice task feeds it mic audio; a detect task fetches results.
// [TH] คำปลุก: ใช้ส่วนประมวลผลเสียงของ ESP-SR กับ WakeNet อย่างเดียว ("Hi ESP" จากพาร์ทิชันโมเดล)
//      ESP_SR.begin() สร้างรายการคำสั่ง MultiNet ด้วย ซึ่งแครชบนคอร์ 3.3.11 และคอนโทรลเลอร์ไม่ต้องใช้คำสั่งเสียง
//      ตอนว่างงานเสียงจะป้อนเสียงไมค์ให้ งานตรวจจับดึงผลออกมา
//
// WAKE_ENGINE picks the detector: 1 = WakeNet "Hi ESP" as above, 2 = the
// microWakeWord model in wake_model.h (wake_mww.cpp). Both are fed the raw mic
// times WAKE_GAIN, the same signal wakeword/board_record.py clips are scaled to.
// [TH] WAKE_ENGINE เลือกตัวจับคำปลุก: 1 = WakeNet "Hi ESP" 2 = โมเดล microWakeWord ใน wake_model.h
//      ทั้งสองได้เสียงไมค์ดิบคูณ WAKE_GAIN เหมือนกัน
#define WAKE_ENGINE 2
static const esp_afe_sr_iface_t* afe = nullptr;
static esp_afe_sr_data_t* afeData = nullptr;
static int16_t* wakeBuf = nullptr;
static int wakeChunk = 0;
static volatile bool wakeHeard = false;

enum class State { Idle, Connecting, Listening };

// Set when the board's own stop-word model fires; see voiceTakeStop().
// [TH] ตั้งเมื่อโมเดลคำหยุดบนบอร์ดตรวจพบ ดู voiceTakeStop()
static std::atomic<bool> stopHeard{false};
// Also set by that model: the speaker drops what it holds and the server is told
// to stop any song it is still sending.
// [TH] ตั้งพร้อมกันด้วย ลำโพงทิ้งเสียงที่ค้างและบอกเซิร์ฟเวอร์ให้หยุดส่งเพลง
static std::atomic<bool> stopAudio{false};
static std::atomic<bool> motionActive{false};
static std::atomic<bool> muteRequested{false};
static std::atomic<int8_t> muteApplied{-1};
static VoiceRumbleFilter rumble;
void voiceSetMuted(bool muted) { muteRequested.store(muted); }
bool voiceMuteRequested() { return muteRequested.load(); }
int8_t voiceMuteStatus() { return muteApplied.load(); }
void voiceSetRunning(bool running) { motionActive.store(running); }

// Light sleep keeps the socket alive. Never upload room audio without an
// explicit monitor acknowledgement from a server with a local detector.
static constexpr uint32_t LIGHT_MS = 45000;
// Start one bounded watch on boot. Reconnecting must not renew room audio.
static bool bootWatch = true;
static portMUX_TYPE captionMux = portMUX_INITIALIZER_UNLOCKED;
static CaptionPair captions;

bool voiceTakeCaption(VoiceCaption& out) {
  portENTER_CRITICAL(&captionMux);
  bool changed = captions.take(out);
  portEXIT_CRITICAL(&captionMux);
  return changed;
}

static void captionBoundary(bool clear) {
  portENTER_CRITICAL(&captionMux);
  if (clear) captions.clear();
  else captions.nextTurn = true;
  portEXIT_CRITICAL(&captionMux);
}
static bool monitorAvailable = false, watchAudio = false;
static std::atomic<bool> watching{false};
static bool watchCapable = false, monitorFirst = false;
static uint32_t watchAt = 0, keepAt = 0, watchRetry = 0;
static WatchHandshake watchLink;
static int16_t watchBuf[800];
static size_t watchFill = 0;
static std::atomic<State> state{State::Idle};
// WebSocketsClient otherwise reports a failed TLS dial only on the next loop,
// as a generic disconnect. Capture the error before the client is destroyed.
class VoiceSocket : public WebSocketsClient {
 public:
  int pendingBytes() {
    return _client.status == WSC_CONNECTED && _client.tcp ? _client.tcp->available() : 0;
  }
  void poll() {
    const uint32_t start = millis();
    WebSocketsClient::loop();
    if (_client.status != WSC_NOT_CONNECTED || !_client.ssl) return;
    char detail[96] = {};
    int code = _client.ssl->lastError(detail, sizeof detail);
    say("[VOICE] dial failed after %lu ms tls=%d %s heap=%u largest=%u epoch=%lu RSSI=%d\n",
        (unsigned long)(millis() - start), code, code < -1 ? detail : "",
        ESP.getFreeHeap(), heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT),
        (unsigned long)time(nullptr), WiFi.RSSI());
    clientDisconnect(&_client, "dial failed");
  }
};
static VoiceSocket ws;
static PlaybackCredit playbackCredit;
static StreamBufferHandle_t playBuf;
static std::atomic<uint32_t> lastPlayMs{0}, lastReplyPlayedMs{0};
static std::atomic<bool> drainingReply{false};
static std::atomic<bool> replyEnded{true}, writingAudio{false};
// Count queue starvation, upstream interruption and I2S loss separately.
static std::atomic<uint32_t> playGaps{0}, shortWrites{0};
static uint32_t playDropped = 0, interruptions = 0, lastPacket = 0, worstGap = 0, extraFrames = 0;
static void resetPlaybackStats() {
  playGaps.store(0);
  shortWrites.store(0);
  playDropped = interruptions = lastPacket = worstGap = extraFrames = 0;
}
static uint32_t lastActivityMs = 0;
// Timing of one connect, for the log: wake word -> socket open -> server ready.
// [TH] เวลาของการเชื่อมต่อหนึ่งครั้งสำหรับบันทึก: คำปลุก -> socket เปิด -> เซิร์ฟเวอร์พร้อม
static uint32_t connectT0 = 0, socketT = 0;
static uint32_t lastTalkMs = 0;  // last user transcript or AI audio
static uint32_t startedMs = 0;
static bool gotReady = false;
static bool dingOnReady = false;
static WakeDing wakeDing;
static_assert(PLAY_RATE == WakeDing::Rate, "wake cue must match speaker rate");
// Silence while engaged: the AI is asked to say goodbye first, then the server
// sends "close". goodbyeAt is when it was asked (0 = not asked); if no "close"
// comes in GOODBYE_WAIT_MS, or the user talks again, it is dropped or forced.
// [TH] เงียบหลังคุยกันแล้ว: ขอให้ AI พูดลาก่อน แล้วเซิร์ฟเวอร์ส่ง "close" มา
//      ถ้าไม่มี "close" ภายในเวลานี้จะปิดเอง ถ้าผู้ใช้พูดอีกจะยกเลิกการลา
static uint32_t goodbyeAt = 0;
// Standby link state. standbyTrying: a connect is in progress; standbyUp: the
// socket is open with no conversation; convOnStandby: this conversation runs
// on that socket, so finish() leaves it open.
// [TH] สถานะลิงก์รอ: กำลังต่อ / เปิดอยู่โดยไม่มีบทสนทนา / บทสนทนานี้ใช้ซ็อกเก็ตนั้น finish() จึงไม่ปิด
static bool standbyTrying = false, standbyUp = false, convOnStandby = false;
static std::atomic<bool> voiceConfigChanged{false};
static uint32_t standbyStart = 0, standbyRetryAt = 0, standbyLogAt = 0;
static constexpr uint32_t GOODBYE_WAIT_MS = 9000;
static int16_t micBuf[SEND_SAMPLES];
static size_t micFill = 0;

// Talk while it connects: from the wake word until the server is ready (the
// TLS handshake blocks this task for ~2.5 s), the recorder task keeps reading
// the mic into a PSRAM buffer and listening for the stop word. Once ready, the
// buffer goes out first, through the same gate as live audio, then live audio
// takes over where the buffer ends.
// [TH] พูดได้ระหว่างเชื่อมต่อ: ตั้งแต่ได้ยินคำปลุกจนเซิร์ฟเวอร์พร้อม (การจับมือ TLS ทำให้งานนี้ค้างราว 2.5 วินาที)
//      งานบันทึกอ่านไมค์ลงบัฟเฟอร์ใน PSRAM และฟังคำว่า "หยุด" ไปด้วย เมื่อพร้อมแล้วส่งบัฟเฟอร์ก่อน
//      ผ่านประตูตัดเสียงเดียวกับเสียงสด แล้วเสียงสดต่อจากจุดที่บัฟเฟอร์จบ
static constexpr size_t REC_SAMPLES = 16000 * (CONNECT_TIMEOUT_MS / 1000 + 2);  // ~384 KB
static int16_t* recBuf = nullptr;
static std::atomic<size_t> recLen{0};  // samples written by the recorder task
static size_t recPos = 0;           // samples sent by the voice task
static std::atomic<bool> recOn{false}, recBusy{false};
static bool recKeep = false;  // false for a check-in: the AI speaks first

static bool recSkipCue = false;
static void recStart(bool keep, bool skipCue) {
  recSkipCue = skipCue;
  recLen = recPos = 0;
  recKeep = keep && recBuf;
  recOn = true;
}

// Waits for the recorder to let go of the mic and the stop model.
// [TH] รอให้งานบันทึกปล่อยไมค์และโมเดลคำหยุด
static void recStop() {
  recOn = false;
  while (recBusy) vTaskDelay(1);
}
static std::atomic<bool> checkinWanted{false};
static SessionPlayer sessionPlayer;
void voiceSessionCue(SessionCue cue) {
  if (cue == SessionCue::Start) checkinWanted.store(false);
  sessionPlayer.request(cue);
}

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
  if (cfgHost != u.host || cfgPort != u.port || cfgTls != u.tls || cfgDevice != s.deviceCode) {
    cfgHost = u.host;
    cfgPort = u.port;
    cfgTls = u.tls;
    cfgDevice = s.deviceCode;
    voiceConfigChanged.store(true);
  }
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
  if (xStreamBufferBytesAvailable(playBuf) || writingAudio.load()) return true;
  uint32_t last = lastPlayMs.load();
  return last && millis() - last < ECHO_TAIL_MS;
}

LinkVoice voiceStatus() {
  State current = state.load();
  if (current == State::Idle) return LinkVoice::Idle;
  if (current == State::Connecting) return LinkVoice::Connecting;
  if (watching.load()) return LinkVoice::LightSleep;
  uint32_t played = lastReplyPlayedMs.load();
  return PlaybackTiming::speaking(millis(), played, replyEnded.load())
      ? LinkVoice::Speaking : LinkVoice::Listening;
}

// Drains the reply buffer into the amp. Its own task, so playback never waits
// on the WebSocket or the mic.
// [TH] ดึงเสียงตอบจากบัฟเฟอร์ส่งเข้าแอมป์ เป็นงานแยก การเล่นเสียงจึงไม่ต้องรอ WebSocket หรือไมค์
// The echo canceller's reference: what the speaker plays, 24 kHz down to the
// mic's 16 kHz. Every 3 input samples give 2: the first as is, and the point
// halfway between the next two, which is where the second output falls.
// [TH] สัญญาณอ้างอิงของตัวตัดเสียงสะท้อน คือเสียงที่ลำโพงเล่น ลดจาก 24 kHz เป็น 16 kHz ของไมค์
//      ทุก 3 ตัวอย่างได้ 2 ตัว: ตัวแรกตามเดิม และค่ากลางของสองตัวถัดไป ซึ่งตรงกับตำแหน่งของตัวที่สอง
// Independent speaker history for local detection. Never hold the lock
// during correlation, I2S, network I/O, or neural inference.
static PainEcho speakerHistory;
static portMUX_TYPE historyLock = portMUX_INITIALIZER_UNLOCKED;
static uint32_t historyAt = 0;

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
  uint32_t now = millis();
  portENTER_CRITICAL(&historyLock);
  if (!historyAt || now - historyAt > 180) speakerHistory.reset();
  speakerHistory.append(out, o);
  historyAt = now;
  portEXIT_CRITICAL(&historyLock);
  if (aec) xStreamBufferSend(refBuf, out, o * 2, 0);
}

static void playTask(void*) {
  static int16_t buf[480];  // 20 ms at 24 kHz
  bool running = false;
  PlaybackTiming timing;
  bool awaitingRefill = false;
  bool ownsCue = false;
  for (;;) {
    // Play local events at the reply rate, one block at a time. Preserve
    // queued AI audio and feed the same echo reference as normal speech.
    if (sessionPlayer.busy()) {
      if (!ownsCue && !ampClaimCue(PLAY_RATE)) {
        vTaskDelay(pdMS_TO_TICKS(5));
        continue;
      }
      ownsCue = true;
      wakeDing.cancel();
      size_t n = sessionPlayer.render(buf, sizeof buf / sizeof buf[0]);
      if (n) {
        ampWrite(buf, n);
        pushRef(buf, n);
        lastPlayMs.store(millis());
        continue;
      }
      ampReleaseCue();
      ownsCue = false;
    }
    // Never drain more reply PCM while the socket task handles a stop.
    if (stopAudio.load()) {
      wakeDing.cancel();
      vTaskDelay(pdMS_TO_TICKS(5));
      continue;
    }
    // A cue is not a reply: updating lastPlayMs would discard the start
    // of a question. Yield to real speech, cancellation and stop requests.
    if (state != State::Listening || xStreamBufferBytesAvailable(playBuf))
      wakeDing.cancel();
    else if (!running && wakeDing.render(buf)) {
      ampWrite(buf, WakeDing::Samples);
      pushRef(buf, WakeDing::Samples);
      continue;
    }
    if (!running) {
      if (awaitingRefill && replyEnded.load() && !xStreamBufferBytesAvailable(playBuf)) {
        // A delayed turn_complete with no further PCM is a normal ending.
        awaitingRefill = false;
        timing.complete();
      }
      if (!xStreamBufferBytesAvailable(playBuf)) {
        vTaskDelay(pdMS_TO_TICKS(5));
        continue;
      }
      if (awaitingRefill) {
        awaitingRefill = false;
        timing.gap();
        ++playGaps;
      }
      uint32_t bufferMs = timing.target();
      size_t bufferBytes = PLAY_RATE * 2 * bufferMs / 1000;
      uint32_t started = millis();
      while (!stopAudio.load() && !sessionPlayer.busy() && !replyEnded.load() && xStreamBufferBytesAvailable(playBuf) < bufferBytes &&
             millis() - started < bufferMs)
        vTaskDelay(pdMS_TO_TICKS(5));
      if (stopAudio.load() || sessionPlayer.busy()) continue;
      running = true;
      drainingReply.store(true);
    }
    // Wait outside the stream so a concurrent interrupt can reset it.
    uint32_t waitStart = millis();
    while (!xStreamBufferBytesAvailable(playBuf) && !replyEnded.load() &&
           millis() - waitStart < 20)
      vTaskDelay(pdMS_TO_TICKS(5));
    if (stopAudio.load()) continue;
    writingAudio.store(true);
    size_t got = xStreamBufferReceive(playBuf, buf, sizeof buf, 0);
    if (got >= 2) {
      size_t written = ampWrite(buf, got / 2);
      if (written != got / 2) ++shortWrites;
      if (written) pushRef(buf, written);
      uint32_t playedAt = millis();
      lastPlayMs.store(playedAt);
      lastReplyPlayedMs.store(playedAt);
      writingAudio.store(false);
    } else {
      writingAudio.store(false);
      running = false;
      drainingReply.store(false);
      if (replyEnded.load()) timing.complete();
      else awaitingRefill = true;
    }
  }
}

// Spoken "AI not available" if the cue is in flash, else the stop cue.
// [TH] เล่นเสียงแจ้งว่า AI ไม่พร้อม ถ้าไม่มีไฟล์นั้นในแฟลชจะใช้เสียง stop แทน
static void playOfflineCue() {
  playWav(LittleFS.exists("/ai_offline.wav") ? "/ai_offline.wav" : "/stop.wav");
}

static void finish(bool offline, bool sendEnd = true, bool discard = false) {
  if (state == State::Idle) return;
  // Idle first: disconnect() fires the DISCONNECTED callback, which calls
  // finish() again, and that second pass printed the stats twice.
  // [TH] ตั้งเป็นว่างก่อน เพราะ disconnect() เรียกกลับ DISCONNECTED ซึ่งเรียก finish() ซ้ำ ทำให้พิมพ์สถิติสองครั้ง
  wakeDing.cancel();
  dingOnReady = false;
  captionBoundary(true);
  bool quiet = watching;
  guardPlayback.store(false);
  muteReply = false;
  watching = watchAudio = watchCapable = false;
  watchRetry = millis() + 3000;
  setState(State::Idle);
  recStop();
  recLen = recPos = 0;
  if (sendEnd && ws.isConnected()) {
    ws.sendTXT("{\"type\":\"end\"}");
    if (!convOnStandby) ws.disconnect();  // a standby socket stays for the next wake word
  }
  convOnStandby = false;
  micStatsReport("[VOICE] mic sent");
  say("[VOICE] speaker: %lu mid-reply gaps, %lu bytes dropped, maxRxGap=%lums catchup=%lu interrupted=%lu i2sShort=%lu RSSI=%d\n",
      (unsigned long)playGaps.load(), (unsigned long)playDropped, (unsigned long)worstGap,
      (unsigned long)extraFrames, (unsigned long)interruptions, (unsigned long)shortWrites.load(), WiFi.RSSI());
  // Let a reply still in the buffer finish before the cue changes the rate.
  // [TH] ให้เสียงตอบที่ค้างในบัฟเฟอร์เล่นจบก่อน แล้วค่อยเปลี่ยนอัตราสุ่มสำหรับเสียงแจ้ง
  replyEnded.store(true);
  if (discard || quiet || motionActive.load() || stopAudio.load()) {
    xStreamBufferReset(playBuf);
    return;
  }
  uint32_t start = millis();
  while (playing()) {
    if (motionActive.load() || !PlaybackTiming::draining(
            start, millis(), PLAY_BUF_BYTES * 1000 / (PLAY_RATE * 2), ECHO_TAIL_MS)) {
      xStreamBufferReset(playBuf);
      say("[VOICE] skipped cue while draining audio\n");
      return;
    }
    delay(20);
  }
  if (motionActive.load()) return;
  if (offline) playOfflineCue();
  else beepDown();  // "the conversation closed" — เสียงลงแจ้งว่าจบบทสนทนา
}

static void monitorFault() {
  if (motionActive.load()) stopHeard.store(true);
}

static size_t readMonitorMic(int16_t* out, size_t count) {
  size_t received = micReadRaw(out, count);
  if (MonitorHealth::fault(motionActive.load(), received, count)) stopHeard.store(true);
  return received;
}

static void enterWatch() {
  wakeDing.cancel();
  watching = true;
  watchAudio = false;
  watchFill = 0;
  watchAt = keepAt = millis();
  watchLink.begin(watchAt);
  micFill = 0;
  watchLink.sent(ws.sendTXT("{\"type\":\"watch\",\"wake_kws\":true}"));
  say("[VOICE] light sleep\n");
}

static void resumeTalk(bool fromWake) {
  if (voiceMuteRequested()) return;
  if (watchLink.failed || !watchLink.resume(ws.sendTXT("{\"type\":\"resume\"}")) ||
      state == State::Idle) return;
  if (monitorFirst) {
    startedMs = millis();
    monitorFirst = false;
  }
  watching = watchAudio = muteReply = false;
  preroll.reset();
  uplinkEnvelope.reset();
  rumble.reset();
  gateOpenUntil = 0;
  engaged = false;
  lastActivityMs = lastTalkMs = millis();
  if (fromWake) wakeDing.request();
  say("[VOICE] awake\n");
}

static void onText(const uint8_t* payload, size_t len) {
  // Nothing on the idle standby link means a conversation: an older server
  // that does not know standby would send "ready" here. [TH] ตอนว่างไม่มีข้อความใดต้องทำอะไร ถ้าเซิร์ฟเวอร์รุ่นเก่าส่ง "ready" มาก็ข้าม
  JsonDocument doc;
  if (deserializeJson(doc, payload, len)) return;
  const char* type = doc["type"] | "";
  if (state == State::Idle) {
    // A direct stop can race the close of the voice channel on the standby socket.
    if (motionActive.load() && !strcmp(type, "stop_motion")) stopHeard.store(true);
    if (!strcmp(type, "capabilities")) monitorAvailable = doc["light"] | false;
    return;
  }
  if (!strcmp(type, "ready")) {
    if (state != State::Connecting) return;
    playbackCredit.reset(doc["pcm_seq"] | 0u);
    say("[VOICE] ready after %lu ms (TLS+socket %lu ms, server %lu ms)\n",
        (unsigned long)(millis() - connectT0), (unsigned long)(socketT - connectT0),
        (unsigned long)(millis() - socketT));
    gotReady = true;
    guardPlayback.store(doc["guard_pcm"] | false);
    watchCapable = doc["light"] | false;
    if (watching) {
      recStop();
      recLen = recPos = 0;
      if (!watchCapable) { finish(false); return; }
      // A monitor resumes without another ready packet. The last cue can
      // leave I2S at 16 kHz even though assistant audio is always 24 kHz.
      ampRate(PLAY_RATE);
      sendGain = SEND_BOOST;
      noiseFloor = 400.0f;
      micStatsReset();
      resetPlaybackStats();
      setState(State::Listening);
      enterWatch();
      return;
    }
    engaged = false;
    sendGain = SEND_BOOST;
    noiseFloor = 400.0f;
    gateOpenUntil = 0;
    preroll.reset();
    uplinkEnvelope.reset();
    rumble.reset();
    // "Talk now". The mic hears the beep, so playing() is held on through
    // the echo tail and those samples are drained, not sent.
    // [TH] "พูดได้เลย" ไมค์ได้ยินเสียงบี๊บด้วย จึงให้ playing() เป็นจริงต่ออีกช่วงหางเสียง แล้วทิ้งเสียงช่วงนั้นไม่ส่ง
    // The user may already be speaking. Only beep if recording was unavailable or this is a check-in.
    // [TH] ผู้ใช้อาจพูดต่อทันทีหลังคำปลุก จึงไม่ส่งเสียงแทรกขณะอัด
    if (!recKeep) {
      recStop();
      recLen = recPos = 0;
      beep();
      lastPlayMs = millis();
    }
    lastActivityMs = millis();
    lastTalkMs = millis();
    ampRate(PLAY_RATE);
    setState(State::Listening);
    if (dingOnReady && recKeep) wakeDing.request();  // otherwise beep() already played
    dingOnReady = false;
    micStatsReset();
    resetPlaybackStats();
  } else if (!strcmp(type, "light_closed") && watchCapable) {
    // Back to local wake only. A running cycle independently re-arms monitoring.
    finish(false, false);
  } else if (!strcmp(type, "guard_failed")) {
    guardPlayback.store(false);
    monitorFault();
    say("[VOICE] playback detector unavailable\n");
  } else if (!strcmp(type, "watch_ready") && watching) {
    watchLink.ready();
    if ((doc["failed"] | false) || (watchAudio && !(doc["audio"] | false))) {
      monitorFault();
      watchLink.sent(false);
      watchAudio = false;
      return;
    }
    watchAudio = doc["audio"] | false;
    say("[VOICE] light sleep, server detector %s\n", watchAudio ? "on" : "off");
  } else if (!strcmp(type, "wake") && watching) {
    resumeTalk(true);
  } else if (!strcmp(type, "transcript")) {
    lastTalkMs = millis();
    const char* role = doc["role"] | "";
    const char* part = doc["text"] | "";
    if (!watching && (!strcmp(role, "ai") || !strcmp(role, "user"))) {
      portENTER_CRITICAL(&captionMux);
      captions.add(role[0] == 'a', part);
      portEXIT_CRITICAL(&captionMux);
    }
    say("[VOICE] %s: %s\n", (const char*)(doc["role"] | "?"), (const char*)(doc["text"] | ""));
  } else if (!strcmp(type, "close")) {
    say("[VOICE] server closed the conversation after the goodbye\n");
    finish(false);
  } else if (!strcmp(type, "stop_motion")) {
    stopHeard.store(true);
    stopAudio.store(true);
    say("[VOICE] stop requested by the voice server\n");
  } else if (!strcmp(type, "turn_complete")) {
    captionBoundary(false);
    muteReply = false;
    replyEnded.store(true);
  } else if (!strcmp(type, "interrupted")) {
    ++interruptions;
    captionBoundary(false);
    wakeDing.cancel();
    lastReplyPlayedMs.store(0);
    muteReply = false;
    replyEnded.store(true);
    xStreamBufferReset(playBuf);
  } else if (!strcmp(type, "error")) {
    monitorFault();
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
      if (state == State::Idle || len < 2) break;
      playbackCredit.received += len & ~1u;
      if (watching || muteReply) break;
      {
        uint32_t now = millis();
        if (!replyEnded.load() && lastPacket && now - lastPacket > worstGap) worstGap = now - lastPacket;
        lastPacket = now;
      }
      replyEnded.store(false);
      // Drops what does not fit rather than block the socket task.
      // [TH] ส่วนที่ไม่พอที่ใส่จะถูกทิ้ง ดีกว่าทำให้งานซ็อกเก็ตค้าง
      playDropped += (len & ~1u) - xStreamBufferSend(playBuf, payload, len & ~1u, 0);
      break;
    case WStype_CONNECTED:
      if (state == State::Idle) {  // the standby link, not a conversation
        standbyUp = true;
        monitorAvailable = false;
        ws.sendTXT("{\"type\":\"capabilities\"}");
        standbyTrying = false;
        say("[VOICE] standby link up after %lu ms, heap %lu B, largest block %lu B\n",
            (unsigned long)(millis() - standbyStart), (unsigned long)ESP.getFreeHeap(),
            (unsigned long)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL));
        break;
      }
      socketT = millis();
      say("[VOICE] socket open after %lu ms, waiting for the server's ready\n",
          (unsigned long)(socketT - connectT0));
      break;
    case WStype_ERROR:
      say("[VOICE] socket error: %.*s\n", (int)len, payload ? (const char*)payload : "");
      break;
    case WStype_DISCONNECTED:
      if (watching) bootWatch = true;
      if (len && payload) say("[VOICE] socket closed: %.*s\n", (int)(len > 72 ? 72 : len), payload);
      if (standbyUp || state != State::Idle) monitorFault();
      standbyUp = false;
      if (state == State::Idle) {
        if (standbyTrying || convOnStandby) say("[VOICE] standby link down\n");
        standbyTrying = false;
        standbyRetryAt = millis() + 5000;
      } else {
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

static void wakeRelease();

static void start(bool checkin, bool monitor = false, bool fromWake = false) {
  if (voiceMuteRequested()) return;
  connectT0 = millis();
  socketT = connectT0;
  xSemaphoreTake(cfgLock, portMAX_DELAY);
  String host = cfgHost, device = cfgDevice;
  uint16_t port = cfgPort;
  bool tls = cfgTls;
  xSemaphoreGive(cfgLock);
  if (!netWifiUp() || !port) {
    say(port ? "[VOICE] no Wi-Fi\n" : "[VOICE] no server URL set\n");
    playOfflineCue();
    return;
  }
  wakeRelease();  // frees internal RAM for the TLS handshake
#if VOICE_STANDBY
  // Wake word with the link up: just begin on it. Otherwise drop any half-open
  // standby attempt first (still Idle, so the event does not end a conversation).
  // [TH] ถ้าลิงก์พร้อมอยู่แล้วก็แค่ส่ง begin ถ้าไม่พร้อมให้ตัดความพยายามที่ค้างก่อน (ยังเป็นว่างอยู่ เหตุการณ์จึงไม่จบบทสนทนา)
  bool viaStandby = standbyUp && ws.isConnected();
  if (!viaStandby && (standbyUp || standbyTrying)) {
    ws.disconnect();
    standbyUp = standbyTrying = false;
  }
  convOnStandby = viaStandby;
#else
  bool viaStandby = false;
#endif
  gotReady = false;
  watchLink = {};
  stopAudio.store(false);  // The independent motion stop latch is consumed by loop().
  conversation = !checkin;
  dingOnReady = fromWake;
  goodbyeAt = 0;
  micFill = 0;
  replyEnded.store(true);
  lastReplyPlayedMs.store(0);
  xStreamBufferReset(playBuf);
  startedMs = millis();
#if WAKE_ENGINE == 2
  mwwResetWake();  // preserve the stop detector across the wake boundary
#endif
  setState(State::Connecting);
  bootWatch = false;
  watching = monitorFirst = monitor;
  recStart(!checkin && !monitor, !fromWake && !monitor);
  if (viaStandby) {
    socketT = millis();
    say("[VOICE] standby link is up, sending begin\n");
    if (monitor) watchLink.sent(ws.sendTXT("{\"type\":\"monitor\"}"));
    else if (!checkin && monitorAvailable) watchLink.sent(ws.sendTXT("{\"type\":\"begin\",\"light\":true}"));
    else watchLink.sent(ws.sendTXT(checkin ? "{\"type\":\"begin\",\"checkin\":true}" : "{\"type\":\"begin\"}"));
    return;
  }
  say("[VOICE] %s://%s:%u, heap %lu B free, largest block %lu B\n", tls ? "wss" : "ws", host.c_str(), port,
      (unsigned long)ESP.getFreeHeap(), (unsigned long)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL));
  String path = "/api/voice?deviceId=" + netUrlEncode(device);
  path += "&pcmWindow=1";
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

// Opens, keeps and re-opens the idle link. Runs only while idle; a failed attempt
// is dropped after STANDBY_TRY_MS and retried after STANDBY_RETRY_MS, so a down
// server costs one blocked handshake per half minute at most.
// [TH] เปิด ถือ และเปิดใหม่ลิงก์ตอนว่าง ทำงานเฉพาะตอนว่าง ถ้าล้มเหลวจะทิ้งแล้วลองใหม่ทุก 30 วินาที
static void standbyTick() {
#if VOICE_STANDBY
  if (standbyUp) {
    ws.poll();
    if (millis() - standbyLogAt > 60000) {
      standbyLogAt = millis();
      say("[VOICE] standby link held, heap %lu B, largest block %lu B\n", (unsigned long)ESP.getFreeHeap(),
          (unsigned long)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL));
    }
    return;
  }
  if (standbyTrying) {
    ws.poll();
    if (!standbyTrying) return;
    if (millis() - standbyStart > STANDBY_TRY_MS) {
      say("[VOICE] standby link did not open, retrying later\n");
      ws.disconnect();
      standbyTrying = false;
      standbyRetryAt = millis() + STANDBY_RETRY_MS;
    }
    return;
  }
  if ((int32_t)(millis() - standbyRetryAt) < 0) return;
  xSemaphoreTake(cfgLock, portMAX_DELAY);
  String host = cfgHost, device = cfgDevice;
  uint16_t port = cfgPort;
  bool tls = cfgTls;
  xSemaphoreGive(cfgLock);
  if (!netWifiUp() || !port) return;
  static const Url home = parseUrl(DEFAULT_SERVER_URL);
  bool sendToken = tls && SERVER_TOKEN[0] && host == home.host;
  ws.setExtraHeaders(sendToken ? "Authorization: Bearer " SERVER_TOKEN : "");
  String path = "/api/voice?deviceId=" + netUrlEncode(device) + "&standby=1&pcmWindow=1";
  standbyStart = millis();
  standbyTrying = true;
  if (tls) ws.beginSslWithCA(host.c_str(), port, path.c_str(), SERVER_ROOT_CA);
  else ws.begin(host.c_str(), port, path.c_str());
#endif
}

static void toggle() {
  if (state != State::Idle) finish(false);
  else start(false);
}

// Boost for what goes to the AI. Bench 2026-12-04: the board's own recording
// at gain 1 got no response from Gemini at all, and the same audio x4 got a
// transcript and a reply. A plain x4 clipped close speech (42%), so this
// limiter turns loud samples down instead (instant attack, about 1 s back to
// full boost). The silence timer still reads the unboosted level.
// [TH] ขยายเฉพาะเสียงที่ส่งให้ AI ทดสอบ 2026-12-04: เสียงที่บอร์ดอัดเองที่เกน 1 Gemini ไม่ตอบเลย
//      แต่เสียงเดียวกันคูณ 4 ได้ทั้งข้อความและคำตอบ การคูณ 4 ตรง ๆ ทำให้เสียงพูดใกล้ล้น (42%)
//      ตัวจำกัดนี้จึงลดเสียงดังลงแทน (ลดทันที คืนเต็มในราว 1 วินาที) ตัวจับเวลาความเงียบยังวัดระดับก่อนขยาย

static void sendBoost(int16_t* s, size_t n) {
  for (size_t i = 0; i < n; i++) {
    float v = s[i] * sendGain;
    float a = fabsf(v);
    if (a > SEND_CEILING) {
      sendGain *= SEND_CEILING / a;
      v = copysignf(SEND_CEILING, v);
    } else {
      sendGain = min(SEND_BOOST, sendGain * 1.00005f);
    }
    s[i] = (int16_t)v;
  }
}

// Mic boost for the wake-word models (raw mic x4, clamped), see wakeFeed().
// [TH] ค่าขยายไมค์สำหรับโมเดลคำปลุก (ไมค์ดิบคูณ 4 และตัดไม่ให้ล้น) ดู wakeFeed()
static const int WAKE_GAIN = 4;

// The board's own stop word. During a conversation (and the seconds spent
// connecting) a second model listens for "หยุด". It does not go through the AI
// or the server: voiceTakeStop() hands the hit to loop(), which asks the session
// to stop, the same way the STOP button and the server's stop do (the leg comes
// down first, then the machine stops). A stop nobody wanted is harmless, a
// missed one is not.
// [TH] คำหยุดบนบอร์ดเอง ระหว่างบทสนทนา (และช่วงที่กำลังเชื่อมต่อ) โมเดลที่สองฟังคำว่า "หยุด" ไม่ผ่าน AI หรือเซิร์ฟเวอร์
//      voiceTakeStop() ส่งต่อให้ loop() ซึ่งสั่งหยุดรอบเหมือนปุ่ม STOP และคำสั่งหยุดจากเซิร์ฟเวอร์
//      (ขาลงก่อนแล้วเครื่องค่อยหยุด) การหยุดโดยไม่จำเป็นไม่เป็นอันตราย แต่การไม่หยุดเป็นอันตราย
bool voiceTakeStop() {
  return stopHeard.exchange(false);
}

#include "pain_detector.h"
#include "wake_extra.h"
#include "wake_vote.h"

static PainDetector detector;  // FFT scratch shared by the two local classifiers

// The recorder owns the mic while connecting. recStop() hands it back
// before live streaming or idle monitoring resumes.
static bool painFeed(const int16_t* s, size_t n) {
  static uint32_t last = 0;
  uint32_t now = millis();
  if (!motionActive.load()) {
    if (last) detector.reset();
    last = 0;
    return false;
  }
  if (!last || now - last > 120) detector.reset();
  last = now;
  if (!detector.feed(s, n)) return false;
  say("[VOICE] offline pain keyword candidate\n");
#if defined(MEDFLEX_PAIN_STOP) && MEDFLEX_PAIN_STOP
  stopHeard.store(true);
  stopAudio.store(state != State::Idle);
  return true;
#else
  return false;
#endif
}

static void stopFeed(const int16_t* s, size_t n, bool duringPlayback=false) {
  static PainEcho echo;

  if (duringPlayback && motionActive.load()) {
    uint32_t now=millis();
    portENTER_CRITICAL(&historyLock);
    uint32_t stamp = historyAt;
    echo = speakerHistory;
    portEXIT_CRITICAL(&historyLock);
    bool fresh = stamp && (int32_t)(now - stamp) <= 180;
    int16_t local[PainEcho::Block];
    for (size_t offset=0;offset<n;offset+=PainEcho::Block) {
      size_t len=min(n-offset,(size_t)PainEcho::Block);
      memcpy(local,s+offset,len*sizeof(int16_t));
      if (fresh && len == PainEcho::Block) echo.filterBlock(local);
      painFeed(local,len);
    }
  } else {
    painFeed(s,n);
  }
#if WAKE_ENGINE == 2
  if (!mwwStopLoaded()) return;
  int16_t b[320];
  while (n) {
    size_t m = n < 320 ? n : 320;
    for (size_t i = 0; i < m; i++) b[i] = (int16_t)constrain((int)s[i] * WAKE_GAIN, -32768, 32767);
    if (mwwFeed(b, m, MWW_STOP) & MWW_STOP) {
      stopHeard = true;
      stopAudio = true;
      say("[VOICE] stop word heard on the board\n");
    }
    s += m;
    n -= m;
  }
#endif
}

// One echo-cancelled chunk of mic audio to the server while the reply plays.
// [TH] ส่งเสียงไมค์ที่ตัดเสียงสะท้อนแล้วหนึ่งช่วงไปเซิร์ฟเวอร์ ระหว่างเล่นเสียงตอบ
// Odd-length tagged PCM is negotiated in ready. It is never an AI input.
// Always run locally during playback. Upload only in negotiated guard or manual barge-in mode.
static void aecTick(bool guard) {
  size_t received = readMonitorMic(aecMic, aecChunk);
  if (!received) return;
  // A short read must not reuse old samples. Keep the valid local audio.
  if (received < (size_t)aecChunk) {
    memset(aecMic + received, 0, (aecChunk - received) * sizeof(int16_t));
  }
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
  stopFeed(aecOut, received, true);
  // Local AEC is independent of the two opt-in upstream modes.
  if (voiceMuteRequested() || (!guard && !aecOn)) return;
  if (guard) {
    static uint8_t packet[5 + 2 * 800];
    // AEC chunk sizes depend on the installed ESP-SR build.
    for (int offset = 0; offset < (int)received; offset += 800) {
      if (voiceMuteRequested()) return;
      int n = min(800, (int)received - offset);
      memcpy(packet, "MFG1", 5);
      memcpy(packet + 5, aecOut + offset, n * 2);
      if (!ws.sendBIN(packet, 5 + n * 2)) {
        monitorFault();
        break;
      }
    }
  } else if (aecOn) {
    sendBoost(aecOut, received);
    if (!voiceMuteRequested() && !ws.sendBIN((uint8_t*)aecOut, received * 2)) monitorFault();
  }
}

// One SEND_SAMPLES block in micBuf through the noise gate and out.
// [TH] ส่งเสียงหนึ่งช่วงใน micBuf ผ่านประตูตัดเสียงรบกวนแล้วส่งออก
static void gateSend() {
  if (voiceMuteRequested()) return;
  rumble.apply(micBuf, SEND_SAMPLES);
  // Use RMS for speech timers and reduce the background between words.
  // Do not replace whole frames of a quiet voice with digital silence.
  double sq = 0;
  for (size_t i = 0; i < SEND_SAMPLES; i++) sq += (double)micBuf[i] * micBuf[i];
  float rms = sqrtf(sq / SEND_SAMPLES);
  // Keep quieter syllables once speech has started. Background noise
  // still has to clear the original threshold to open a new utterance.
  bool inSpeech = gateOpenUntil && (int32_t)(gateOpenUntil - millis()) > 0;
  bool speech = rms > noiseFloor * (inSpeech ? 1.55f : GATE_RATIO) && rms > GATE_MIN_RMS;
  if (!speech) noiseFloor = 0.9f * noiseFloor + 0.1f * rms;  // average of the quiet blocks
  else {
    // The floor also creeps up during "speech", so a noise that starts
    // mid-session (a fan, amp hiss) is learned within ~2 s instead of
    // holding the gate, and the silence timer, open for good.
    // [TH] ระดับเสียงรบกวนค่อยๆ ขยับขึ้นระหว่าง "เสียงพูด" ด้วย เสียงรบกวนที่เพิ่งเริ่ม (พัดลม เสียงซ่าแอมป์)
    //      จึงถูกเรียนรู้ภายในราว 2 วินาที ไม่ค้างประตูและตัวจับเวลาความเงียบไว้ตลอด
    noiseFloor = 0.99f * noiseFloor + 0.01f * rms;
    gateOpenUntil = millis() + GATE_HANG_MS;
    lastActivityMs = millis();
    engaged = true;
    static uint32_t lastGateLog = 0;
    if (millis() - lastGateLog > 1000) {  // what keeps the session open, once a second
      lastGateLog = millis();
      say("[VOICE] gate open: RMS %.0f, floor %.0f\n", rms, noiseFloor);
    }
  }
  bool open = speech || (gateOpenUntil && (int32_t)(gateOpenUntil - millis()) > 0);
  preroll.push(gateRing, micBuf, open, [](int16_t* out, bool voiced) {
    // Preserve low-level syllables for the server filter. Keep the original
    // detector and stop-word input independent from the outgoing gain.
    sendBoost(out, SEND_SAMPLES);
    uplinkEnvelope.apply(out, SEND_SAMPLES, voiced);
    if (!voiceMuteRequested() && !ws.sendBIN((uint8_t*)out, SEND_SAMPLES * sizeof(int16_t))) monitorFault();
  });
}

static void tick() {
  if (state == State::Idle) return;
  const uint32_t pollStarted = millis();
  if (!stopAudio.load() && !watchLink.failed) ws.poll();
  if (state != State::Idle && watchLink.expired(millis(), CONNECT_TIMEOUT_MS)) {
    // Outside the socket callback: do not keep a half-open monitor alive
    // with keep packets or forward speech after a failed resume.
    monitorFault();
    bootWatch = watching.load();
    say("[VOICE] control send or watch handshake failed, resetting socket\n");
    finish(false, false, true);
    ws.disconnect();
    standbyUp = standbyTrying = false;
    standbyRetryAt = millis() + 3000;
    return;
  }
  // WebSocketsClient handles one message per loop. Drain ready bursts before
  // another blocking mic read, but give control and microphone work priority.
  for (unsigned frames = 1; drainingReply.load() && state == State::Listening && !watching && !stopAudio.load() &&
       frames < 4 && millis() - pollStarted < 3; ++frames) {
    int available = ws.pendingBytes();
    if (!PlaybackTiming::catchUp(drainingReply.load(), frames, millis() - pollStarted, available,
                                 xStreamBufferBytesAvailable(playBuf), playbackCredit.seq != 0)) break;
    ws.poll();
    ++extraFrames;
  }
  if (state == State::Idle) return;
  if (stopAudio.load()) {
    wakeDing.cancel();
    dingOnReady = false;
    muteReply = PlaybackTiming::muteUntilBoundary(muteReply, !watching, replyEnded.load());
    lastReplyPlayedMs.store(0);
    replyEnded.store(true);
    xStreamBufferReset(playBuf);
    stopAudio.store(false);
    if (ws.isConnected()) ws.sendTXT("{\"type\":\"stop_audio\"}");
  }
  // Credit follows local stop handling, never precedes it. Older servers
  // omit pcm_seq and get no new control traffic.
  if (state == State::Listening && playbackCredit.seq && !stopAudio.load()) {
    uint32_t now = millis();
    size_t queued = xStreamBufferBytesAvailable(playBuf);
    if (playbackCredit.due(now, queued)) {
      uint32_t retired = playbackCredit.received - queued;
      char ack[96];
      snprintf(ack, sizeof ack, R"({"type":"pcm_ack","seq":%lu,"bytes":%lu,"rx":%lu})",
               (unsigned long)playbackCredit.seq, (unsigned long)retired, (unsigned long)playbackCredit.received);
      if (ws.sendTXT(ack)) playbackCredit.sent(now, retired);
    }
  }
  if (state == State::Connecting) {
    if (millis() - startedMs > CONNECT_TIMEOUT_MS) {
      monitorFault();
      say("[VOICE] server did not answer\n");
      finish(true);
      return;
    }
    // The recorder task reads the mic and listens for "หยุด" until ready.
    // [TH] งานบันทึกอ่านไมค์และฟังคำว่า "หยุด" จนกว่าเซิร์ฟเวอร์จะพร้อม
    return;
  }
  // Hard cap: noise or echo can keep the silence timer from ever firing, and
  // every second open is billed by the AI provider.
  // [TH] จำกัดเวลาสูงสุด เสียงรบกวนหรือเสียงสะท้อนอาจทำให้ตัวจับเวลาความเงียบไม่ทำงาน และทุกวินาทีที่เปิดอยู่เสียค่าใช้จ่าย
  if (!watching && millis() - startedMs > MAX_TALK_MS) {
    say("[VOICE] %lu s limit reached, closing\n", (unsigned long)(MAX_TALK_MS / 1000));
    finish(false);
    return;
  }
  if (watching) {
    if (motionActive.load()) {
      watchAt = millis();
      checkinWanted = false;
    }
    if (millis() - watchAt >= LIGHT_MS || checkinWanted || (!monitorFirst && millis() - startedMs > MAX_TALK_MS)) {
      finish(false);
    } else if (millis() - keepAt >= 2000) {
      keepAt = millis();
      watchLink.sent(ws.sendTXT("{\"type\":\"keep\"}"));
    }
    return;
  }
  // turn_complete drains the speaker. Only the silence deadline ends a conversation.
  if (conversation && !playing() && !recOn && recPos >= recLen &&
      PlaybackTiming::conversationExpired(millis(), lastActivityMs, lastTalkMs)) {
    say("[VOICE] 300 s idle, ending conversation\n");
    finish(false);
    return;
  }
  // While the reply plays: echo-cancelled streaming (barge-in), or with e off,
  // half-duplex: the mic mostly hears the speaker, so its DMA is drained and the
  // echo is never sent, which keeps it out of the stats.
  // [TH] ระหว่างเล่นเสียงตอบ: ส่งเสียงที่ตัดเสียงสะท้อนแล้ว (พูดแทรกได้) หรือถ้าปิดด้วย e จะฟังทีละฝั่ง
  //      ดึงข้อมูลไมค์ทิ้ง เสียงสะท้อนไม่ได้ส่งออก จึงไม่นับในสถิติ
  // The audio recorded while connecting goes out first, as fast as the gate
  // takes it, then live audio continues from where it ends.
  // [TH] เสียงที่บันทึกระหว่างเชื่อมต่อส่งออกก่อน แล้วเสียงสดต่อจากจุดที่บันทึกจบ
  if (recOn || recPos < recLen) {
    if (playing()) {  // the AI already answers: the rest would be its echo
      recStop();
      recLen = recPos = 0;
    } else {
      for (int n = 0; n < 8 && recLen - recPos >= SEND_SAMPLES; n++) {
        memcpy(micBuf, recBuf + recPos, sizeof micBuf);
        recPos += SEND_SAMPLES;
        micClean(micBuf, SEND_SAMPLES);
        gateSend();
      }
      if (recLen - recPos < SEND_SAMPLES) {
        recStop();
        // The recorder may finish another 160 samples while recStop waits.
        // Drain complete packets next tick. Only a partial packet fits before
        // the next live 160-sample read.
        size_t rest = recLen - recPos;
        if (rest >= SEND_SAMPLES) return;
        rest -= rest % 160;  // whole noise-suppressor frames
        memcpy(micBuf, recBuf + recPos, rest * 2);
        micClean(micBuf, rest);
        micFill = rest;
        recLen = recPos = 0;
      }
      return;
    }
  }
  if (playing()) {
    lastActivityMs = millis();
    lastTalkMs = millis();
    engaged = true;
    micFill = 0;
    bool guard = motionActive.load() && guardPlayback.load();
    if (guard && !aec) monitorFault();
    if (aec) {
      aecTick(guard);
      return;
    }
    int16_t drop[160];
    micStatsCount(false);
    size_t received = micRead(drop, 160);
    if (received != 160) monitorFault();
    micStatsCount(true);
    stopFeed(drop, received, true);
    return;
  }
  if (refBuf && xStreamBufferBytesAvailable(refBuf)) xStreamBufferReset(refBuf);
  // Keep servicing the socket between 10 ms noise-suppression frames.
  static_assert(SEND_SAMPLES % 160 == 0, "whole mic frames required");
  if (micFill > SEND_SAMPLES - 160 || micFill % 160) {
    say("[MIC] invalid fill %u, resetting packet\n", (unsigned)micFill);
    micFill = 0;
  }
  size_t got = readMonitorMic(micBuf + micFill, 160);
  if (got != 160) {
    say("[MIC] short read %u/160\n", (unsigned)got);
    return;
  }
  micClean(micBuf + micFill, got);
  if (got) stopFeed(micBuf + micFill, got);
  micFill += got;
  if (micFill == SEND_SAMPLES) {
    gateSend();
    micFill = 0;
  }
  if (goodbyeAt) {
    if (lastActivityMs > goodbyeAt) goodbyeAt = 0;  // the user spoke again
    else if (millis() - goodbyeAt > GOODBYE_WAIT_MS) {
      say("[VOICE] no close after the goodbye, closing\n");
      finish(false);
    }
    return;
  }
  if (conversation) return;
  uint32_t quietLimit = engaged ? SILENCE_CLOSE_MS : START_GRACE_MS;
  if (engaged && millis() - lastActivityMs > quietLimit && ws.isConnected()) {
    say("[VOICE] %lu s of silence, asking the AI to say goodbye\n", (unsigned long)(quietLimit / 1000));
    ws.sendTXT("{\"type\":\"idle\"}");
    goodbyeAt = millis();
    return;
  }
  if (millis() - lastActivityMs > quietLimit) {
    say("[VOICE] %lu s of silence, closing (noise floor RMS %.0f)\n", (unsigned long)(quietLimit / 1000),
        noiseFloor);
    finish(false);
  } else if (millis() - lastTalkMs > TALK_IDLE_MS) {
    say("[VOICE] %lu s with no words, closing (noise floor RMS %.0f)\n",
        (unsigned long)(TALK_IDLE_MS / 1000), noiseFloor);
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
      "n noise suppression off/mild/medium/aggressive, t tone, c cues, +/- volume, e barge-in on/off, i info, w Wi-Fi check,\n"
      "r 4 s bench recording, R<seconds> wake word recording (wakeword/board_record.py), h help\n");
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

// Bench numbers for the k key: is audio reaching the detector, and how loud.
// [TH] ตัวเลขสำหรับปุ่ม k: เสียงถึงตัวจับคำปลุกไหม และดังเท่าไร
static volatile uint32_t wakeFeeds = 0, wakeFetches = 0, wakeFails = 0;
static volatile float wakeVolume = -99;
static int wakePeak = 0;  // loudest fed sample since the last k
// Per k window: raw mic mean/RMS before the boost, clipped samples after it,
// and the RMS/peak of what the front end hands WakeNet.
// [TH] ต่อหนึ่งช่วง k: ค่าเฉลี่ยและ RMS ของไมค์ก่อนขยาย จำนวนที่ล้นหลังขยาย และ RMS/พีคของเสียงที่ส่งให้ WakeNet
static int64_t wakeRawSum = 0;
static double wakeRawSq = 0;
static uint32_t wakeRawN = 0, wakeClipped = 0;
static volatile double wakeOutSq = 0;
static volatile uint32_t wakeOutN = 0;
static volatile int wakeOutPeak = 0;
static const float WAKE_THRESHOLD = 0.5f;  // model default ~0.63; range 0.4-0.9999

// The wake engine lives only while idle. It holds about 36 KB of internal
// RAM, and with it loaded the AI's TLS handshake found no large enough block
// and never connected. wakeLock keeps the detect task out of fetch() while
// the engine is destroyed.
// [TH] ตัวจับคำปลุกมีอยู่เฉพาะตอนว่าง มันใช้ RAM ภายในราว 36 KB ถ้าค้างไว้ การเชื่อมต่อ TLS ของ AI
//      หาก้อนหน่วยความจำใหญ่พอไม่ได้และเชื่อมต่อไม่ติด wakeLock กันไม่ให้งานตรวจจับเรียก fetch() ขณะทำลายตัวจับ
static afe_config_t* wakeCfg = nullptr;
static SemaphoreHandle_t wakeLock = nullptr;

static void wakeDetectTask(void*) {
  for (;;) {
    xSemaphoreTake(wakeLock, portMAX_DELAY);
    // Short wait, so wakeRelease() never waits long for the lock.
    // [TH] รอสั้น ๆ เพื่อให้ wakeRelease() ไม่ต้องรอล็อกนาน
    afe_fetch_result_t* res = afeData ? afe->fetch_with_delay(afeData, pdMS_TO_TICKS(100)) : nullptr;
    if (!res || res->ret_value == ESP_FAIL) {
      if (afeData) wakeFails++;
      xSemaphoreGive(wakeLock);
      vTaskDelay(pdMS_TO_TICKS(20));
      continue;
    }
    wakeFetches++;
    wakeVolume = res->data_volume;
    if (res->data) {
      int n = res->data_size / 2;
      double sq = 0;
      int pk = wakeOutPeak;
      for (int i = 0; i < n; i++) {
        int v = res->data[i];
        sq += (double)v * v;
        pk = max(pk, abs(v));
      }
      wakeOutSq = wakeOutSq + sq;
      wakeOutN = wakeOutN + n;
      wakeOutPeak = pk;
    }
    if (res->wakeup_state == WAKENET_DETECTED) wakeHeard = true;
    xSemaphoreGive(wakeLock);
    vTaskDelay(1);  // let wakeRelease() take the lock
  }
}

static void wakeLoad() {
  if (afeData || !wakeCfg) return;
  xSemaphoreTake(wakeLock, portMAX_DELAY);
  afeData = afe->create_from_config(wakeCfg);
  if (afeData) afe->set_wakenet_threshold(afeData, 1, WAKE_THRESHOLD);
  wakeHeard = false;
  xSemaphoreGive(wakeLock);
}

static void wakeRelease() {
  if (!afeData) return;
  xSemaphoreTake(wakeLock, portMAX_DELAY);
  afe->destroy(afeData);
  afeData = nullptr;
  wakeHeard = false;
  xSemaphoreGive(wakeLock);
}

// Bench aid: record 4 s of exactly what a conversation would send (micRead,
// same gain) and print it as base64 lines, so a PC can rebuild the WAV.
// [TH] เครื่องมือทดสอบ: อัดเสียง 4 วินาทีแบบเดียวกับที่ส่งให้ AI แล้วพิมพ์เป็น base64 ให้ PC ประกอบเป็น WAV
static void recordDump() {
  const size_t n = 16000 * 4;
  int16_t* buf = (int16_t*)ps_malloc(n * 2);
  if (!buf) return;
  say("[REC] start\n");
  for (size_t got = 0; got < n;) got += micRead(buf + got, min((size_t)512, n - got));
  say("[REC] data\n");
  const uint8_t* bytes = (const uint8_t*)buf;
  unsigned char line[80];
  for (size_t i = 0; i < n * 2; i += 57) {
    size_t olen = 0;
    mbedtls_base64_encode(line, sizeof(line), &olen, bytes + i, min((size_t)57, n * 2 - i));
    line[olen] = 0;
    Serial.printf("[REC] %s\n", line);
  }
  say("[REC] end\n");
  free(buf);
}

// Wake word training aid for wakeword/board_record.py: R<seconds> records the
// raw mic (no gain, the samples the wake engine starts from) into PSRAM, then
// sends it as base64 lines at 921600 baud, each with its own CRC. Every line is
// one Serial call, so log lines from other tasks can land between lines but
// never inside one, and the PC script skips them.
// [TH] เครื่องมืออัดเสียงฝึกคำปลุก ใช้คู่กับ wakeword/board_record.py: R<วินาที> อัดเสียงไมค์ดิบ (ไม่คูณเกน)
//      ลง PSRAM แล้วส่งเป็นบรรทัด base64 ที่ 921600 baud แต่ละบรรทัดมี CRC ของตัวเอง
static constexpr uint32_t REC_BAUD = 921600;
static constexpr size_t REC_CHUNK = 96;  // bytes per line, 128 base64 characters

static void recordLong(int seconds) {
  seconds = constrain(seconds, 1, 120);
  const size_t n = 16000 * (size_t)seconds;
  int16_t* buf = (int16_t*)ps_malloc(n * 2);
  if (!buf) {
    say("[RECBIN] error no PSRAM for %d s\n", seconds);
    return;
  }
  say("[RECBIN] start %d\n", seconds);
  uint32_t lastSec = 0;
  for (size_t got = 0; got < n;) {
    size_t r = micReadRaw(buf + got, min((size_t)512, n - got));
    if (!r) break;
    got += r;
    if (got / 16000 != lastSec) say("[RECBIN] rec %lu\n", (unsigned long)(lastSec = got / 16000));
  }
  const uint8_t* bytes = (const uint8_t*)buf;
  say("[RECBIN] size %u crc %08lx baud %lu\n", (unsigned)(n * 2), (unsigned long)esp_rom_crc32_le(0, bytes, n * 2),
      (unsigned long)REC_BAUD);
  Serial.flush();
  delay(300);
  Serial.updateBaudRate(REC_BAUD);
  delay(300);  // the PC switches baud when it reads the size line
  const size_t lines = (n * 2 + REC_CHUNK - 1) / REC_CHUNK;
  auto sendLine = [&](size_t seq) {
    unsigned char b64[140];
    size_t i = seq * REC_CHUNK, len = min(REC_CHUNK, n * 2 - i), olen = 0;
    mbedtls_base64_encode(b64, sizeof(b64), &olen, bytes + i, len);
    b64[olen] = 0;
    Serial.printf("[RB] %u %s %08lx\n", (unsigned)seq, b64, (unsigned long)esp_rom_crc32_le(0, bytes + i, len));
  };
  for (size_t seq = 0; seq < lines; seq++) sendLine(seq);
  Serial.printf("[RECBIN] end\n");
  // The PC asks again for lines it lost ("M 12 13 ..."), and says D when it has
  // them all. A missing PC times out after 5 s.
  // [TH] PC ขอบรรทัดที่หายซ้ำได้ ("M 12 13 ...") แล้วส่ง D เมื่อครบ ถ้าไม่มี PC จะหมดเวลาใน 5 วินาที
  Serial.setTimeout(5000);
  while (Serial.available() && Serial.peek() != 'M' && Serial.peek() != 'D') Serial.read();  // the \n after R<seconds>
  for (;;) {
    String req = Serial.readStringUntil('\n');
    req.trim();
    if (!req.startsWith("M")) break;  // "D", or the 5 s timeout
    for (int p = 1; p < (int)req.length();) {
      while (p < (int)req.length() && req[p] == ' ') p++;
      long seq = req.substring(p).toInt();
      while (p < (int)req.length() && req[p] != ' ') p++;
      if (seq >= 0 && (size_t)seq < lines) sendLine(seq);
    }
    Serial.printf("[RECBIN] end\n");
  }
  Serial.flush();
  delay(300);
  Serial.updateBaudRate(115200);
  free(buf);
}

static bool mwwOn = false, mwwStale = false;  // WAKE_ENGINE 2: model loaded, audio predates a conversation

static void wakeStats() {
#if WAKE_ENGINE == 2
  say("[WAKE] \"%s\" %s, peak probability %u/255 (fires above %u)\n", mwwName(), mwwOn ? "on" : "off", mwwPeak(),
      mwwCutoff());
  say("[WAKE] stop word \"%s\" %s, peak probability %u/255 (fires above %u)\n", mwwStopName(),
      mwwStopLoaded() ? "on" : "off", mwwStopPeak(), mwwStopCutoff());
#endif
  say("[WAKE] %s, fed %lu chunks, fetched %lu, failed %lu, input volume %.1f dB, peak %d\n", afeData ? "on" : "off",
      (unsigned long)wakeFeeds, (unsigned long)wakeFetches, (unsigned long)wakeFails, wakeVolume, wakePeak);
  uint32_t n = wakeRawN ? wakeRawN : 1, on = wakeOutN ? wakeOutN : 1;
  say("[WAKE] raw mean %ld rms %.0f | fed peak %d x4 would clip %lu | out rms %.0f peak %d\n", (long)(wakeRawSum / n),
      sqrt(wakeRawSq / n), wakePeak, (unsigned long)wakeClipped, sqrt(wakeOutSq / on), wakeOutPeak);
  wakePeak = 0;
  wakeRawSum = 0;
  wakeRawSq = 0;
  wakeRawN = wakeClipped = 0;
  wakeOutSq = 0;
  wakeOutN = 0;
  wakeOutPeak = 0;
}

static void wakeBegin() {
#if WAKE_ENGINE == 2
  static int16_t mwwBuf[160];  // 10 ms, one feature step
  wakeBuf = mwwBuf;
  wakeChunk = 160;
  mwwOn = mwwBegin();
  if (mwwOn)
    say("[VOICE] wake word on: say \"%s\" (heap %lu B free)\n", mwwName(), (unsigned long)ESP.getFreeHeap());
  else
    say("[VOICE] wake word could not start; use the talk button\n");
  return;
#endif
  srmodel_list_t* models = esp_srmodel_init("model");
  afe_config_t* cfg = models ? afe_config_init("M", models, AFE_TYPE_SR, AFE_MODE_LOW_COST) : nullptr;
  if (cfg) {
    // One mic, no reference channel: only WakeNet is wanted.
    // [TH] ไมค์ตัวเดียว ไม่มีช่องอ้างอิง ต้องการแค่ WakeNet
    cfg->aec_init = false;
    cfg->se_init = false;
    cfg->vad_init = false;
    // The model and its buffers go to PSRAM. In internal RAM they left the
    // AI's TLS handshake without a large enough block, so it never connected.
    // [TH] โมเดลและบัฟเฟอร์ไปอยู่ใน PSRAM ถ้าอยู่ใน RAM ภายใน การเชื่อมต่อ TLS ของ AI จะหาก้อนหน่วยความจำใหญ่พอไม่ได้
    cfg->memory_alloc_mode = AFE_MEMORY_ALLOC_MORE_PSRAM;
    afe = esp_afe_handle_from_config(cfg);
    wakeCfg = cfg;  // kept: the engine is rebuilt from it after each conversation
    say("[VOICE] wake word model %s\n", cfg->wakenet_model_name ? cfg->wakenet_model_name : "none");
  }
  wakeLock = xSemaphoreCreateMutex();
  if (afe && wakeLock) wakeLoad();
  if (afeData) {
    wakeChunk = afe->get_feed_chunksize(afeData);
    wakeBuf = (int16_t*)heap_caps_malloc(wakeChunk * 2, MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
  }
  if (!afeData || !wakeBuf ||
      xTaskCreatePinnedToCore(wakeDetectTask, "wake", 8192, nullptr, 2, nullptr, 0) != pdPASS) {
    wakeRelease();
    wakeCfg = nullptr;
    say("[VOICE] wake word could not start: flash with PartitionScheme=esp_sr_16; use the talk button\n");
    return;
  }
  say("[VOICE] wake word on: say \"Hi ESP\" (%d-sample chunks, heap %lu B free)\n", wakeChunk,
      (unsigned long)ESP.getFreeHeap());
}

// One chunk of idle mic audio to the wake word, rebuilding the engine first
// when a conversation just ended.
// [TH] ป้อนเสียงไมค์ตอนว่างหนึ่งช่วงให้ตัวจับคำปลุก ถ้าเพิ่งจบบทสนทนาให้สร้างตัวจับใหม่ก่อน

static void wakeFeed() {
#if WAKE_ENGINE == 2
  static WakeExtra extra;
  static WakeVote vote;
  static uint32_t previous=0;
  // The model stays loaded (its arena is in PSRAM); it only forgets the audio
  // from before the conversation.
  // [TH] โมเดลโหลดค้างไว้ (หน่วยความจำอยู่ใน PSRAM) แค่ลืมเสียงก่อนบทสนทนา
  if (!MonitorHealth::needsMic(mwwOn, motionActive.load(), watching && watchAudio)) return;
  if (state != State::Idle && !(watching && state == State::Listening)) {
    mwwStale = true;
    return;
  }
  if (mwwOn && mwwStale) {
    mwwResetWake();
    extra.reset();
    vote.reset();
    mwwStale = false;
  }
#else
  if (!wakeCfg) return;
  if (state != State::Idle) {
    wakeRelease();
    return;
  }
  wakeLoad();  // a fresh engine after a conversation, with no stale audio in it
  if (!afeData) return;
#endif
  if (readMonitorMic(wakeBuf, wakeChunk) == (size_t)wakeChunk) {
#if WAKE_ENGINE == 2
    if (painFeed(wakeBuf, wakeChunk)) {
      wakeHeard = false;
      return;
    }
    uint32_t sampleTime=millis();
    if (sampleTime-previous>120) {
      extra.reset();
      vote.reset();
    }
    previous=sampleTime;
    bool secondary=mwwOn && extra.feed(detector,wakeBuf,wakeChunk);
#endif
    // Gain 1 suits the AI but leaves speech too quiet for WakeNet, so the
    // wake path gets its own boost, clamped so loud bursts don't wrap.
    // [TH] เกน 1 เหมาะกับ AI แต่เสียงเบาเกินสำหรับ WakeNet จึงขยายเฉพาะทางคำปลุก และตัดไม่ให้ล้นตอนเสียงดัง
    int rawPeak = 0;
    for (int i = 0; i < wakeChunk; i++) {
      int raw = wakeBuf[i];
      rawPeak = max(rawPeak, abs(raw));
      wakeRawSum += raw;
      wakeRawSq += (double)raw * raw;
      if (raw * WAKE_GAIN > 32767 || raw * WAKE_GAIN < -32768) wakeClipped++;
      wakeRawN++;
    }
    // Keep the quiet-room gain, but scale the whole frame when x4 would clip.
    int gainQ8 = rawPeak ? min(WAKE_GAIN * 256, 32767 * 256 / rawPeak) : WAKE_GAIN * 256;
    for (int i = 0; i < wakeChunk; i++) {
      wakeBuf[i] = (int16_t)((int)wakeBuf[i] * gainQ8 / 256);
      wakePeak = max(wakePeak, abs((int)wakeBuf[i]));
    }
#if WAKE_ENGINE == 2
    bool guard = motionActive.load();
    // Warm the stop model even before motion. Only act on an idle hit during a cycle.
    uint8_t heard = mwwOn ? mwwFeed(wakeBuf, wakeChunk, MWW_WAKE | MWW_STOP) : 0;
    if (!guard) heard &= ~MWW_STOP;
    bool assisted=mwwOn && vote.update(sampleTime,secondary,mwwWakeNear(),heard!=0);
    if (heard & MWW_STOP) {
      stopHeard.store(true);
      wakeHeard = false;
      say("[VOICE] local stop during light sleep\n");
    } else if ((heard & MWW_WAKE) || assisted) {
      if (assisted) say("[WAKE] confirmed weak wake phrase\n");
      wakeHeard = true;
    }
    if (watching && watchAudio && !voiceMuteRequested()) {
      memcpy(watchBuf + watchFill, wakeBuf, wakeChunk * sizeof(int16_t));
      watchFill += wakeChunk;
      if (watchFill == 800) {
        if (!ws.sendBIN((uint8_t*)watchBuf, sizeof watchBuf)) {
          watchLink.sent(false);
          monitorFault();
        }
        watchFill = 0;
      }
    }
#else
    afe->feed(afeData, wakeBuf);
#endif
    wakeFeeds++;
  }
}

// Reads the mic while recOn: the stop word always, the buffer unless a check-in.
// [TH] อ่านไมค์ขณะ recOn: ฟังคำหยุดเสมอ และบันทึกลงบัฟเฟอร์ยกเว้นตอนถามอาการ
static void recTask(void*) {
  int16_t b[160];
  for (;;) {
    if (!recOn) {
      vTaskDelay(pdMS_TO_TICKS(5));
      continue;
    }
    recBusy = true;
    // After a button cue the room rings. Only in that case the
    // first ECHO_TAIL_MS is listened to for "หยุด" but not sent to the AI.
    // [TH] DMA ของไมค์ยังมีเสียงบี๊บคำปลุกค้างอยู่ ช่วง ECHO_TAIL_MS แรกจึงฟังคำหยุดอย่างเดียว ไม่ส่งให้ AI
    size_t skip = recSkipCue ? 16 * ECHO_TAIL_MS : 0;
    while (recOn) {
      if (readMonitorMic(b, 160) != 160) continue;
      stopFeed(b, 160);
      if (skip) {
        skip -= 160;
        continue;
      }
      if (recKeep && recLen + 160 <= REC_SAMPLES) {
        memcpy(recBuf + recLen, b, sizeof b);
        recLen = recLen + 160;
      }
    }
    recBusy = false;
  }
}

static void voiceTask(void*) {
  uint32_t lastConnection = 0;
  bool muted = voiceMuteRequested();
  muteApplied.store(muted);
  for (;;) {
    uint32_t connection = netWifiConnection();
    bool settingsChanged = voiceConfigChanged.exchange(false);
    if (connection != lastConnection || settingsChanged) {
      // Close the old socket before processing a talk button or wake word.
      bool hadSocket = state != State::Idle || standbyUp || standbyTrying;
      if (state != State::Idle) finish(!connection, false, true);
      if (hadSocket) {
        ws.disconnect();
        say("[VOICE] socket reset after connection change\n");
      }
      standbyUp = standbyTrying = false;
      // Let the control channel start first. Explicit calls bypass this delay.
      standbyRetryAt = millis() + (connection ? 2000 : 0);
      lastConnection = connection;
    }
    int c = Serial.available() ? Serial.read() : -1;
    const bool requested = voiceMuteRequested();
    if (muted != requested) {
      if (state != State::Idle) finish(false, true, true);
      if (requested && (standbyUp || standbyTrying)) {
        standbyUp = standbyTrying = false;
        ws.disconnect();
      }
      wakeHeard = false;
      checkinWanted = false;
      watchFill = micFill = 0;
      preroll.reset();
      rumble.reset();
      uplinkEnvelope.reset();
      audioMeterOff();
      muted = requested;
      bootWatch = !muted;
      if (!muted) stopAudio.store(false);
      Preferences prefs;
      if (!prefs.begin("voice", false) || !prefs.putBool("muted", muted))
        say("[VOICE] mute setting not saved for reboot\n");
      prefs.end();
      // Acknowledge only after ending the session and discarding buffered input.
      muteApplied.store(muted);
    }
    if (muted) {
      // No wake, debug recording, check-in, monitor preview or network PCM.
      // Drain I2S so private audio cannot be replayed on unmute.
      checkinWanted = false;
      wakeHeard = false;
      talkPressed();
      int16_t local[160];
      size_t got = readMonitorMic(local, 160);
      if (motionActive.load() && got) stopFeed(local, got, playing());
      vTaskDelay(1);
      continue;
    }
    // Offline, the check-in is dropped: the "AI not available" cue after every
    // session would only be noise.
    // [TH] ถ้าออฟไลน์จะข้ามการถามอาการ เสียงแจ้งว่า AI ไม่พร้อมหลังทุกรอบมีแต่จะรบกวน
    if (checkinWanted && !connection) checkinWanted = false;
    bool woke = wakeHeard && (state == State::Idle || (watching && state == State::Listening));
    if (woke) {
      wakeHeard = false;
      say("[VOICE] wake word heard\n");
    }
    if (c < 0 && state == State::Idle && checkinWanted && !sessionPlayer.busy() && !playing()) {
      checkinWanted = false;
      say("[VOICE] session finished, starting check-in\n");
      audioMeterOff();
      blip();
      start(true);
    } else if (c == 'v' || talkPressed() || woke) {
      audioMeterOff();  // the conversation owns the mic
      if (watching && state == State::Listening) resumeTalk(woke);
      else if (woke) {
        // The command can immediately follow the name. No blocking chirp
        // or echo blanking here. The physical talk button keeps its cue.
        start(false, false, true);
      } else {
        if (state == State::Idle) beep();
        toggle();
      }
    } else if (state == State::Idle && (bootWatch || motionActive.load()) && monitorAvailable && standbyUp && ws.isConnected() &&
               (int32_t)(millis() - watchRetry) >= 0) {
      audioMeterOff();
      start(false, true);
    } else if (state != State::Idle) {
      // other keys wait until the conversation ends
    } else if (c == 'l') {
      voiceLevelNext();
    } else if (c == 'h') {
      help();
    } else if (c == 'w') {
      wifiCheck();
    } else if (c == 'k') {
      wakeStats();
    } else if (c == 'r') {
      recordDump();
    } else if (c == 'R') {
      Serial.setTimeout(300);
      int sec = Serial.parseInt();
      recordLong(sec > 0 ? sec : 60);
    } else if (c == 'e') {
      aecOn = !aecOn;
      say("[VOICE] barge-in (echo canceller) %s\n", aecOn && aec ? "on" : "off");
    } else if (c >= 0) {
      audioKey(c);
    }
    tick();
    if (state == State::Idle) {
      audioTick();
      standbyTick();
    }
#if WAKE_ENGINE == 2
    // How close speech came to the wake word, to tune the cutoff from data.
    // [TH] เสียงพูดเข้าใกล้คำปลุกแค่ไหน ใช้ปรับค่าตัดสินจากข้อมูลจริง
    static uint32_t lastPeakLog = 0;
    if ((state == State::Idle || watching) && millis() - lastPeakLog > 2000) {
      lastPeakLog = millis();
      uint8_t pk = mwwPeak();
      if (pk > 60) say("[WAKE] peak %u/255 (fires above %u)\n", pk, mwwCutoff());
    }
#endif
    wakeFeed();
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
  muteRequested.store(prefs.getBool("muted", false));
  prefs.end();
  uint8_t* storage = (uint8_t*)ps_malloc(PLAY_BUF_BYTES + 1);
  static StaticStreamBuffer_t sb;
  if (!storage) {
    say("[VOICE] no playback RAM, voice unavailable\n");
    return;
  }
  playBuf = xStreamBufferCreateStatic(PLAY_BUF_BYTES + 1, 2, storage, &sb);
  // PSRAM too: the TLS handshake needs a large block of internal RAM.
  // [TH] ใช้ PSRAM เช่นกัน เพราะการเชื่อมต่อ TLS ต้องการหน่วยความจำภายในก้อนใหญ่
  gateRing = (int16_t*)ps_malloc(GATE_PRE * SEND_SAMPLES * 2);
  if (!gateRing) gateRing = (int16_t*)malloc(GATE_PRE * SEND_SAMPLES * 2);
  static StaticStreamBuffer_t refSb;
  uint8_t* refStorage = (uint8_t*)ps_malloc(REF_BUF_BYTES + 1);
  if (refStorage) refBuf = xStreamBufferCreateStatic(REF_BUF_BYTES + 1, 2, refStorage, &refSb);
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
    say("[VOICE] echo canceller ready (barge-in %s, e toggles), %d-sample chunks, heap %lu B free\n",
        aecOn ? "on" : "off", aecChunk, (unsigned long)ESP.getFreeHeap());
  }
  ws.onEvent(onEvent);
  // Pings keep the idle socket alive through the tunnel (it drops quiet
  // connections) and notice a dead one. [TH] ping ให้ซ็อกเก็ตที่ว่างอยู่ไม่ถูกอุโมงค์ตัด และรู้เมื่อมันตาย
  ws.enableHeartbeat(20000, 8000, 2);
  // No long reconnect interval: begin() zeroes the last-failure time, so a 60 s
  // interval blocked every connect in the first minute after boot and for a
  // minute after each conversation. There is no auto-redial anyway, because
  // ws.loop() only runs while a conversation is open.
  // [TH] ไม่ตั้งช่วงรอเชื่อมต่อใหม่ยาว ๆ เพราะ begin() ตั้งเวลาล้มเหลวล่าสุดเป็น 0
  //      ช่วง 60 วินาทีจึงบล็อกการเชื่อมต่อทุกครั้งในนาทีแรกหลังเปิดเครื่อง และหนึ่งนาทีหลังทุกบทสนทนา
  //      และไม่มีการต่อใหม่เองอยู่แล้ว เพราะเรียก ws.loop() เฉพาะตอนมีบทสนทนาเปิดอยู่
  recBuf = (int16_t*)ps_malloc(REC_SAMPLES * 2);
  if (!recBuf) say("[VOICE] no PSRAM for the connect-time recording, talk after the beep\n");
  wakeBegin();
  // Above the voice task, so it keeps reading while the TLS handshake blocks it.
  // [TH] ลำดับสูงกว่างานเสียง จึงอ่านไมค์ต่อได้ระหว่างที่การจับมือ TLS ทำให้งานเสียงค้าง
  xTaskCreatePinnedToCore(recTask, "voiceRec", 8192, nullptr, 2, nullptr, 0);
  xTaskCreatePinnedToCore(playTask, "voicePlay", 4096, nullptr, 5, nullptr, 1);
  // 16 KB: the TLS handshake runs on this stack.
  // [TH] 16 KB เพราะการจับมือ TLS ทำงานบนสแตกนี้
  xTaskCreatePinnedToCore(voiceTask, "voice", 16384, nullptr, 1, nullptr, 0);
  say("[VOICE] server %s:%u%s, device %s, token %s. Talk button GPIO %d or v; h for keys\n",
      cfgHost.c_str(), cfgPort, cfgTls ? " (TLS)" : "", cfgDevice.c_str(), SERVER_TOKEN[0] ? "set" : "none",
      PIN_TALK_BTN);
}
