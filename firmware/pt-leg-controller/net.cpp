// ตัวรับส่งข้อมูลกับเซิร์ฟเวอร์ผ่าน HTTP: ทำงานในงานเบื้องหลังบนคอร์ 0
// ลูปความปลอดภัยบนคอร์ 1 จึงไม่ต้องรอเครือข่ายเลย ฟังก์ชันใน net.h แค่ฝากงานหรืออ่านผลล่าสุด
// Server HTTP client. Every request runs in a background task on core 0, so the
// safety loop on core 1 never waits on the network. The functions in net.h only
// hand work to that task or read its latest results.
//
// Why: the loop used to make these calls itself, each bounded by a 400 ms
// timeout. Over the internet (Tailscale Funnel, https) one request takes longer
// than that, so requests failed, and while they ran the loop stopped feeding the
// CYD: the screen flickered "controller not found" whenever Wi-Fi was up and
// sessions stopped on a false link loss.
// [TH] เหตุผล: เดิมลูปหลักเรียก HTTP เอง เมื่อต่อผ่านอินเทอร์เน็ต (https) คำขอหนึ่งใช้เวลานานเกิน
//      คำขอจึงล้มเหลว และระหว่างรอ ลูปหยุดส่งข้อมูลให้จอ จอจึงกะพริบว่าไม่พบตัวควบคุม และรอบการทำงานหยุดเอง
#include "net.h"
#include "control_poll.h"
#include "config.h"
#include <WiFi.h>
#include <HTTPClient.h>
#include <WiFiClientSecure.h>
#include <esp_heap_caps.h>
#include <mbedtls/platform.h>
#include <ArduinoJson.h>
#include <atomic>
#include <freertos/FreeRTOS.h>
#include <freertos/semphr.h>

#if __has_include("secrets.h")
#include "secrets.h"
#else
#warning "secrets.h missing: copy secrets.example.h; without a token the Cloudflare tunnel answers 401"
#include "secrets.example.h"
#endif
#include "server_ca.h"

// The loop and both network tasks hold this lock only while copying shared state.
static SemaphoreHandle_t lock = nullptr;
static TaskHandle_t task = nullptr, wifiWorker = nullptr;

static String baseUrl;
static String devCode;
static std::atomic<uint32_t> wifiConnection{0};
static std::atomic<uint32_t> serverConnection{0};  // Wi-Fi connection that last got a 2xx
static String wifiSsid, wifiPass;
static bool wifiWanted = false;
static uint32_t wifiConfigVersion = 0;

// Small FIFO of pending events, so a "stopped" queued before its "started" was
// delivered cannot overtake or replace it. On overflow the OLDEST is dropped.
// [TH] คิวเหตุการณ์ขนาดเล็ก เพื่อไม่ให้ "stopped" แซงหรือทับ "started" ที่ยังส่งไม่ถึง
static const int EV_MAX = 4;
struct Ev { String type; uint32_t elapsed; uint16_t reps; String uid; };
static Ev evq[EV_MAX];
static int evHead = 0, evCount = 0;
static uint32_t evNextTryMs = 0;
// Counts every removal from the head, so the task can tell whether the event it
// sent is still the head when the answer comes back.
// [TH] นับทุกครั้งที่เอาเหตุการณ์ออกจากหัวคิว เพื่อให้งานรู้ว่าเหตุการณ์ที่ส่งไปยังเป็นหัวคิวอยู่หรือไม่
static uint32_t evPops = 0;
static const uint32_t EV_RETRY_MS = 3000;

// Latest heartbeat body; a newer one replaces an unsent older one.
// [TH] ข้อมูลสัญญาณชีพล่าสุด อันใหม่ทับอันเก่าที่ยังไม่ได้ส่ง
static String hbBody;

// One SD-card session upload at a time. The loop polls netPostSession() for the
// same uid until the task reports how it went.
// [TH] ส่งรอบการทำงานจากการ์ด SD ทีละรายการ ลูปเรียก netPostSession() ซ้ำด้วย uid เดิมจนกว่างานจะรายงานผล
enum UpState { UP_NONE, UP_PENDING, UP_OK, UP_FAIL };
static UpState upState = UP_NONE;
static String upUid, upBody;

