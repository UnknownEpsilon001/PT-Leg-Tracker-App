// Copy to secrets.h (gitignored) and fill in. The repo and its release .bin
// files are public, so the token only ever lives in that local file.
// SERVER_TOKEN is API_TOKEN from the server's server\.env. It is sent only to an
// https:// server (the Cloudflare tunnel); a LAN http:// server needs none.
// [TH] คัดลอกเป็น secrets.h (git ไม่เก็บ) แล้วกรอกค่า repo และไฟล์ .bin ที่ปล่อยเป็นสาธารณะ
//      โทเคนจึงอยู่เฉพาะในไฟล์นั้นบนเครื่อง SERVER_TOKEN คือ API_TOKEN ใน server\.env ของเครื่องเซิร์ฟเวอร์
//      ส่งไปเฉพาะเซิร์ฟเวอร์ https:// (ทันเนล Cloudflare) เซิร์ฟเวอร์ LAN แบบ http:// ไม่ต้องใช้
#pragma once

#define SERVER_TOKEN ""

// Optional: Wi-Fi for a bench board with no CYD attached. Keep these empty for
// release builds; the CYD or the app overwrite them once they save settings.
// [TH] ไม่บังคับ: WiFi สำหรับบอร์ดทดสอบที่ไม่ได้ต่อจอ CYD รุ่นที่ปล่อยให้เว้นว่าง
#define DEFAULT_WIFI_SSID ""
#define DEFAULT_WIFI_PASS ""
