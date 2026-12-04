#include "soil_probe.h"

namespace watering {

SoilProbe::SoilProbe(HardwareSerial &serial, int8_t rxPin, int8_t txPin,
                     int8_t dePin)
    : serial_(serial), rxPin_(rxPin), txPin_(txPin), dePin_(dePin) {}

void SoilProbe::begin() {
  serial_.begin(BAUD, SERIAL_8N1, rxPin_, txPin_);
  // The UART drives the transceiver's DE/RE line itself, so sending never
  // blocks. Auto-direction adapters simply leave this pin unconnected.
  started_ = serial_.setPins(rxPin_, txPin_, -1, dePin_) &&
             serial_.setMode(UART_MODE_RS485_HALF_DUPLEX);
  Serial.printf("Soil probe RS-485 on RX %d / TX %d / DE %d at %lu baud: %s\n",
                rxPin_, txPin_, dePin_, static_cast<unsigned long>(BAUD),
                started_ ? "ready" : "UART setup failed");
}

void SoilProbe::loop(uint32_t now) {
  if (!started_) return;

  if (waiting_) {
    while (serial_.available() > 0 && receivedLength_ < sizeof(received_)) {
      received_[receivedLength_++] = static_cast<uint8_t>(serial_.read());
    }
    const size_t echo = modbus::echoLength(received_, receivedLength_, request_);
    int16_t value = 0;
    modbus::ReadStatus status = modbus::parseReadResponse(
        received_ + echo, receivedLength_ - echo,
        layerAddress(currentLayer_), 1, &value);
    if (status == modbus::ReadStatus::Incomplete) {
      if (now - sentAt_ < RESPONSE_TIMEOUT_MS) return;
      status = modbus::ReadStatus::Timeout;
    }
    finishLayer(status, value, now);
    return;
  }

  if (currentLayer_ >= LAYER_COUNT) {
    if (cycled_ && now - cycleStartedAt_ < POLL_INTERVAL_MS) return;
    cycled_ = true;
    cycleStartedAt_ = now;
    currentLayer_ = 0;
    nextRequestAt_ = now;
  }
  if (static_cast<int32_t>(now - nextRequestAt_) < 0) return;

  while (serial_.available() > 0) serial_.read();  // drop stale line noise
  modbus::buildReadRequest(layerAddress(currentLayer_), 0x0000, 1, request_);
  serial_.write(request_, sizeof(request_));
  receivedLength_ = 0;
  sentAt_ = now;
  waiting_ = true;
}

void SoilProbe::finishLayer(modbus::ReadStatus status, int16_t value,
                            uint32_t now) {
  if (status == modbus::ReadStatus::Ok &&
      (value < 0 || value > static_cast<int16_t>(MOISTURE_RAW_MAX))) {
    status = modbus::ReadStatus::OutOfRange;
  }
  Layer &layer = layers_[currentLayer_];
  layer.status = status;
  layer.frameLength = static_cast<uint8_t>(
      receivedLength_ < sizeof(layer.frame) ? receivedLength_ : sizeof(layer.frame));
  memcpy(layer.frame, received_, layer.frameLength);
  if (status == modbus::ReadStatus::Ok) {
    layer.moistureRaw = static_cast<uint16_t>(value);
    layer.readAt = now;
    layer.everRead = true;
    ++layer.okCount;
    Serial.printf("Soil probe layer %u (address %u): %u.%u%%\n",
                  static_cast<unsigned>(currentLayer_ + 1),
                  static_cast<unsigned>(layerAddress(currentLayer_)),
                  static_cast<unsigned>(value / 10), static_cast<unsigned>(value % 10));
  } else {
    ++layer.errorCount;
    Serial.printf("Soil probe layer %u (address %u): %s after %u bytes\n",
                  static_cast<unsigned>(currentLayer_ + 1),
                  static_cast<unsigned>(layerAddress(currentLayer_)),
                  modbus::readStatusName(status),
                  static_cast<unsigned>(receivedLength_));
  }
  waiting_ = false;
  ++currentLayer_;
  nextRequestAt_ = now + INTER_FRAME_GAP_MS;
}

bool SoilProbe::layerFresh(uint8_t index, uint32_t now) const {
  const Layer &layer = layers_[index];
  return layer.everRead && now - layer.readAt <= FRESH_MS;
}

bool SoilProbe::drivingReading(uint32_t now, uint16_t &moistureRaw) const {
  if (!layerFresh(DRIVING_LAYER, now)) return false;
  moistureRaw = layers_[DRIVING_LAYER].moistureRaw;
  return true;
}

}  // namespace watering