// The command poll result. A command stays until the loop takes it, so a "start"
// cannot be overwritten by the empty answer of the next poll.
// [TH] ผลการดึงคำสั่ง คำสั่งจะค้างไว้จนกว่าลูปจะหยิบไป "start" จึงไม่ถูกคำตอบว่างของรอบถัดไปทับ
static String cmdPending;
static std::atomic<bool> pollReady{false};
static std::atomic<bool> stopPending{false};
bool netStopPending() { return stopPending.load(); }
bool netPollReady() { return pollReady.load(); }
static uint32_t pollConnection = 0;  // Wi-Fi connection that supplied this poll result
// The server repeats a command until the device's event acknowledges it. The id
// tells a repeat from a new command, so a repeated "start" cannot restart a
// session the operator has just stopped on the panel.
// [TH] เซิร์ฟเวอร์ส่งคำสั่งซ้ำจนกว่าอุปกรณ์จะยืนยัน รหัสคำสั่งใช้แยกคำสั่งซ้ำออกจากคำสั่งใหม่
//      start ที่ส่งซ้ำจึงไม่เริ่มรอบที่ผู้ใช้เพิ่งกดหยุดที่หน้าปัดใหม่
static String lastStopId;
static uint32_t resultRequestedAt = 0;
static String lastCmdId;  // net task only — ใช้ในงานเครือข่ายเท่านั้น
static int16_t cmdTarget = -1;
static NetTimings cmdTimings{0, 0, 0, 0, 0};

// The request timeout no longer blocks the safety loop, so it can be long enough
// for https over the internet.
// [TH] เวลารอคำขอไม่ได้บล็อกลูปความปลอดภัยแล้ว จึงตั้งยาวพอสำหรับ https ผ่านอินเทอร์เน็ต
static const uint16_t HTTP_TIMEOUT_MS = 4000;
static const uint32_t POLL_MS = 1000;
// After a request that never reached a server, wait this long before the next.
// [TH] ถ้าคำขอไปไม่ถึงเซิร์ฟเวอร์ ให้รอเท่านี้ก่อนลองใหม่
static const uint32_t NET_QUIET_MS = 5000;

static void take() { xSemaphoreTake(lock, portMAX_DELAY); }
static void give() { xSemaphoreGive(lock); }

uint32_t netWifiConnection() { return wifiConnection.load(); }
bool netWifiUp() { return netWifiConnection() != 0; }
bool netServerUp() {
  uint32_t connection = netWifiConnection();
  return connection != 0 && serverConnection.load() == connection;
}

static std::atomic<uint32_t> controlConnection{0}, controlAt{0};
bool netControlUp() {
  if (!netServerUp() || controlConnection.load() != netWifiConnection()) return false;
  return ControlPoll::fresh(millis(), controlAt.load());
}

bool netHasServer() {
  if (!lock) return false;
  take();
  bool has = baseUrl.length() > 0;
  give();
  return has;
}

// The device code is typed by hand and may hold any character, so it is encoded
// before it goes into a query string.
// [TH] รหัสอุปกรณ์พิมพ์เองจึงอาจมีอักขระใดก็ได้ ต้องเข้ารหัสก่อนใส่ใน query string
String netUrlEncode(const String& s) {
  static const char* HEXDIG = "0123456789ABCDEF";
  String out;
  for (size_t i = 0; i < s.length(); i++) {
    char c = s[i];
    if (isalnum((unsigned char)c) || c == '-' || c == '_' || c == '.' || c == '~') {
      out += c;
    } else {
      out += '%';
      out += HEXDIG[(c >> 4) & 0x0F];
      out += HEXDIG[c & 0x0F];
    }
  }
  return out;
}

// --- net task (core 0) -------------------------------------------------------

