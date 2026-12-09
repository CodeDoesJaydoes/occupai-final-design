#pragma once
#include <stdint.h>
#include <string.h>
#include "ObservedRowCrossing.h"

// Observational supervisor: does not supply foreground, reset tracking, change
// background learning, or emit events. Timing is an alert policy, not validation
// of counts or identification of an interference source.
class QualityMonitor {
 public:
  static constexpr uint64_t LOSS_MS=500, RECOVER_MS=1000;
  const char *state="recovering", *gapReason="boot_unobserved";
  uint32_t revision=0, acknowledged=0;
  uint64_t gapStart=0,gapEnd=0,lastSample=0;
  bool gapOpen=true,changed=false,exhausted=false;
  uint8_t rows[4]={}, validTargets=0, invalidTargets=16;
  uint32_t ambientMax=0,signalMin=0;
  uint16_t sigmaMax=0;
  bool begin(uint32_t saved, uint32_t ack=0) {
    if(saved==UINT32_MAX){revision=saved;acknowledged=ack;exhausted=true;state="poor";return false;}
    revision=saved+1;acknowledged=ack;changed=true;return true;
  }
  bool uncertain() const {return exhausted || revision>acknowledged;}
  bool ack(uint32_t value) {
    if(value>revision || value<=acknowledged)return false;
    acknowledged=value;changed=true;return true;
  }
  void observe(uint16_t valid,uint64_t now,ObservedRowCrossing::State before,
               ObservedRowCrossing::State after,const char *reason) {
    bool discontinuity=haveFrame && (now<=lastSample || now-lastSample>LOSS_MS);
    uint64_t previousSample=lastSample;
    haveFrame=true;lastSample=now;
    for(int r=0;r<4;++r)rows[r]=ObservedRowCrossing::count(valid&(0xfu<<(4*r)));
    bool coverage=ObservedRowCrossing::count(valid & 0x0fff)>=9 &&
                  rows[0]>=2 && rows[1]>=2 && rows[2]>=2;
    if(discontinuity)open("frame_gap",previousSample);
    bool tracked=before==ObservedRowCrossing::ORIGIN || before==ObservedRowCrossing::MIDDLE || before==ObservedRowCrossing::DESTINATION;
    bool lost=after==ObservedRowCrossing::BLOCKED &&
      (!strcmp(reason,"invalid_view_or_foreground") || !strcmp(reason,"uncertain_clear") ||
       !strcmp(reason,"uncertain_clear_timeout") || !strcmp(reason,"clock_or_frame_gap") ||
       !strcmp(reason,"observation_not_reacquired") || !strcmp(reason,"middle_not_reacquired") || !strcmp(reason,"destination_not_reacquired"));
    if(tracked && lost)open("unresolved_passage",now);
    if(!coverage) {
      if(!badCoverage){badCoverage=true;badSince=now;}
      if(now-badSince>=LOSS_MS)open("coverage_loss",badSince);
      recovering=false;state=gapOpen?"poor":"degraded";return;
    }
    badCoverage=false;
    bool complete=(valid & 0x0fff)==0x0fff;
    if(gapOpen) {
      if(coverage && after==ObservedRowCrossing::ARMED) {
        if(!recovering){recovering=true;recoverSince=now;}
        if(now-recoverSince>=RECOVER_MS) {
          gapOpen=false;gapEnd=now;changed=true;recovering=false;
          state=complete?"normal":"degraded";return;
        }
      } else recovering=false;
      state="recovering";
    } else state=complete?"normal":"degraded";
  }
  void tick(uint64_t now,bool sensorReady,bool calibrating) {
    if(calibrating){open("calibration",now);state="poor";recovering=false;return;}
    if(!sensorReady){open("sensor_fault",now);state="poor";recovering=false;return;}
    if(haveFrame && (now<lastSample || now-lastSample>LOSS_MS)) {
      open("frame_gap",lastSample);state="poor";recovering=false;
    }
  }
  template<class Results> void metrics(const Results &data,uint16_t valid) {
    validTargets=ObservedRowCrossing::count(valid);invalidTargets=16-validTargets;
    ambientMax=signalMin=sigmaMax=0;bool haveSignal=false;
    for(int z=0;z<16;++z) {
      if(data.ambient_per_spad[z]>ambientMax)ambientMax=data.ambient_per_spad[z];
      if(!(valid&(1u<<z)))continue;
      if(!haveSignal || data.signal_per_spad[z]<signalMin)signalMin=data.signal_per_spad[z];
      haveSignal=true;
      if(data.range_sigma_mm[z]>sigmaMax)sigmaMax=data.range_sigma_mm[z];
    }
  }
 private:
  bool haveFrame=false,badCoverage=false,recovering=false;
  uint64_t badSince=0,recoverSince=0;
  void open(const char *reason,uint64_t since) {
    if(gapOpen)return;
    if(revision==UINT32_MAX)exhausted=true;else ++revision;
    gapReason=reason;gapStart=since;gapEnd=0;gapOpen=true;changed=true;
  }
};
