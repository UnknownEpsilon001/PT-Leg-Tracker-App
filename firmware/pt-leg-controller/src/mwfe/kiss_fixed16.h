// kissfft built as 16-bit fixed point for the microfrontend. ESP-SR links its
// own float kissfft with the same function names, so these are renamed.
// [TH] kissfft แบบจุดตรึง 16 บิตสำหรับ microfrontend ESP-SR มี kissfft แบบทศนิยมชื่อฟังก์ชันเดียวกัน จึงเปลี่ยนชื่อไว้
#ifndef KISS_FIXED16_H_
#define KISS_FIXED16_H_
#define FIXED_POINT 16
#define kiss_fft_alloc kf16_fft_alloc
#define kiss_fft kf16_fft
#define kiss_fft_stride kf16_fft_stride
#define kiss_fft_cleanup kf16_fft_cleanup
#define kiss_fft_next_fast_size kf16_fft_next_fast_size
#define kiss_fftr_alloc kf16_fftr_alloc
#define kiss_fftr kf16_fftr
#define kiss_fftri kf16_fftri
#include "kiss_fft.h"
#include "kiss_fftr.h"
#endif
