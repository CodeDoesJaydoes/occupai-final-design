#pragma once
#include <stdint.h>

// Ordered A -> overlap -> B traversal. No person-count learning is involved.
// Masks: 1=outside band, 2=overlap, 4=inside band. 0=clear.
class DirectionFSM {
 public:
  uint32_t rejected = 0;
  uint64_t started = 0;
  const char *lastReason = "boot";
  struct TraceState { uint8_t origin, phase, stable, clear; bool blocked; };
  TraceState trace() const { return {origin,phase,stable,clear,blocked}; }
  void reset() { origin = phase = stable = clear = 0; blocked = false; }
  int update(uint8_t mask, uint64_t now) {
    lastReason="unchanged";
    if (mask == previous) stable++; else { previous = mask; stable = 1; }
    if (mask == 0) {
      if (++clear < 3) {lastReason="confirming_clear";return 0;}
      int result = !blocked && phase == 3 ? (origin == 1 ? 1 : -1) : 0;
      reset(); previous = 0;
      lastReason=result ? "crossing" : "clear_reset";
      return result;
    }
    clear = 0;
    if (blocked) {lastReason="blocked";return 0;}
    if ((mask & 1) && (mask & 4)) return reject("opposing_endpoints");
    if (phase && now - started > 5000) return reject("timeout");
    if (!phase) {
      if (stable >= 2 && (mask == 1 || mask == 4)) { origin = mask; phase = 1; started = now; lastReason="origin_armed"; }
      else if (mask == 2 && stable >= 3) return reject("middle_start");
      else lastReason="waiting_origin_stability";
      return 0;
    }
    uint8_t opposite = origin == 1 ? 4 : 1;
    if (phase == 1) {
      if (mask & opposite) return reject("opposite_before_middle"); // A jump without overlap is not a crossing.
      if (mask & 2) {phase = 2;lastReason="middle_seen";}
    } else if (phase == 2) {
      if (mask == origin) return reject("retreat"); // Retreat.
      if ((mask & opposite) && !(mask & origin)) {phase = 3;lastReason="destination_seen";}
    } else if (mask & origin) return reject("reversal"); // Reversal before clearing.
    return 0;
  }
 private:
  uint8_t origin=0, phase=0, previous=0, stable=0, clear=0;
  bool blocked=false;
  int reject(const char *why) { rejected++; blocked=true; lastReason=why;return 0; }
};
