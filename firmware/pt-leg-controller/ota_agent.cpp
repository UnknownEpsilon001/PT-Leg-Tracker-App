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
static String ssid, password;
static const esp_partition_t* staged = nullptr;
static uint32_t candidate = 0;
static uint8_t chunk[2048];

bool trial() { return trying.load(); }
bool probing() { return working.load(); }
bool locked() { return hold || trial(); }
bool blockStart() {
  if (recentHold && millis() - heldAt >= 31000) recentHold = false;
  return locked() || recentHold;
}

static void receive(uint8_t flags, uint32_t version) {
  if (!version || flags > 127 || ((flags & GrantS3) && (flags & GrantCYD))) return;
  uint32_t now = millis();
  if (!seen || now - peerAt >= PeerMs || !(flags & Healthy) || !(flags & 64)) {
    proof.stable.armed = false;
    quiet.armed = false;
  }
  if (!(flags & Ready) || (flags & Trial)) quiet.armed = false;
  peer = flags;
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
  esp_ota_img_states_t state;
  if (esp_ota_get_state_partition(esp_ota_get_running_partition(), &state) == ESP_OK &&
      state == ESP_OTA_IMG_PENDING_VERIFY) {
    trying.store(true);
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
  return !cancelled.load() && granted.load() && leaseFresh(millis(), permission.load());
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
  return http.GET() == 200 && http.getSize() == int(size);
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
  uint32_t left = read32(header+9);
  WiFiClientSecure tls;
  HTTPClient http;
  if (!get(http, tls, String(base) + name, left) || !allowed()) return false;
  esp_ota_handle_t handle;
  if (esp_ota_begin(slot, OTA_WITH_SEQUENTIAL_WRITES, &handle) != ESP_OK) return false;
  mbedtls_sha256_context hash;
  mbedtls_sha256_init(&hash);
  bool ok = !mbedtls_sha256_starts(&hash, 0);
  auto& stream = http.getStream();
  while (ok && left && allowed()) {
    size_t n = left < sizeof chunk ? left : sizeof chunk;
    ok = readBlock(stream, chunk, n, true) && allowed() &&
         !mbedtls_sha256_update(&hash, chunk, n) && esp_ota_write(handle, chunk, n) == ESP_OK;
    if (ok) left -= n;
    delay(1);
  }
  uint8_t digest[32];
  ok = ok && !left && allowed() && !mbedtls_sha256_finish(&hash, digest) &&
       !memcmp(header+13, digest, sizeof digest);
  mbedtls_sha256_free(&hash);
  if (!ok) { esp_ota_abort(handle); return false; }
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
  if (!accepts(header, Prefix, role, floor, slot->size) || !validSignature(header) ||
      cancelled.load()) return;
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
  working.store(false);
  vTaskDelete(nullptr);
}

// Only loop() can select a new boot slot. The worker never changes boot data.
void tick(Link& link, const DeviceSettings& settings, bool idle, bool healthy) {
  uint32_t now = millis();
  if (seen && now - peerAt >= PeerMs) { seen = false; peer = 0; }
  bool paired = seen && (peer & Healthy);
  if (trial()) {
    Decision decision = proof.check(bootAt, now, healthy && paired && (peer & 64));
    if (decision == Decision::Confirm) {
      if (esp_ota_mark_app_valid_cancel_rollback() != ESP_OK) rollback();
      trying.store(false);
      Serial.println("[OTA] trial confirmed");
    } else if (decision == Decision::Revert) rollback();
  }
  if (powerDelay && now - bootAt >= BrownoutMs) powerDelay = false;
  bool ready = healthy && idle && !trial() && !powerDelay;
  bool eligible = ready && paired && (peer & Ready) && !(peer & Trial);
  bool mature = quiet.reached(eligible, now, IdleMs);
  uint8_t grant = leader ? permit.update(now, mature, wanted.load(), peer & Want)
                         : (peer & (GrantS3 | GrantCYD));
  if (!eligible) grant = 0;
  // A controller waits for the screen to echo its maintenance lock.
  if (granted.load() && !leaseFresh(now, permission.load())) cancelled.store(true);
  if (grant == own && wanted.load() && mature && (!leader || (peer & GrantS3))) {
    permission.store(now);
    granted.store(true);
  } else {
    if (granted.exchange(false)) cancelled.store(true);
  }
  if (!eligible && working.load()) cancelled.store(true);
  if (!working.load() && wanted.load()) {
    if (staged && allowed() && locked()) {
      uint32_t stored;
      if (remember(candidate, stored) && canCommit(candidate, stored, locked(), allowed()) &&
          esp_ota_set_boot_partition(staged) == ESP_OK) ESP.restart();
    }
    staged = nullptr;
    wanted.store(false);
    granted.store(false);
  }
  // Keep the controller inhibited while its peer reboots. Drop commands
  // from before maintenance, including any remote START still inside its TTL.
  bool active = trial() || grant || (peer & Trial) || (working.load() && wanted.load() && hold);
  if (active) { heldAt = now; recentHold = true; }
  hold = active || (hold && now - heldAt < 5000);
  if (now - lastTx >= 500) {
    lastTx = now;
    link.sendOta((healthy ? Healthy : 0) | (seen ? 64 : 0) | (ready ? Ready : 0) |
                 (trial() ? Trial : 0) | (wanted.load() ? Want : 0) | grant, OTA_BUILD);
  }
  if (!mature || hold || working.load() || !OTA_ACCESS[0] ||
      (checked && now - lastCheck < 900000) ||
      (settings.serverUrl != origin && settings.serverUrl != String(origin) + "/")) return;
  if (leader ? WiFi.status() != WL_CONNECTED : settings.wifiSsid.isEmpty()) return;
  checked = true;
  lastCheck = now;
  if (!leader) { ssid = settings.wifiSsid; password = settings.wifiPass; }
  cancelled.store(false);
  working.store(true);
  if (xTaskCreate(worker, "ota", 12288, nullptr, 1, nullptr) != pdPASS) working.store(false);
}
}
