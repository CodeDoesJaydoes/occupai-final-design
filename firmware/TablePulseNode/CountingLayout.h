#pragma once
#include <stdint.h>

// Upper three rows count. The fourth row is optional corroboration only.
// raw row 0 = deeper room (4), row 1 = overlap (2), row 2 = door side (1),
// raw row 3 = supplementary (0); it never supplies a direction band.
// These are observed raw-grid positions, not printed board-label coordinates.
inline uint8_t countingBand(int zone, int side, bool rows, bool roomSide) {
  if (side == 4 && rows && roomSide && zone >= 12) return 0;
  int axis = rows ? zone / side : zone % side;
  if (roomSide) {
    int group = axis * 4 / side;
    return group == 0 ? 4 : group == 1 ? 2 : 1;
  }
  return axis < side * 3 / 8 ? 1 : axis >= side * 5 / 8 ? 4 : 2;
}

inline int countingZoneCount(int side, bool) {
  return side == 4 ? 12 : side * side;
}

inline bool countingViewValid(int valid, int total) {
  return valid * 4 >= total * 3;
}
