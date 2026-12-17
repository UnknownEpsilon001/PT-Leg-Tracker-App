#pragma once
#include <stdint.h>
#include <string.h>

// Residual speaker cancellation on the offline pain branch only.
// The ESP AEC remains responsible for the main audio path.
class PainEcho {
 public:
  static constexpr int Block=160, Delay=2560;
  // playTask publishes after volume scaling, independently of the AEC FIFO.
  void append(const int16_t* ref, int count) {
    if (count<=0) return;
    if (count>Delay+Block) {
      ref+=count-(Delay+Block);
      count=Delay+Block;
    }
    memmove(history,history+count,(Delay+Block-count)*sizeof(int16_t));
    memcpy(history+Delay+Block-count,ref,count*sizeof(int16_t));
  }
  void filterBlock(int16_t* mic) {
    if (removeEcho(mic)) removeEcho(mic);
  }
  void reset() { memset(history,0,sizeof history); }
  void process(int16_t* mic, const int16_t* ref, int n) {
    while (n>0) {
      int count=n<Block?n:Block;
      append(ref,count);
      if (count==Block) filterBlock(mic);
      n-=count; mic+=count; ref+=count;
    }
  }
 private:
  int16_t history[Delay+Block]={};
  bool removeEcho(int16_t* x) {
    float energy=1;
    for(int i=0;i<Block;i++) energy+=(float)x[i]*x[i];
    if (energy<Block*25.f) return false;
    int best=0;
    float maxScore=0;
    // Estimate delay at reduced resolution, then verify with all samples.
    for(int offset=0;offset<=Delay;offset+=2) {
      float dot=0,power=1;
      for(int i=0;i<Block;i+=5) {
        float r=history[offset+i];
        dot+=x[i]*r; power+=r*r;
      }
      float score=dot*dot/power;
      if (score>maxScore) { best=offset; maxScore=score; }
    }
    float gain=0;
    int peak=0;
    maxScore=.32f*energy;
    for(int offset=best-4;offset<=best+4;offset++) {
      if (offset<0 || offset>Delay) continue;
      float dot=0,power=1;
      for(int i=0;i<Block;i++) {
        float r=history[offset+i];
        dot+=x[i]*r; power+=r*r;
      }
      float score=dot*dot/power;
      if (score>maxScore && power>Block*100.f) {
        peak=offset; gain=dot/power; maxScore=score;
      }
    }
    if (gain==0) return false;
    for(int i=0;i<Block;i++) {
      float y=x[i]-gain*history[peak+i];
      x[i]=(int16_t)(y>32767?32767:y<-32768?-32768:y);
    }
    return maxScore>.63f*energy;
  }
};
