// Mic and speaker for the voice assistant: INMP441 in, MAX98357 out, both on
// I2S. Cue WAVs come from the LittleFS data partition (tools/load-s3-cues.ps1).
// [TH] ไมค์และลำโพงของผู้ช่วยเสียง: INMP441 รับเข้า MAX98357 ส่งออก ทั้งคู่ใช้ I2S
//      ไฟล์เสียงแจ้ง WAV อยู่ในพาร์ทิชัน LittleFS (โหลดด้วย tools/load-s3-cues.ps1)
#pragma once
#include <Arduino.h>

void audioBegin();  // I2S ports + LittleFS; prints what failed — เริ่ม I2S และ LittleFS
void say(const char *fmt, ...);  // printf to the serial monitor — พิมพ์ออกพอร์ตอนุกรม

void ampRate(uint32_t rate);
bool ampClaimCue(uint32_t rate);
void ampReleaseCue();
size_t ampWrite(int16_t *samples, size_t n);  // scales by the volume in place
void playWav(const char *path);
void beep();      // short rising beep: "the AI is ready, talk now"
void beepDown();  // falling beep: "the conversation closed"
void blip();      // one low note: "heard you, connecting"

size_t micRead(int16_t *out, size_t n);       // amplified, no noise suppression
size_t micReadRaw(int16_t *out, size_t n);    // as captured, no gain: the echo canceller's input
void micApplyGain(int16_t *s, size_t n);      // micGain plus the clipping stats
size_t micReadClean(int16_t *out, size_t n);  // whole 10 ms frames, noise-suppressed, amplified
void micClean(int16_t *s, size_t n);           // micReadClean's processing on samples already read (whole frames)
void micStatsCount(bool on);  // off: reads are left out of the clipping stats
void micStatsReset();
void micStatsReport(const char *what);

// Bench keys from the serial monitor while no conversation is open:
// g gain, n noise suppression, m mic meter, t tone, i info. True if c was one.
// [TH] ปุ่มทดสอบจากพอร์ตอนุกรมตอนไม่มีบทสนทนา คืน true ถ้า c เป็นหนึ่งในนั้น
bool audioKey(int c);
void audioTick();      // runs the mic meter when it is on — วัดระดับไมค์เมื่อเปิดอยู่
void audioMeterOff();  // a conversation takes the mic — บทสนทนาใช้ไมค์
