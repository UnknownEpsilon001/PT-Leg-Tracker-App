#pragma once
#include <stdint.h>
#include <math.h>
#include <string.h>
#ifndef PAIN_FEATURES_ONLY
#include "pain_weights.h"
#endif

// One owner at a time. Mono PCM16 at 16 kHz. No heap, network or wake-word dependency.
class PainDetector {
 public:
  static constexpr int N = 320, Bands = 32, Frames = 18;
  PainDetector() {
    for (int i=0;i<256;++i) sine[i]=sinf(6.2831853f*i/512);
    edge[0]=4;
    for (int i=1;i<=Bands;++i) edge[i]=4+i+(int)(185.f*i*i/(Bands*Bands));
  }
  void reset() {
    used = votes = 0;
    memset(history, 0, sizeof history);
  }
  void spectrum(const int16_t *x, float *out) {
    memset(re,0,sizeof re);
    memset(im,0,sizeof im);
    for (int i=0,j=0; i<N; ++i) {
      re[j]=x[i]*(i<40 ? i/40.f : i>=280 ? (319-i)/40.f : 1.f);
      int bit=256;
      while (j & bit) { j^=bit; bit>>=1; }
      j|=bit;
    }
    for (int half=1; half<512; half*=2) {
      for (int i=0; i<512; i+=2*half) {
        for (int j=i,k=0; j<i+half; ++j,k+=256/half) {
          float c=k<128 ? sine[k+128] : -sine[k-128], s=sine[k];
          int t=j+half;
          float u=c*re[t]+s*im[t],v=c*im[t]-s*re[t];
          re[t]=re[j]-u; im[t]=im[j]-v;
          re[j]+=u; im[j]+=v;
        }
      }
    }
    for (int b=0;b<Bands;++b) {
      float energy=0;
      for (int i=edge[b];i<edge[b+1];++i) energy+=re[i]*re[i]+im[i]*im[i];
      out[b]=logf(1.f+energy/(edge[b+1]-edge[b]));
    }
  }
#ifndef PAIN_FEATURES_ONLY
  bool feed(const int16_t *x, int count) {
    bool hit=false;
    while (count-- > 0) {
      pcm[used++]=*x++;
      if (used<N) continue;
      used=0;
      memmove(history, history+Bands, sizeof(float)*Bands*(Frames-1));
      spectrum(pcm,history+Bands*(Frames-1));
      float score=infer();
      if (score < pain_weights::threshold) votes=0;
      else if (++votes==3) hit=true;
    }
    return hit;
  }
 public:
  friend struct ReplayScores;
  float infer() const {
    using namespace pain_weights;
    float peak=0;
    for (float x: history) if (x>peak) peak=x;
    if (peak<14) return -100;
    float first[8*16];
    for (int t=0;t<8;++t) {
      for (int j=0;j<16;++j) {
        float a=b1[j];
        for (int k=0;k<128;++k) {
          float v=history[64*t+k]-peak+12.f;
          if (v>0) a+=v*w1[j*128+k];
        }
        first[t*16+j]=a>0 ? a : 0;
      }
    }
    float score=outputBias;
    for (int t=0;t<5;++t) {
      for (int j=0;j<24;++j) {
        float a=b2[j];
        for (int k=0;k<64;++k) a+=first[16*t+k]*w2[j*64+k];
        if (a>0) score+=a*output[24*t+j];
      }
    }
    return score;
  }
#endif
 private:
  int edge[Bands+1];
  float sine[256],re[512],im[512],history[Frames*Bands]={};
  int16_t pcm[N];
  int used=0, votes=0;
};
