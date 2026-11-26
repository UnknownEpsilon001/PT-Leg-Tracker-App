// Copy to voice_config.h (gitignored) and fill in. The ESP32 cannot join
// Tailscale, so SERVER_HOST is the server PC's LAN address, plain ws://.
// [TH] คัดลอกเป็น voice_config.h แล้วกรอกค่า ESP32 ต่อ Tailscale ไม่ได้ จึงใช้ที่อยู่ LAN ของเครื่องเซิร์ฟเวอร์
#pragma once

#define WIFI_SSID "your-wifi"
#define WIFI_PASS "your-password"
#define SERVER_HOST "192.168.1.10"
#define SERVER_PORT 8000
#define DEVICE_ID "default"
