#pragma once
#include <stdint.h>
// Private LAN receiver addresses only; TLS verification remains mandatory.
inline bool privateLanAddress(uint8_t a,uint8_t b,uint8_t,uint8_t) {
 return a==10 || (a==172 && b>=16 && b<=31) || (a==192 && b==168);
}
