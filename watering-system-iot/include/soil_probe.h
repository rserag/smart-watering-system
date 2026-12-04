#pragma once

#include <Arduino.h>

#include "soil_probe_protocol.h"

namespace watering {

// Polls a SenTec SEM2255 3M over RS-485 without blocking the main loop. Per the
// manual each depth answers at its own Modbus address (1 = top layer) with
// moisture x10 in holding register 0.
class SoilProbe {
 public:
  static constexpr uint8_t LAYER_COUNT = 3;
  static constexpr uint8_t DRIVING_LAYER = 1;  // middle layer: the root zone
  static constexpr uint32_t BAUD = 4800;
  static constexpr uint32_t POLL_INTERVAL_MS = 60000;
  static constexpr uint32_t RESPONSE_TIMEOUT_MS = 500;
  static constexpr uint32_t INTER_FRAME_GAP_MS = 20;
  // One failed poll keeps the last value; three in a row mark the layer stale.
  static constexpr uint32_t FRESH_MS = 3 * POLL_INTERVAL_MS + 5000;
  static constexpr uint16_t MOISTURE_RAW_MAX = 1000;  // 100.0 %

  struct Layer {
    uint16_t moistureRaw;  // percent x10
    uint32_t readAt;
    bool everRead;
    modbus::ReadStatus status;
    uint8_t frame[16];
    uint8_t frameLength;
    uint32_t okCount;
    uint32_t errorCount;
  };

  SoilProbe(HardwareSerial &serial, int8_t rxPin, int8_t txPin, int8_t dePin);

  void begin();
  void loop(uint32_t now);
  bool layerFresh(uint8_t layer, uint32_t now) const;
  bool drivingReading(uint32_t now, uint16_t &moistureRaw) const;
  const Layer &layer(uint8_t index) const { return layers_[index]; }
  static uint8_t layerAddress(uint8_t index) { return index + 1; }
  int8_t rxPin() const { return rxPin_; }
  int8_t txPin() const { return txPin_; }
  int8_t dePin() const { return dePin_; }
  bool started() const { return started_; }

 private:
  void finishLayer(modbus::ReadStatus status, int16_t value, uint32_t now);

  HardwareSerial &serial_;
  int8_t rxPin_;
  int8_t txPin_;
  int8_t dePin_;
  bool started_ = false;
  Layer layers_[LAYER_COUNT]{};
  uint8_t currentLayer_ = LAYER_COUNT;
  bool waiting_ = false;
  bool cycled_ = false;
  uint32_t cycleStartedAt_ = 0;
  uint32_t sentAt_ = 0;
  uint32_t nextRequestAt_ = 0;
  uint8_t request_[modbus::READ_REQUEST_LENGTH]{};
  uint8_t received_[24]{};
  size_t receivedLength_ = 0;
};

}  // namespace watering
