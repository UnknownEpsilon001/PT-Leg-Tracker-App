#pragma once
// microWakeWord on the S3: the TFLite audio frontend turns 16 kHz mic samples
// into 40-band features every 10 ms, and streaming TFLite models score them.
// One frontend feeds up to two models: the wake word (wake_model.h) and the
// stop word (stop_model.h), each made by wakeword/make_model_header.py, so a new
// word is a new header. The caller says which model listens to which audio.
// [TH] microWakeWord บน S3: frontend แปลงเสียง 16 kHz เป็นฟีเจอร์ 40 ย่านทุก 10 ms แล้วโมเดล TFLite แบบสตรีมให้คะแนน
//      frontend ตัวเดียวป้อนได้สองโมเดล คือคำปลุก (wake_model.h) และคำหยุด (stop_model.h)
//      ทั้งคู่สร้างด้วย wakeword/make_model_header.py ผู้เรียกเลือกว่าโมเดลไหนฟังเสียงชุดไหน
#include <stddef.h>
#include <stdint.h>

#define MWW_WAKE 1
#define MWW_STOP 2

bool mwwBegin();                                          // false if the wake model cannot load
uint8_t mwwFeed(const int16_t* s, size_t n, uint8_t which);  // bits of the models (in `which`) that fired
void mwwResetWake();
void mwwReset();                                          // forget the audio so far (after a conversation)
const char* mwwName();
uint8_t mwwPeak();                                        // highest probability (of 255) since the last call
uint8_t mwwCutoff();                                      // detection threshold (of 255)

bool mwwStopLoaded();                                     // stop_model.h present and loaded
const char* mwwStopName();
uint8_t mwwStopPeak();
uint8_t mwwStopCutoff();

bool mwwWakeNear();  // recent rolling score, used only with a second classifier