// One connection, kept open and reused between requests. A fresh https
// connection per request cost 2.1 to 3.0 s each (measured 2026-11-13 over
// Tailscale Funnel), almost all of it the TLS handshake, so a start took two of
// them to reach the motor and two more to show as running in the app.
// [TH] ใช้การเชื่อมต่อเดียวซ้ำระหว่างคำขอ เดิมเปิด https ใหม่ทุกครั้งใช้ 2.1 ถึง 3.0 วินาที
//      แทบทั้งหมดคือการจับมือ TLS คำสั่งเริ่มจึงถึงมอเตอร์ช้า
static WiFiClientSecure tlsClient;  // net task only — ใช้ในงานเครือข่ายเท่านั้น
static WiFiClient plainClient;
static HTTPClient http;

static void beginRequest(const String& url) {
  http.setReuse(true);
  http.setConnectTimeout(HTTP_TIMEOUT_MS);
  http.setTimeout(HTTP_TIMEOUT_MS);
  if (url.startsWith("https://")) {
    // The certificate is checked against server_ca.h, so the token below only
    // ever reaches the real server, never someone in the middle of the Wi-Fi.
    // [TH] ตรวจใบรับรองกับ server_ca.h โทเคนด้านล่างจึงถึงเซิร์ฟเวอร์จริงเท่านั้น ไม่ใช่คนดักกลางทาง
    tlsClient.setHandshakeTimeout(8);
    tlsClient.setCACert(SERVER_ROOT_CA);
    http.begin(tlsClient, url);
    // The token goes only to the project's own tunnel host. The server URL is
    // typed on the CYD, and any other https site with a valid certificate would
    // otherwise receive it. The "/" after the host stops look-alikes such as
    // medflex.dpdns.org.example.com. Never sent over plain http either.
    // [TH] ส่งโทเคนให้เฉพาะโฮสต์ทันเนลของโครงการ URL เซิร์ฟเวอร์พิมพ์บนจอ CYD
    //      เว็บ https อื่นที่ใบรับรองถูกต้องจะได้โทเคนไปถ้าไม่ตรวจ "/" หลังโฮสต์กันชื่อเลียนแบบ และไม่ส่งผ่าน http
    if (SERVER_TOKEN[0] && url.startsWith(DEFAULT_SERVER_URL "/"))
      http.addHeader("Authorization", "Bearer " SERVER_TOKEN);
  } else {
    http.begin(plainClient, url);
  }
}

// Keeps the connection only after a clean, fully read answer. Anything else
// closes it, so leftover bytes can never be read as the next reply.
// [TH] เก็บการเชื่อมต่อไว้เฉพาะเมื่อได้คำตอบครบและเรียบร้อย กรณีอื่นปิดทิ้ง เศษข้อมูลจะได้ไม่ถูกอ่านเป็นคำตอบถัดไป
static void endRequest(bool keep) {
  if (!keep) http.setReuse(false);
  http.end();
}

static int httpPost(const String& url, const String& body) {
  beginRequest(url);
  http.addHeader("Content-Type", "application/json");
  int code = http.POST(body);
  endRequest(code >= 200 && code < 300);
  return code;
}

