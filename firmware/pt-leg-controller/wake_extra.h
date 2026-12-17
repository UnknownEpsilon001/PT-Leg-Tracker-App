#pragma once
#include "pain_detector.h"
#include "wake_extra_weights.h"

// Slow path for the longer Thai wake phrase. Three 20 ms spectra form
// each step. Only the FFT scratch space is shared with the pain model.
class WakeExtra {
 public:
  static constexpr int Bands=32, Frames=18, N=320;
  void reset() {
    used=votes=phase=0;
    memset(history,0,sizeof history);
  }
  bool feed(PainDetector& frontend, const int16_t *x, int count) {
    bool hit=false;
    while (count-- > 0) {
      pcm[used++]=*x++;
      if (used<N) continue;
      used=0;
      float v[Bands];
      frontend.spectrum(pcm,v);
      for(int k=0;k<Bands;k++) pooled[k]=(phase?pooled[k]:0)+expf(v[k]);
      if (++phase<3) continue;
      phase=0;
      memmove(history, history+Bands, sizeof(float)*Bands*(Frames-1));
      for(int k=0;k<Bands;k++) history[Bands*(Frames-1)+k]=logf(pooled[k]/3);
      float score=infer();
      if (score < wake_extra_weights::threshold) votes=0;
      else if (++votes==2) hit=true;
    }
    return hit;
  }
 private:
  float infer() const {
    using namespace wake_extra_weights;
    float peak=0;
    for (float x: history) if (x>peak) peak=x;
    if (peak<14) return -100;
    float avg[Bands]={};
    for(int i=0;i<Frames*Bands;++i) avg[i%Bands]+=fmaxf(history[i],peak-13.f)/Frames;
    float first[8*32];
    for (int t=0;t<8;++t) {
      for (int j=0;j<32;++j) {
        float a=b1[j];
        for (int k=0;k<128;++k) {
          float v=fmaxf(history[64*t+k],peak-13.f)-avg[k%Bands];
          a+=(v<-7?-7:v>7?7:v)*w1[j*128+k];
        }
        first[t*32+j]=a>0 ? a : 0;
      }
    }
    float score=outputBias;
    for (int t=0;t<5;++t) {
      for (int j=0;j<24;++j) {
        float a=b2[j];
        for (int k=0;k<128;++k) a+=first[32*t+k]*w2[j*128+k];
        if (a>0) score+=a*output[24*t+j];
      }
    }
    return score;
  }
  float history[Frames*Bands]={},pooled[Bands]={};
  int16_t pcm[N];
  int used=0,votes=0,phase=0;
};
