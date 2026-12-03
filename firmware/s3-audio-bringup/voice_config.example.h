// Copy to voice_config.h (gitignored) and fill in.
// Default: the Cloudflare tunnel over wss:// on 443, which needs SERVER_TOKEN
// (API_TOKEN from the server's server\.env). For the LAN instead: SERVER_HOST =
// the server PC's IP, SERVER_PORT 8000, SERVER_TLS 0, and the token can stay empty.
// [TH] คัดลอกเป็น voice_config.h (git ไม่เก็บ) แล้วกรอกค่า
//      ค่าตั้งต้นคือทันเนล Cloudflare แบบ wss:// พอร์ต 443 ต้องมี SERVER_TOKEN (API_TOKEN ใน server\.env)
//      ถ้าใช้ LAN: SERVER_HOST = IP เครื่องเซิร์ฟเวอร์ SERVER_PORT 8000 SERVER_TLS 0 โทเคนเว้นว่างได้
#pragma once

#define WIFI_SSID "your-wifi"
#define WIFI_PASS "your-password"
#define SERVER_HOST "medflex.dpdns.org"
#define SERVER_PORT 443
#define SERVER_TLS 1
#define SERVER_TOKEN ""
#define DEVICE_ID "default"