static int httpPollCommand(const String& url, uint32_t connection) {
  const uint32_t requested = millis();
  beginRequest(url);
  int code = http.GET();
  bool keep = false;
  if (code == 200) {
    // Read as a bounded, filtered stream: serverUrl can point at any web page,
    // and pulling a large page into a String every second fragments the heap.
    // [TH] อ่านแบบจำกัดขนาดและกรองเฉพาะฟิลด์ที่ใช้ เพราะ URL อาจชี้ไปหน้าเว็บอะไรก็ได้
    int len = http.getSize();
    if (len > 2048) {
      Serial.printf("net: command body %d bytes, ignored\n", len);
    } else {
      JsonDocument filter;
      filter["command"] = true;
      filter["commandId"] = true;
      filter["targetReps"] = true;
      filter["timings"] = true;
      JsonDocument doc;
      if (deserializeJson(doc, http.getStream(), DeserializationOption::Filter(filter)) ==
          DeserializationError::Ok) {
        JsonVariantConst action = doc["command"];
        String cmd = action | "";
        bool start = cmd == "start" || cmd == "voice_start";
        if (action.isUnbound() || (!action.isNull() && !start && cmd != "stop")) {
          endRequest(false);
          return -1;
        }
        keep = len >= 0;
        String id = doc["commandId"] | "";
        JsonVariantConst target = doc["targetReps"];
        bool validTarget = target.isNull() || (target.is<uint16_t>() && target.as<uint16_t>() <= 99);
        JsonVariantConst t = doc["timings"];
        NetTimings timings{t["liftSec"] | (uint16_t)0, t["lowerSec"] | (uint16_t)0,
                           t["holdSec"] | (uint16_t)0, t["restSec"] | (uint16_t)0,
                           t["maxTravelSec"] | (uint16_t)0};
        take();
        if (netWifiConnection() != connection) {
          give();
          endRequest(false);
          return code;
        }
        if (pollConnection != connection && cmdPending != "stop") {
          cmdPending = "";
          cmdTarget = -1;
        }
        bool timely = ControlPoll::fresh(millis(), requested);
        bool duplicate = id.length() && id == (start ? lastCmdId : lastStopId);
        if (start && id.length()) lastCmdId = id;
        if (cmd == "stop" && id.length()) lastStopId = id;
        static bool firstAnswer = true;
        bool skippedStart = start && !ControlPoll::allowStart(
            firstAnswer, duplicate, id.length() != 0, cmdPending == "stop", timely, validTarget);
        // Consume a delayed START id, but never renew the connection watchdog with it.
        if (timely) {
          controlAt.store(requested);
          controlConnection.store(connection);
          pollConnection = connection;
          firstAnswer = false;
        }
        if (cmd == "stop") {
          if (!duplicate || cmdPending.length()) cmdPending = "stop";
          cmdTarget = -1;
        } else if (timely && cmdPending != "stop" && !skippedStart) {
          resultRequestedAt = requested;
          cmdPending = cmd;
          cmdTarget = validTarget && !target.isNull() ? target.as<int16_t>() : -1;
        }
        if (timely && !skippedStart) cmdTimings = timings;
        stopPending.store(cmdPending == "stop");
        pollReady.store(true);
        give();
        if (skippedStart && !duplicate) Serial.println("net: skipped stale or invalid start");
      }
    }
  }
  endRequest(keep);
  return code;
}

static void wifiTask(void*) {
  // Radio changes can start while an old HTTPS request is still unwinding.
  WiFi.persistent(false);
  String ssid, pass;
  uint32_t appliedWifiVersion = 0, lastWifiAttempt = 0, connectionSequence = 0;
  bool wifiWasUp = false, retryRadioStop = false;
  uint32_t retryMs = 15000, fastRetryMs = 1000;
  for (;;) {
    vTaskDelay(pdMS_TO_TICKS(20));
    uint32_t now = millis();
    take();
    bool wifiChanged = appliedWifiVersion != wifiConfigVersion;
    if (wifiChanged) {
      appliedWifiVersion = wifiConfigVersion;
      ssid = wifiWanted ? wifiSsid : String();
      pass = wifiWanted ? wifiPass : String();
    }
    give();

    bool wifiUp = !wifiChanged && !retryRadioStop && ssid.length() &&
                  WiFi.status() == WL_CONNECTED &&
                  (netWifiConnection() != 0 || WiFi.SSID() == ssid);
    take();
    bool profileCurrent = appliedWifiVersion == wifiConfigVersion;
    wifiUp = wifiUp && profileCurrent;
    if (!wifiUp) wifiConnection.store(0);
    else if (!netWifiConnection()) {
      if (++connectionSequence == 0) ++connectionSequence;
      wifiConnection.store(connectionSequence);
    }
    give();
    if (!profileCurrent) continue;
    if (wifiUp != wifiWasUp) {
      wifiWasUp = wifiUp;
      Serial.printf("[WIFI] %s\n", wifiUp ? "connected" : "disconnected");
    }
    if (wifiChanged || wifiUp) fastRetryMs = 1000;
    if (wifiUp) lastWifiAttempt = now;
    // A dropped association gets a short grace period for auto-reconnect.
    if (wifiUp) retryMs = 2000;
    bool retry = retryRadioStop || (ssid.length() && !wifiUp);
    if (wifiChanged || (retry && now - lastWifiAttempt >= retryMs)) {
      // Drop an in-progress association before installing the new profile. A
      // retry applies these credentials again even if the previous begin failed.
      retryRadioStop = WiFi.getMode() != WIFI_OFF && !WiFi.mode(WIFI_OFF);
      bool failed = retryRadioStop;
      if (retryRadioStop) {
        Serial.println("[WIFI] could not stop station, will retry");
      } else if (ssid.length()) {
        Serial.println("[WIFI] starting station");
        failed = WiFi.begin(ssid.c_str(), pass.c_str()) == WL_CONNECT_FAILED;
        // Keep the station responsive for bidirectional voice and control.
        if (!failed) WiFi.setSleep(false);
        if (failed)
          Serial.println("[WIFI] could not start station, will retry");
      } else {
        Serial.println("[WIFI] radio off");
      }
      // Allow a pending connection its full DHCP window. Only definite
      // immediate failures should restart sooner.
      retryMs = failed ? fastRetryMs : 15000;
      if (failed) fastRetryMs = fastRetryMs < 8000 ? fastRetryMs * 2 : 15000;
      lastWifiAttempt = millis();
    }
  }
}

