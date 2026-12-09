#pragma once
#include <stdint.h>

// Explicit empty scene only: use the nearest repeated surface instead of
// averaging alternating table/floor returns. Five nearby samples are required;
// isolated low outliers cannot define a reference. Collect for 30 seconds so
// intermittently valid zones can supply their own measured reference. Never
// copy neighbouring references or substitute an invalid distance. Coverage is
// retained in the new immutable configuration; sparse zones remain observable
// only on frames on which they actually produce valid measurements.
class EmptyReferenceCalibration {
 public:
  static constexpr int ZONES=16,FRAMES=300,MIN_VALID=10,CLUSTER=5,SPAN_MM=250;
  uint16_t values[ZONES][FRAMES]={},counts[ZONES]={};
  void reset(){for(auto &n:counts)n=0;}
  void add(int zone,int depth) {
    if(zone>=0 && zone<ZONES && depth>0 && depth<=3500 && counts[zone]<FRAMES)
      values[zone][counts[zone]++]=uint16_t(depth);
  }
  bool finish(uint16_t* reference) {
    uint16_t selected[ZONES]={};
    for(int z=0;z<ZONES;++z) {
      int n=counts[z];if(n<MIN_VALID){if(z<12)return false;else continue;}
      for(int i=1;i<n;++i) {
        uint16_t v=values[z][i];int j=i;
        while(j && values[z][j-1]>v){values[z][j]=values[z][j-1];--j;}
        values[z][j]=v;
      }
      bool found=false;
      for(int i=0;i+CLUSTER<=n;++i)
        if(values[z][i+CLUSTER-1]-values[z][i]<=SPAN_MM) {
          selected[z]=values[z][i+CLUSTER/2];found=true;break;
        }
      if(!found && z<12)return false;
    }
    for(int z=0;z<ZONES;++z)reference[z]=selected[z];
    return true;
  }
};
