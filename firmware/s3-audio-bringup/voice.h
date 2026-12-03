// Voice assistant client for the S3: one conversation per button press, over
// the server's /api/voice WebSocket. Message format: server/app/voice.py.
// [TH] ไคลเอนต์ผู้ช่วยเสียงบน S3: กดปุ่มหนึ่งครั้งต่อหนึ่งบทสนทนา ผ่าน WebSocket /api/voice ของเซิร์ฟเวอร์
#pragma once
#include <Arduino.h>

void voiceBegin();       // once, after the I2S ports are up
void voiceToggle();      // button press: start a conversation, or end the open one
void voiceTick();        // every loop()
bool voiceActive();
void voiceLevelNext();   // step the silence-timer threshold, saved in flash
void voiceStartCheckin();  // open an after-session check-in conversation
bool voiceCheckinDue();    // true once, right after a session with reps has ended

// Provided by the sketch.
// [TH] ฟังก์ชันที่สเก็ตช์หลักเตรียมไว้ให้
size_t micRead(int16_t *out, size_t n);       // amplified, no noise suppression
size_t micReadClean(int16_t *out, size_t n);  // whole 10 ms frames, noise-suppressed, amplified
void micStatsCount(bool on);  // off: reads are left out of the clipping stats
void micStatsReset();
void micStatsReport(const char *what);
void ampRate(uint32_t rate);
void ampWrite(int16_t *samples, size_t n);
void playWav(const String &path);
void say(const char *fmt, ...);
