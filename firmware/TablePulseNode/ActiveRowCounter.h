#pragma once
#include "DirectionFSM.h"
#include "ObservedRowCrossing.h"
#include "CountingLayout.h"

// One continuous row-v2 producer. The legacy FSM is diagnostic only; its
// prior origin still freezes background learning as in the tested1.11 pipeline.
// Recording has no role in tracking, event selection or background learning.
class ActiveRowCounter {
 public:
  DirectionFSM legacy;
  ObservedRowCrossing row;
  uint32_t entries=0, exits=0;
  // Passive evidence only: two consecutive valid bottom observations linked
  // to current row-2 foreground. Never fed into either FSM or quality guards.
  uint16_t supportBits=0, lastCommittedSupportBits=0;
  uint32_t corroboratedCrossings=0;
 private:
  uint8_t supportStreak[4]={};
  uint16_t passageSupport=0;
  uint64_t supportTime=0;
 public:
  struct Decision { int direction; uint64_t started, ended; int legacyDirection; };
  bool backgroundTracking() const {
    return legacy.trace().origin || row.backgroundTracking();
  }
  void resetTracking() {
    legacy.reset();
    passageSupport=supportBits=0;supportTime=0;
    for(auto &n:supportStreak)n=0;
    auto rejected=row.rejected;
    row=ObservedRowCrossing();
    row.rejected=rejected;
  }
  Decision update(uint16_t foreground, uint16_t valid, uint64_t now, bool enabled) {
    if(!enabled) {resetTracking();return {0,0,now,0};}
    const uint16_t core=foreground & 0x0fff;
    const uint16_t coreValid=valid & 0x0fff;
    const auto mask=ObservedRowCrossing::count(core)<2 ? 0 : ObservedRowCrossing::mask(core);
    int previous=0;
    if(!countingViewValid(ObservedRowCrossing::count(coreValid),12)) {
      legacy.reset();
    passageSupport=supportBits=0;supportTime=0;
    for(auto &n:supportStreak)n=0;legacy.lastReason="invalid_view_reset";
    } else previous=legacy.update(mask,now);
    const auto before=row.lifecycleState();
    const int direction=row.update(core,coreValid,now);
    supportBits=0;
    const bool contiguous=supportTime && now>supportTime && now-supportTime<=ObservedRowCrossing::MAX_FRAME_GAP_MS;
    supportTime=now;
    for(int c=0;c<4;++c) {
      const uint16_t bit=uint16_t(1u<<(12+c));
      uint16_t linked=uint16_t(1u<<(8+c));
      if(c)linked|=uint16_t(1u<<(7+c));
      if(c<3)linked|=uint16_t(1u<<(9+c));
      if((foreground & valid & bit) && (core & linked)) {
        supportStreak[c]=contiguous ? uint8_t(supportStreak[c]<2 ? supportStreak[c]+1 : 2) : 1;
        if(supportStreak[c]>=2)supportBits|=bit;
      } else supportStreak[c]=0;
    }
    if(before==ObservedRowCrossing::ARMED && row.lifecycleState()==ObservedRowCrossing::ORIGIN)passageSupport=0;
    if(row.backgroundTracking())passageSupport|=supportBits;
    if(direction) {
      lastCommittedSupportBits=passageSupport;
      if(passageSupport)++corroboratedCrossings;
    }
    if(row.lifecycleState()==ObservedRowCrossing::ARMED || row.lifecycleState()==ObservedRowCrossing::BLOCKED || row.lifecycleState()==ObservedRowCrossing::WAIT_CLEAR)passageSupport=0;
    if(direction>0) ++entries;
    if(direction<0) ++exits;
    return {direction,direction ? row.committedStarted : 0,now,previous};
  }
};
