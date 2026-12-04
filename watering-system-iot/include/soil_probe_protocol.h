#pragma once

// Modbus RTU framing for the SenTec SEM2255 soil probe. Header-only and free
// of Arduino dependencies so the host tests can exercise it directly.

#include <stddef.h>
#include <stdint.h>
#include <string.h>

namespace watering {
namespace modbus {

constexpr uint8_t READ_HOLDING_REGISTERS = 0x03;
constexpr size_t READ_REQUEST_LENGTH = 8;

enum class ReadStatus : uint8_t {
  NotPolled,
  Incomplete,
  Ok,
  Timeout,
  BadCrc,
  WrongAddress,
  Exception,
  Malformed,
  OutOfRange,
};

inline const char *readStatusName(ReadStatus status) {
  switch (status) {
    case ReadStatus::NotPolled: return "not_polled";
    case ReadStatus::Incomplete: return "incomplete";
    case ReadStatus::Ok: return "ok";
    case ReadStatus::Timeout: return "timeout";
    case ReadStatus::BadCrc: return "bad_crc";
    case ReadStatus::WrongAddress: return "wrong_address";
    case ReadStatus::Exception: return "exception";
    case ReadStatus::Malformed: return "malformed";
    case ReadStatus::OutOfRange: return "out_of_range";
  }
  return "unknown";
}

inline uint16_t crc16(const uint8_t *data, size_t length) {
  uint16_t crc = 0xFFFF;
  for (size_t index = 0; index < length; ++index) {
    crc ^= data[index];
    for (uint8_t bit = 0; bit < 8; ++bit) {
      crc = (crc & 1u) ? static_cast<uint16_t>((crc >> 1) ^ 0xA001u)
                       : static_cast<uint16_t>(crc >> 1);
    }
  }
  return crc;
}

inline bool crcMatches(const uint8_t *frame, size_t length) {
  const uint16_t crc = crc16(frame, length - 2);
  return frame[length - 2] == (crc & 0xFF) && frame[length - 1] == (crc >> 8);
}

inline void buildReadRequest(uint8_t address, uint16_t firstRegister,
                             uint16_t count,
                             uint8_t (&frame)[READ_REQUEST_LENGTH]) {
  frame[0] = address;
  frame[1] = READ_HOLDING_REGISTERS;
  frame[2] = firstRegister >> 8;
  frame[3] = firstRegister & 0xFF;
  frame[4] = count >> 8;
  frame[5] = count & 0xFF;
  const uint16_t crc = crc16(frame, 6);
  frame[6] = crc & 0xFF;  // Modbus sends the CRC low byte first.
  frame[7] = crc >> 8;
}

// Some auto-direction RS-485 boards echo the request back into RX. Returns how
// many leading bytes of `received` are that echo and must be skipped.
inline size_t echoLength(const uint8_t *received, size_t length,
                         const uint8_t (&request)[READ_REQUEST_LENGTH]) {
  if (length < READ_REQUEST_LENGTH) {
    return memcmp(received, request, length) == 0 ? length : 0;
  }
  return memcmp(received, request, READ_REQUEST_LENGTH) == 0
             ? READ_REQUEST_LENGTH : 0;
}

// Parses a reply to buildReadRequest(address, _, count). Register values are
// big-endian and signed: the probe reports sub-zero temperatures in two's
// complement.
inline ReadStatus parseReadResponse(const uint8_t *frame, size_t length,
                                    uint8_t address, uint16_t count,
                                    int16_t *values) {
  if (length < 5) return ReadStatus::Incomplete;
  if (frame[1] == (READ_HOLDING_REGISTERS | 0x80)) {
    if (length != 5) return ReadStatus::Malformed;
    if (!crcMatches(frame, length)) return ReadStatus::BadCrc;
    return frame[0] == address ? ReadStatus::Exception : ReadStatus::WrongAddress;
  }
  const size_t expected = 5 + 2u * count;
  if (length < expected) return ReadStatus::Incomplete;
  if (length > expected) return ReadStatus::Malformed;
  if (!crcMatches(frame, length)) return ReadStatus::BadCrc;
  if (frame[0] != address) return ReadStatus::WrongAddress;
  if (frame[1] != READ_HOLDING_REGISTERS || frame[2] != 2u * count) {
    return ReadStatus::Malformed;
  }
  for (uint16_t index = 0; index < count; ++index) {
    values[index] = static_cast<int16_t>((frame[3 + 2 * index] << 8) |
                                         frame[4 + 2 * index]);
  }
  return ReadStatus::Ok;
}

}  // namespace modbus
}  // namespace watering
