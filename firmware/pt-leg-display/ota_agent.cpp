#include "ota_agent.h"
#include "ota_policy.h"
#include "ota_key.h"
#include "server_ca.h"
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>
#include <nvs.h>
#include <esp_image_format.h>
#include <esp_system.h>
#include <esp_ota_ops.h>
#include <esp_timer.h>
#include <mbedtls/pk.h>
#include <mbedtls/sha256.h>
#include <atomic>
#if __has_include("ota_access.h")
#include "ota_access.h"
#else
#define OTA_ACCESS ""
#endif
#if !CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE || !CONFIG_ESP_BROWNOUT_DET
#error OTA requires bootloader rollback and brownout detection
#endif

// Arduino otherwise confirms a new image before setup() starts.
extern "C" bool verifyRollbackLater() { return true; }

namespace DeviceOta {
using namespace OtaPolicy;
#define STR1(x) #x
#define STR(x) STR1(x)
#if CONFIG_IDF_TARGET_ESP32S3
#define OTA_ROLE "controller"
static constexpr bool leader = true;
#else
#define OTA_ROLE "display"
static constexpr bool leader = false;
#endif
static constexpr uint8_t role = leader ? 1 : 2;
static constexpr uint8_t own = leader ? GrantS3 : GrantCYD;
static const char origin[] = "https://medflex.dpdns.org";
static const char base[] = "https://medflex.dpdns.org/api/firmware/" OTA_ROLE "/";
static const char marker[] = "MedFlex-OTA-v1/" OTA_ROLE "/" STR(OTA_BUILD);
static std::atomic<bool> trying{false}, working{false}, wanted{false}, cancelled{false};
static std::atomic<uint32_t> permission{0};
static std::atomic<bool> granted{false};
static uint8_t peer = 0;
static uint32_t peerAt = 0, lastTx = 0, lastCheck = 0, heldAt = 0, bootAt = 0;
static bool seen = false, checked = false, hold = false, recentHold = false;
static bool powerDelay = false;
static Delay quiet;
static BootProof proof;
static Permit permit;
static CommitBarrier barrier;
static String ssid, password;
static const esp_partition_t* staged = nullptr;
static uint32_t candidate = 0;
static uint8_t chunk[2048];
static Report remote;
static std::atomic<uint8_t> stage{Standby}, percent{0};
static std::atomic<uint32_t> nextBuild{0};
static bool autoOn = false, page = false, rolledBack = false;
static uint8_t idleWait = 255;
static uint32_t localRequest = 0, wireRequest = 0, requestedAt = 0, job = 0;

Report status(bool controller) {
  if (controller != leader) return seen ? remote : Report{};
  Report r;
  r.version = OTA_BUILD;
  r.stage = stage.load();
  r.next = nextBuild.load();
  r.percent = percent.load();
  r.rollback = rolledBack;
  r.wait = idleWait;
  r.automatic = !leader && autoOn && !page;
  r.request = wireRequest;
  return r;
}

bool automatic() { return autoOn; }
bool setAutomatic(bool enabled) {
  if (leader || locked() || working.load() || wireRequest || localRequest ||
      remote.request || inProgress(remote)) return false;
  nvs_handle_t h;
  if (nvs_open("mf-ota", NVS_READWRITE, &h) != ESP_OK) return false;
  bool saved = nvs_set_u8(h, "auto", enabled) == ESP_OK && nvs_commit(h) == ESP_OK;
  nvs_close(h);
  if (saved) autoOn = enabled;
  return saved;
}
void showPage(bool open) {
  page = open;
  if (!open && !leader) wireRequest = localRequest = 0;
}
bool requestUpdate(bool controller, bool scan) {
  if (leader || !page || !seen || !leaseFresh(millis(), peerAt) || locked() ||
      working.load() || localRequest || !mayTap(remote, status(false))) return false;
  Report r = status(controller);
  uint32_t action = scan ? Scan : r.next;
  if (!manualAllowed(action, r, idleWait != 255 && remote.wait != 255,
                     !idleWait && !remote.wait)) return false;
  requestedAt = millis();
  if (controller || scan) wireRequest = action;
  if (!controller || scan) localRequest = action;
  return true;
}

bool trial() { return trying.load(); }
bool probing() { return working.load(); }
bool locked() { return hold || trial(); }
bool blockStart() {
  if (recentHold && millis() - heldAt >= 31000) recentHold = false;
  return locked() || recentHold;
}

static void receive(uint8_t flags, const Report& info) {
  if (!info.version || flags > 127 || ((flags & GrantS3) && (flags & GrantCYD))) return;
  uint32_t now = millis();
  bool interrupted = !seen || !leaseFresh(now, peerAt) || !mutual(flags) ||
                     remote.version != info.version;
  if (interrupted) {
    proof.stable.armed = false;
    quiet.armed = false;
  }
  if (!(flags & Ready) || (flags & Trial)) quiet.armed = false;
  // An unsafe frame followed by a recovered one in the same UART drain
  // must still invalidate the worker and any staged image.
  if (granted.load() && (interrupted || !(flags & Ready) || (flags & Trial) ||
                         !(flags & own))) cancelled.store(true);
  peer = flags;
  remote = info;
  if (!leader && wireRequest && info.request == wireRequest) wireRequest = 0;
  peerAt = now;
  seen = true;
}

static void rollback() {
  Serial.println("[OTA] trial failed");
  esp_ota_mark_app_invalid_rollback_and_reboot();
  ESP.restart();
}

// Missing on first provisioning is normal. A failed read is never version zero.
static bool readAttempt(uint32_t& value) {
  nvs_handle_t h;
  value = 0;
  esp_err_t err = nvs_open("mf-ota", NVS_READONLY, &h);
  if (err == ESP_ERR_NVS_NOT_FOUND) return true;
  if (err != ESP_OK) return false;
  err = nvs_get_u32(h, "attempt", &value);
  nvs_close(h);
  return err == ESP_OK || err == ESP_ERR_NVS_NOT_FOUND;
}

static bool allowed();
static bool remember(uint32_t version, uint32_t& verified) {
  uint32_t previous;
  if (!readAttempt(previous) || previous >= version || !allowed()) return false;
  nvs_handle_t h;
  if (nvs_open("mf-ota", NVS_READWRITE, &h) != ESP_OK) return false;
  bool ok = nvs_set_u32(h, "attempt", version) == ESP_OK && nvs_commit(h) == ESP_OK;
  nvs_close(h);
  return ok && readAttempt(verified);
}

void begin(Link& link) {
  link.onOta = receive;
  Serial.println(marker);
  bootAt = millis();
  // Discard pre-reset remote commands, including a reset before NVS was written.
  recentHold = true;
  heldAt = bootAt;
  powerDelay = esp_reset_reason() == ESP_RST_BROWNOUT;
  if (!leader) {
    nvs_handle_t h;
    esp_err_t err = nvs_open("mf-ota", NVS_READONLY, &h);
    uint8_t value = 1;
    if (err == ESP_OK) {
      err = nvs_get_u8(h, "auto", &value);
      nvs_close(h);
    }
    autoOn = err == ESP_ERR_NVS_NOT_FOUND || (err == ESP_OK && value == 1);
  }
  uint32_t previous;
  if (readAttempt(previous) && previous > OTA_BUILD) {
    rolledBack = esp_ota_get_last_invalid_partition() != nullptr;
    stage.store(Blocked);
  }
  esp_ota_img_states_t state;
  if (esp_ota_get_state_partition(esp_ota_get_running_partition(), &state) == ESP_OK &&
      state == ESP_OTA_IMG_PENDING_VERIFY) {
    trying.store(true);
    stage.store(Testing);
    uint32_t expected;
    if (!readAttempt(expected) || expected != OTA_BUILD) rollback();
    esp_timer_create_args_t timer = {};
    timer.callback = [](void*) { if (trying.load()) ESP.restart(); };
    timer.name = "ota-trial";
    esp_timer_handle_t handle;
    if (esp_timer_create(&timer, &handle) != ESP_OK ||
        esp_timer_start_once(handle, 90000000ULL) != ESP_OK) rollback();
  }
}

static bool allowed() {
  const uint32_t grantedAt = permission.load();
  return !cancelled.load() && granted.load() && leaseFresh(millis(), grantedAt);
}

static bool get(HTTPClient& http, WiFiClientSecure& tls, const String& url, uint32_t size) {
  tls.setCACert(SERVER_ROOT_CA);
  tls.setHandshakeTimeout(8);
  http.setConnectTimeout(5000);
  http.setTimeout(5000);
  http.setReuse(false);
  http.setFollowRedirects(HTTPC_DISABLE_FOLLOW_REDIRECTS);
  if (!http.begin(tls, url)) return false;
  http.addHeader("Authorization", "Bearer " OTA_ACCESS);
  http.addHeader("Accept-Encoding", "identity");
  int code = http.GET();
  if (size == Prefix && code == 204) stage.store(NoRelease);
  return code == 200 && http.getSize() == int(size);
}

static bool validSignature(const uint8_t* header) {
  uint8_t hash[32];
  mbedtls_pk_context key;
  mbedtls_pk_init(&key);
  bool ok = !mbedtls_sha256(header, Signed, hash, 0) &&
      !mbedtls_pk_parse_public_key(&key, (const uint8_t*)OTA_KEY, sizeof(OTA_KEY)) &&
      !mbedtls_pk_verify(&key, MBEDTLS_MD_SHA256, hash, sizeof hash,
                         header + Signed + 1, header[Signed]);
  mbedtls_pk_free(&key);
  return ok;
}

// A per-byte Stream timeout can otherwise be kept alive by a stalled transfer.
static bool readBlock(NetworkClient& stream, uint8_t* dst, size_t n, bool flashing) {
  uint32_t started = millis();
  while (n) {
    if (cancelled.load() || (flashing && !allowed()) || millis() - started >= 5000) return false;
    int count = stream.available();
    if (count <= 0) {
      if (!stream.connected()) return false;
      delay(5);
      continue;
    }
    int got = stream.read(dst, n < size_t(count) ? n : size_t(count));
    if (got <= 0) return false;
    dst += got;
    n -= got;
  }
  return true;
}

static bool install(const esp_partition_t* slot, const uint8_t* header) {
  char name[65];
  for (int i = 0; i < 32; ++i) snprintf(name + 2*i, 3, "%02x", header[13+i]);
  const uint32_t total = read32(header+9);
  stage.store(Downloading);
  WiFiClientSecure tls;
  HTTPClient http;
  if (!get(http, tls, String(base) + name, total) || !allowed()) return false;
  esp_ota_handle_t handle;
  if (esp_ota_begin(slot, OTA_WITH_SEQUENTIAL_WRITES, &handle) != ESP_OK) return false;
  mbedtls_sha256_context hash;
  mbedtls_sha256_init(&hash);
  bool ok = !mbedtls_sha256_starts(&hash, 0);
  auto& stream = http.getStream();
  ok = ok && transfer(total, chunk, sizeof chunk,
    [&stream](uint8_t* data, size_t n) { return readBlock(stream, data, n, true); },
    [&hash, handle](uint8_t* data, size_t n) {
      return !mbedtls_sha256_update(&hash, data, n) && allowed() &&
             esp_ota_write(handle, data, n) == ESP_OK;
    }, allowed, [](uint8_t pct) { percent.store(pct); delay(1); });
  uint8_t digest[32];
  ok = ok && allowed() && !mbedtls_sha256_finish(&hash, digest) &&
       !memcmp(header+13, digest, sizeof digest);
  mbedtls_sha256_free(&hash);
  if (!ok) { esp_ota_abort(handle); return false; }
  stage.store(Verifying);
  if (esp_ota_end(handle) != ESP_OK || !allowed()) return false;
  // Check what was persisted, including the final partial block.
  mbedtls_sha256_init(&hash);
  ok = !mbedtls_sha256_starts(&hash, 0) &&
       readBack(read32(header+9), chunk, sizeof chunk,
         [slot](uint32_t offset, uint8_t* out, size_t n) {
           return allowed() && esp_partition_read(slot, offset, out, n) == ESP_OK;
         },
         [&hash](const uint8_t* data, size_t n) {
           return mbedtls_sha256_update(&hash, data, n) == 0;
         }) &&
       !mbedtls_sha256_finish(&hash, digest) && !memcmp(header+13, digest, sizeof digest);
  mbedtls_sha256_free(&hash);
  return ok && allowed();
}

static void check() {
  const auto* slot = esp_ota_get_next_update_partition(nullptr);
  const auto* current = esp_ota_get_running_partition();
  if (!slot || !current || slot->address == current->address ||
      esp_ota_get_boot_partition() != current) return;
  uint8_t header[Prefix];
  {
    WiFiClientSecure tls;
    HTTPClient http;
    if (!get(http, tls, String(base) + "manifest", Prefix) ||
        !readBlock(http.getStream(), header, Prefix, false)) return;
  }
  uint32_t floor;
  if (!readAttempt(floor)) return;
  if (floor < OTA_BUILD) floor = OTA_BUILD;
  if (!accepts(header, Prefix, role, 0, slot->size) || !validSignature(header) ||
      cancelled.load()) return;
  uint32_t version = read32(header+5);
  if (version <= floor) {
    stage.store(version > OTA_BUILD ? Blocked : Current);
    return;
  }
  nextBuild.store(version);
  if (!shouldInstall(job == 0, job, version)) {
    stage.store(Available);
    return;
  }
  stage.store(Waiting);
  wanted.store(true);
  uint32_t start = millis();
  while (!allowed() && !cancelled.load() && millis() - start < 12000) delay(25);
  // Never sacrifice the alternate slot if the running fallback is damaged.
  esp_partition_pos_t pos = {current->address, current->size};
  esp_image_metadata_t metadata = {};
  if (allowed() && esp_image_verify(ESP_IMAGE_VERIFY, &pos, &metadata) == ESP_OK &&
      allowed() && install(slot, header)) {
    candidate = read32(header+5);
    staged = slot;
  }
}

static void worker(void*) {
  if (!leader) {
    WiFi.persistent(false);
    WiFi.mode(WIFI_STA);
    WiFi.setAutoReconnect(false);
    WiFi.begin(ssid.c_str(), password.c_str());
    uint32_t start = millis();
    while (!cancelled.load() && WiFi.status() != WL_CONNECTED && millis()-start < 15000) delay(100);
  }
  if (!cancelled.load() && WiFi.status() == WL_CONNECTED) check();
  if (!leader) WiFi.mode(WIFI_OFF);
  if (!staged && stage.load() != NoRelease && stage.load() != Current &&
      stage.load() != Available && stage.load() != Blocked) stage.store(Failed);
  working.store(false);
  vTaskDelete(nullptr);
}

// Only loop() can select a new boot slot. The worker never changes boot data.
void tick(Link& link, const DeviceSettings& settings, bool idle, bool healthy) {
  uint32_t now = millis();
  if (seen && now - peerAt >= PeerMs) {
    seen = false; peer = 0; remote = Report{};
    wireRequest = localRequest = 0;
  }
  bool paired = seen && (peer & Healthy);
  if (trial()) {
    Decision decision = proof.check(bootAt, now, healthy && paired && (peer & 64));
    if (decision == Decision::Confirm) {
      if (esp_ota_mark_app_valid_cancel_rollback() != ESP_OK) rollback();
      trying.store(false);
      stage.store(Confirmed);
      Serial.println("[OTA] trial confirmed");
    } else if (decision == Decision::Revert) rollback();
  }
  if (powerDelay && now - bootAt >= BrownoutMs) powerDelay = false;
  bool ready = healthy && idle && !trial() && !powerDelay &&
               (!leader || WiFi.status() == WL_CONNECTED) &&
               (leader || remote.version >= 3 || (autoOn && !page));
  bool eligible = ready && paired && mutual(peer) && (peer & Ready) && !(peer & Trial);
  bool mature = quiet.reached(eligible, now, IdleMs);
  idleWait = !eligible ? 255 : mature ? 0 : (IdleMs - (now - quiet.since) + 999)/1000;
  bool autoAllowed = leader ? remote.automatic : autoOn && !page;
  if (leader) {
    if (!remote.request) wireRequest = 0;
    else if (!wireRequest) {
      wireRequest = remote.request;
      if (!working.load() && !hold && !autoAllowed) localRequest = wireRequest;
    }
  } else if (now - requestedAt >= 5000) {
    wireRequest = localRequest = 0;
  }
  if ((working.load() || wanted.load()) && !job && !autoAllowed) cancelled.store(true);
  uint8_t grant = leader ? permit.update(now, mature, wanted.load(), peer & Want)
                         : (peer & (GrantS3 | GrantCYD));
  if (!eligible) grant = 0;
  // A controller waits for the screen to echo its maintenance lock.
  if (granted.load() && !leaseFresh(now, permission.load())) cancelled.store(true);
  if (grant == own && wanted.load() && mature && (!leader || (peer & GrantS3))) {
    permission.store(peerAt);
    granted.store(true);
  } else {
    if (granted.exchange(false)) cancelled.store(true);
  }
  if (!eligible && working.load()) cancelled.store(true);
  if (!working.load() && wanted.load()) {
    bool valid = staged && allowed() && locked();
    if (valid && barrier.ready(now, peerAt)) {
      uint32_t stored;
      if (remember(candidate, stored) && canCommit(candidate, stored, locked(), allowed()) &&
          esp_ota_set_boot_partition(staged) == ESP_OK) {
        stage.store(Restarting);
        ESP.restart();
      }
      valid = false;
    }
    if (!valid) {
      barrier.pending = false;
      stage.store(Failed);
      percent.store(0);
      staged = nullptr;
      wanted.store(false);
      granted.store(false);
    }
  }
  // Keep the controller inhibited while its peer reboots. Drop commands
  // from before maintenance, including any remote START still inside its TTL.
  bool active = trial() || grant || (peer & Trial) || (working.load() && wanted.load() && hold);
  if (active) { heldAt = now; recentHold = true; }
  hold = active || (hold && now - heldAt < 5000);
  if (now - lastTx >= 500) {
    lastTx = now;
    link.sendOta((healthy ? Healthy : 0) | (seen ? 64 : 0) | (ready ? Ready : 0) |
                 (trial() ? Trial : 0) | (wanted.load() ? Want : 0) | grant, status(leader));
  }
  uint32_t requested = localRequest;
  localRequest = 0;
  if (hold || working.load() || wanted.load()) return;
  if (requested) {
    if (!manualAllowed(requested, status(leader), eligible, mature)) return;
  } else if (!autoAllowed || !mature || (checked && now - lastCheck < 900000)) return;
  checked = true; lastCheck = now;
  if (!OTA_ACCESS[0] || (settings.serverUrl != origin && settings.serverUrl != String(origin) + "/") ||
      (leader ? WiFi.status() != WL_CONNECTED : settings.wifiSsid.isEmpty())) {
    stage.store(Failed);
    return;
  }
  job = requested;
  stage.store(Checking);
  percent.store(0);
  nextBuild.store(0);
  if (!leader) { ssid = settings.wifiSsid; password = settings.wifiPass; }
  cancelled.store(false);
  working.store(true);
  if (xTaskCreate(worker, "ota", 12288, nullptr, 1, nullptr) != pdPASS) {
    stage.store(Failed);
    working.store(false);
  }
}
}
