#pragma once
#include <stdint.h>
#include "BottomBackgroundProfile.h"

// Supplementary door-side cells. A nearer empty surface is the conservative
// reference: switching back to a farther table/floor return cannot activate it.
class BottomSupport {
 public:
  bool initialized=false;
  uint16_t reference[4]={};
  void begin(const uint16_t* calibration) {
    for(int z=0;z<4;++z) reference[z]=calibration[z+12]<BottomBackgroundProfile::nearest[z]
        ? calibration[z+12] : BottomBackgroundProfile::nearest[z];
    initialized=true;reset();
  }
  void reset() {for(int z=0;z<4;++z) streak[z]=0;haveTime=false;}
  uint16_t update(const int16_t* depth,uint16_t valid,uint64_t now,bool enabled) {
    if(!enabled || !initialized){reset();return 0;}
    if(haveTime && (now<=lastTime || now-lastTime>500))reset();
    haveTime=true;lastTime=now;
    uint16_t result=0;
    for(int z=0;z<4;++z) {
      bool nearer=(valid&(1u<<(z+12))) && depth[z+12]>0 && int(reference[z])-depth[z+12]>350;
      if(!nearer)streak[z]=0;else if(streak[z]<2)++streak[z];
      if(streak[z]>=2)result|=1u<<(z+12);
    }
    return result;
  }
 private:
  uint8_t streak[4]={};
  bool haveTime=false;
  uint64_t lastTime=0;
};
