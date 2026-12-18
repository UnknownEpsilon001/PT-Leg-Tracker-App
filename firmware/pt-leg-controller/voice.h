// Voice assistant: one conversation per talk-button press (or the v key), over
// the server's /api/voice WebSocket. Message format: server/app/voice.py.
// It runs in its own task on core 0, so a conversation never stalls loop().
// [TH] ผู้ช่วยเสียง: กดปุ่มพูด (หรือปุ่ม v) หนึ่งครั้งต่อหนึ่งบทสนทนา ผ่าน WebSocket /api/voice ของเซิร์ฟเวอร์
//      ทำงานเป็นงานแยกบนคอร์ 0 บทสนทนาจึงไม่ทำให้ loop() ค้าง
#pragma once
#include "settings.h"
#include "link.h"

void voiceBegin(const DeviceSettings& s);      // once, at boot — เรียกครั้งเดียวตอนเปิดเครื่อง
void voiceConfigure(const DeviceSettings& s);  // server URL or device code changed — เมื่อค่าตั้งค่าเปลี่ยน
// True once after the board heard its own stop word ("หยุด") during a conversation or
// while connecting; loop() then asks the session to stop (the leg comes down first).
// [TH] เป็นจริงหนึ่งครั้งหลังบอร์ดได้ยินคำหยุดของตัวเอง ขณะคุยหรือขณะเชื่อมต่อ loop() จะสั่งหยุดรอบ (ขาลงก่อน)
bool voiceTakeStop();
void voiceSetRunning(bool running);
void voiceSetMuted(bool muted);
int8_t voiceMuteStatus();
bool voiceMuteRequested();
#include "voice_caption.h"
LinkVoice voiceStatus();
bool voiceTakeCaption(VoiceCaption& out);
// A session that did reps just ended: the assistant asks about pain next.
// [TH] รอบที่มีการทำซ้ำเพิ่งจบ ผู้ช่วยจะถามเรื่องความปวดต่อ
#include "session_cue.h"
void voiceSessionCue(SessionCue cue);
void voiceSessionEnded();