static void netTask(void*) {
  uint32_t lastPoll = 0, quietUntil = 0, lastConnection = 0;
  bool lastWasBeat = false, clockStarted = false;
  for (;;) {
    vTaskDelay(pdMS_TO_TICKS(20));
    uint32_t now = millis();
    uint32_t connection = netWifiConnection();
    if (connection != lastConnection) {
      lastConnection = connection;
      tlsClient.stop();
      plainClient.stop();
      lastPoll = now - POLL_MS;
      quietUntil = now;
    }
    if (!connection || (int32_t)(now - quietUntil) < 0) continue;
    if (!clockStarted) {
      // Arduino 3.3.11 clears lwIP DNS on the first hostname lookup after
      // acquiring IPv4. Do that before SNTP can queue a DNS callback.
      IPAddress ntp;
      Network.hostByName("pool.ntp.org", ntp);
      if (connection != netWifiConnection()) continue;
      configTime(0, 0, "pool.ntp.org", "time.google.com");
      clockStarted = true;
      now = millis();
    }
    // Retire an expired deadline before signed comparisons wrap after 24.9 days.
    quietUntil = now;

    // Pick ONE job, copying what it needs under the lock: events first (they
    // carry session start/stop), then the session upload. The command poll and the
    // heartbeat take turns when both are due: when each request takes about a
    // second, a poll that always won left no turn for heartbeats, and the server
    // marked a working device offline.
    // [TH] เลือกงานเดียว และคัดลอกข้อมูลที่ต้องใช้ใต้ล็อก ลำดับ: เหตุการณ์ การส่งรอบ
    //      ส่วนดึงคำสั่งกับสัญญาณชีพผลัดกันเมื่อถึงเวลาทั้งคู่ ถ้าดึงคำสั่งได้ก่อนเสมอ สัญญาณชีพจะไม่ได้ส่งเลย
    enum Job { NONE, EVENT, UPLOAD, POLL, BEAT } job = NONE;
    String url, body;
    uint32_t sentPops = 0;
    take();
    if (baseUrl.length()) {
      if (evCount && (int32_t)(now - evNextTryMs) >= 0) {
        const Ev& e = evq[evHead];
        JsonDocument d;
        d["type"] = e.type;
        d["elapsedSec"] = e.elapsed;
        d["reps"] = e.reps;
        d["deviceId"] = devCode;
        if (e.uid.length()) d["sessionUid"] = e.uid;
        serializeJson(d, body);
        url = baseUrl + "/api/device/event";
        sentPops = evPops;
        job = EVENT;
      } else if (upState == UP_PENDING) {
        url = baseUrl + "/api/device/session";
        body = upBody;
        job = UPLOAD;
      } else if (now - lastPoll >= POLL_MS && !(hbBody.length() && !evCount && !lastWasBeat)) {
        url = baseUrl + "/api/device/command";
        if (devCode.length()) url += "?deviceId=" + netUrlEncode(devCode);
        job = POLL;
      } else if (hbBody.length() && !evCount) {
        // Never while an event waits for its retry: a heartbeat sent in that gap
        // reached the server before the older event, and the event then set the
        // session clock back (app showed 3, 2, 1, 3...).
        // [TH] ห้ามส่งระหว่างที่เหตุการณ์รอส่งซ้ำ ไม่อย่างนั้นสัญญาณชีพจะถึงก่อนเหตุการณ์ที่เก่ากว่า แล้วเวลาย้อนกลับ
        url = baseUrl + "/api/device/heartbeat";
        body = hbBody;
        hbBody = "";
        job = BEAT;
      }
    }
    bool hasUrl = baseUrl.length() > 0;
    give();
    if (!hasUrl) serverConnection.store(0);
    if (job == NONE || netWifiConnection() != connection) continue;

    if (job == POLL) lastPoll = now;
    lastWasBeat = job == BEAT;
    uint32_t t0 = millis();
    int code = job == POLL ? httpPollCommand(url, connection) : httpPost(url, body);
    // A kept-open connection the server closed in the meantime fails on first use
    // (uvicorn drops idle keep-alive after 5 s). One retry on a fresh connection
    // keeps that from costing the 5 s quiet period below. Every request here is
    // safe to repeat: the server dedups events and uploads by uid.
    // [TH] การเชื่อมต่อที่เซิร์ฟเวอร์ปิดไประหว่างนั้นจะล้มเหลวครั้งแรกที่ใช้ จึงลองใหม่หนึ่งครั้งด้วยการเชื่อมต่อใหม่
    //      ไม่ต้องเสียช่วงพัก 5 วินาที คำขอทุกชนิดส่งซ้ำได้ปลอดภัยเพราะเซิร์ฟเวอร์ตัดรายการซ้ำด้วย uid
    if (code < 0 && netWifiConnection() == connection)
      code = job == POLL ? httpPollCommand(url, connection) : httpPost(url, body);
    bool ok = code >= 200 && code < 300;
    // Slow or failed requests only: each one delays commands reaching the motor.
    // [TH] พิมพ์เฉพาะคำขอที่ช้าหรือล้มเหลว เพราะทุกคำขอที่ช้าทำให้คำสั่งถึงมอเตอร์ช้าลง
    uint32_t took = millis() - t0;
    if (!ok || took > 1500 || serverConnection.load() != connection) {
      static const char* const names[] = {"none", "event", "upload", "poll", "beat"};
      Serial.printf("[NET] %s -> %d in %lu ms\n", names[job], code, (unsigned long)took);
    }
    if (code < 0 && url.startsWith("https://")) {
      char detail[96] = {};
      int error = tlsClient.lastError(detail, sizeof detail);
      Serial.printf("[NET] tls=%d %s heap=%u largest=%u epoch=%lu RSSI=%d\n", error,
                    error < -1 ? detail : "", ESP.getFreeHeap(),
                    heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT),
                    (unsigned long)time(nullptr), WiFi.RSSI());
    }
    serverConnection.store(ok ? connection : 0);
    // Any HTTP status means a server answered; only a failed connect waits.
    // [TH] ได้สถานะ HTTP ใดก็ตามแปลว่ามีเซิร์ฟเวอร์ตอบ รอเฉพาะกรณีเชื่อมต่อไม่ได้
    if (code < 0) quietUntil = millis() + NET_QUIET_MS;

    take();
    if (job == EVENT) {
      // A 4xx is the server refusing this event for good (malformed, unknown).
      // Retrying it forever would hold every later event, and the heartbeats
      // that wait behind events, so it is dropped like a delivered one.
      // [TH] 4xx คือเซิร์ฟเวอร์ปฏิเสธเหตุการณ์นี้ถาวร ถ้าส่งซ้ำไม่จบ เหตุการณ์ถัดไปและสัญญาณชีพจะค้างหมด จึงทิ้งไป
      bool refused = code >= 400 && code < 500;
      if (refused) Serial.printf("net: event refused by server (%d), dropped\n", code);
      ok = ok || refused;
      if (ok && evCount && evPops == sentPops) {
        evHead = (evHead + 1) % EV_MAX;
        evCount--;
        evPops++;
        evNextTryMs = millis();
      } else if (ok) {
        evNextTryMs = millis();  // dropped while in flight; the new head goes next
      } else {
        evNextTryMs = millis() + (netWifiConnection() == connection ? EV_RETRY_MS : 0);
      }
    } else if (job == UPLOAD && upState == UP_PENDING && (ok || netWifiConnection() == connection)) {
      upState = ok ? UP_OK : UP_FAIL;
    }
    give();
  }
}

