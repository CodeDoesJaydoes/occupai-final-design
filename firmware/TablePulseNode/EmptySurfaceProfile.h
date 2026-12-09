#pragma once
#include <stdint.h>
#include <string.h>
namespace EmptySurfaceProfile {
static constexpr uint16_t fixedBits = 2304;
static constexpr uint16_t nearest[16] = {2037, 2020, 1973, 1923, 2050, 2088, 2030, 1978, 1344, 2124, 2083, 1386, 1174, 2130, 2141, 1966};
static constexpr const char* calibration = "9d10845f-a749-47a5-8a2a-6fc4879cdc1a";
static constexpr const char* sha256 = "a8603f64b50825124e10aa09f87112beb928adc4a084304d483c5085a3bb50d4";
inline bool compatible(const char* version) {return version && !strcmp(version,calibration);}
}
