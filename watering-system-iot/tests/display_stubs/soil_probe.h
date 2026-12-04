#pragma once

#include <Arduino.h>

// The display clock test only needs main.cpp's probe wiring to compile.
inline TestSerial Serial2;

namespace watering {
class SoilProbe {
 public:
  template <typename Port>
  SoilProbe(Port &, int8_t, int8_t, int8_t) {}
  void begin() {}
  void loop(uint32_t) {}
  bool drivingReading(uint32_t, uint16_t &) const { return false; }
};
}