// --- loop-side API (core 1) ---------------------------------------------------

// The stock S3 core allocates both 16 KiB TLS records from internal memory.
// With two secure sockets open the second handshake can fail with -0x7f00.
// Move only large allocations to byte-addressable PSRAM. The allocator is
// installed once, before either network task starts, never during reconnect.
#if defined(MBEDTLS_PLATFORM_MEMORY) && !defined(MBEDTLS_PLATFORM_CALLOC_MACRO)
static void* tlsCalloc(size_t count, size_t size) {
  if (!count || !size || size > SIZE_MAX / count) return nullptr;
  if (count * size >= 16384) {
    void* p = heap_caps_calloc(count, size, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (p) return p;
  }
  return heap_caps_calloc(count, size, MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
}
#endif

void netBegin(const DeviceSettings& s) {
  static StaticSemaphore_t lockStorage;
  if (!lock) {
    lock = xSemaphoreCreateMutexStatic(&lockStorage);
#if defined(MBEDTLS_PLATFORM_MEMORY) && !defined(MBEDTLS_PLATFORM_CALLOC_MACRO)
    if (psramFound() && mbedtls_platform_set_calloc_free(tlsCalloc, heap_caps_free) == 0)
      Serial.println("[NET] TLS large buffers prefer PSRAM");
#endif
  }
  String url = s.serverUrl;
  // "http://pc:8000/" + "/api/..." made "//api", which the server answered 404.
  // [TH] ตัด / ท้าย URL ทิ้ง ไม่อย่างนั้นจะได้ "//api" ซึ่งเซิร์ฟเวอร์ตอบ 404
  while (url.endsWith("/")) url.remove(url.length() - 1);
  take();
  // Invalidate old poll results even if the new server uses the same AP.
  if (baseUrl != url || devCode != s.deviceCode) {
    wifiConnection.store(0);
    if (cmdPending != "stop") cmdPending = "";
    cmdTarget = -1;
    cmdTimings = {};
    pollReady.store(cmdPending == "stop");
  }
  baseUrl = url;
  devCode = s.deviceCode;
  bool wantWifi = s.wifiSsid.length() > 0;
  if (wifiWanted != wantWifi || wifiSsid != s.wifiSsid || wifiPass != s.wifiPass) {
    wifiWanted = wantWifi;
    wifiSsid = s.wifiSsid;
    wifiPass = s.wifiPass;
    ++wifiConfigVersion;
    wifiConnection.store(0);
  }
  give();
  if (!wifiWorker && xTaskCreatePinnedToCore(wifiTask, "wifi", 6144, nullptr, 1, &wifiWorker, 0) != pdPASS)
    Serial.println("[WIFI] radio task could not start");
  if (!task && xTaskCreatePinnedToCore(netTask, "net", 12288, nullptr, 1, &task, 0) != pdPASS)
    Serial.println("[NET] HTTP task could not start");
}

String netPollCommand(int16_t* targetOut, NetTimings* timingsOut) {
  if (targetOut) *targetOut = -1;
  if (timingsOut) *timingsOut = NetTimings{0, 0, 0, 0, 0};
  if (!lock) return "";
  take();
  // Each poll result is handed over once, like the command: a cached target
  // returned on every call would undo an edit made on the CYD each second.
  // [TH] ผลการดึงแต่ละครั้งส่งให้ลูปครั้งเดียวเหมือนคำสั่ง ถ้าคืนค่าเก่าซ้ำทุกครั้ง จะทับค่าที่แก้บนจอทุกวินาที
  stopPending.store(false);
  pollReady.store(false);
  bool current = pollConnection != 0 && pollConnection == netWifiConnection() &&
                 ControlPoll::fresh(millis(), resultRequestedAt);
  String cmd = current || cmdPending == "stop" ? cmdPending : String();
  cmdPending = "";
  if (current && targetOut) *targetOut = cmdTarget;
  if (current && timingsOut) *timingsOut = cmdTimings;
  cmdTarget = -1;
  cmdTimings = NetTimings{0, 0, 0, 0, 0};
  give();
  return cmd;
}

void netQueueEvent(const char* type, uint32_t elapsedSec, uint16_t reps, const String& uid) {
  if (!lock) return;
  take();
  if (evCount == EV_MAX) {  // full: drop the oldest so the newest is never lost
    evHead = (evHead + 1) % EV_MAX;
    evCount--;
    evPops++;
  }
  if (!evCount) evNextTryMs = millis();
  int tail = (evHead + evCount) % EV_MAX;
  evq[tail] = {String(type), elapsedSec, reps, uid};
  evCount++;
  // An unsent heartbeat describes the state before this event. Sent after it, an
  // old "idle" told the server a session had ended right after it started.
  // [TH] สัญญาณชีพที่ยังไม่ได้ส่งเป็นสถานะก่อนเหตุการณ์นี้ ถ้าส่งตามหลัง "idle" เก่าจะทำให้เซิร์ฟเวอร์ปิดรอบที่เพิ่งเริ่ม
  hbBody = "";
  give();
}

void netHeartbeat(const char* state, uint32_t elapsedSec, uint16_t reps, uint16_t target,
                  const char* startBlock) {
  if (!lock) return;
  JsonDocument d;
  d["state"] = state;
  d["elapsedSec"] = elapsedSec;
  d["reps"] = reps;
  d["target"] = target;
  d["startBlock"] = startBlock;
  take();
  d["deviceId"] = devCode;
  hbBody = "";  // replace an unsent one, never append to it — แทนที่อันที่ยังไม่ได้ส่ง ไม่ต่อท้าย
  serializeJson(d, hbBody);
  give();
}

bool netPostSession(const String& uid, const String& whenLocal, const String& patientCode,
                    uint32_t durationSec, uint16_t reps, bool fault) {
  if (!lock) return false;
  take();
  if (upUid == uid && upState == UP_OK) {
    upState = UP_NONE;
    give();
    return true;
  }
  if (upUid == uid && upState == UP_PENDING) {
    give();
    return false;
  }
  JsonDocument d;
  d["uid"] = uid;
  if (whenLocal.length() && whenLocal != "?") d["endedAt"] = whenLocal;
  else d["endedAt"] = nullptr;  // the device did not know the time — อุปกรณ์ไม่ทราบเวลา
  d["durationSec"] = durationSec;
  d["reps"] = reps;
  d["fault"] = fault;
  if (patientCode.length() && patientCode != "-") d["patientCode"] = patientCode;
  d["deviceId"] = devCode;
  upBody = "";
  serializeJson(d, upBody);
  upUid = uid;
  upState = UP_PENDING;
  give();
  return false;
}

// With no server configured the radio has one job, setting the clock, and once
// that is done it is switched off.
// [TH] ถ้าไม่ได้ตั้งเซิร์ฟเวอร์ไว้ วิทยุมีงานเดียวคือตั้งนาฬิกา ตั้งเสร็จแล้วก็ปิด
void netRadioOff() {
  if (!lock) return;
  take();
  if (wifiWanted) {
    wifiWanted = false;
    ++wifiConfigVersion;
    wifiConnection.store(0);
  }
  give();
}
