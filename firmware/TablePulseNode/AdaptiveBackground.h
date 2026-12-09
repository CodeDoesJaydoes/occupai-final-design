#pragma once
#include <stdint.h>

// References change only through explicit empty-scene calibration. Farther
// floor returns never learn a new reference, and stationary foreground is never
// absorbed by a runtime learner. All sixteen zones contribute independently.
class AdaptiveBackground {
 public:
  static constexpr int CHANGE_MM=350;
  uint16_t reference[16]={};
  uint16_t adaptedBits=0,learningBits=0,fixedBits=0xffff;
  bool initialized=false;
  void begin(const uint16_t* base) {
    for(int z=0;z<16;++z)reference[z]=base[z];
    adaptedBits=learningBits=0;fixedBits=0xffff;initialized=true;
  }
  uint16_t foreground(const int16_t* depth,uint16_t valid) const {
    uint16_t bits=0;
    for(int z=0;z<16;++z)
      if((valid&(1u<<z)) && depth[z]>0 && int(reference[z])-depth[z]>CHANGE_MM)
        bits|=1u<<z;
    return bits;
  }
  uint16_t update(const int16_t* depth,uint16_t valid,uint64_t,bool) {
    return foreground(depth,valid);
  }
};
