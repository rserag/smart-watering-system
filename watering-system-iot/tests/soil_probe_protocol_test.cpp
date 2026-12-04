#include <cassert>
#include <cstdio>

#include "soil_probe_protocol.h"

using namespace watering::modbus;

int main() {
  // Request and reply copied from the SEM2255 manual's worked example.
  uint8_t request[READ_REQUEST_LENGTH];
  buildReadRequest(0x01, 0x0000, 2, request);
  const uint8_t expectedRequest[] = {0x01, 0x03, 0x00, 0x00, 0x00, 0x02, 0xC4, 0x0B};
  assert(memcmp(request, expectedRequest, sizeof(expectedRequest)) == 0);

  const uint8_t reply[] = {0x01, 0x03, 0x04, 0x00, 0xEB, 0xFF, 0x9B, 0x8A, 0x5C};
  int16_t values[2]{};
  assert(parseReadResponse(reply, sizeof(reply), 0x01, 2, values) == ReadStatus::Ok);
  assert(values[0] == 235);   // 23.5 % moisture
  assert(values[1] == -101);  // -10.1 C

  // Bytes still arriving, wrong sender, corruption and trailing noise.
  assert(parseReadResponse(reply, 6, 0x01, 2, values) == ReadStatus::Incomplete);
  assert(parseReadResponse(reply, sizeof(reply), 0x02, 2, values) == ReadStatus::WrongAddress);
  uint8_t corrupted[sizeof(reply)];
  memcpy(corrupted, reply, sizeof(reply));
  corrupted[4] ^= 0x01;
  assert(parseReadResponse(corrupted, sizeof(corrupted), 0x01, 2, values) == ReadStatus::BadCrc);
  uint8_t noisy[sizeof(reply) + 1];
  memcpy(noisy, reply, sizeof(reply));
  noisy[sizeof(reply)] = 0x00;
  assert(parseReadResponse(noisy, sizeof(noisy), 0x01, 2, values) == ReadStatus::Malformed);

  // A one-register read, as the firmware issues per layer address.
  uint8_t single[7] = {0x02, 0x03, 0x02, 0x01, 0x2C};
  const uint16_t crc = crc16(single, 5);
  single[5] = crc & 0xFF;
  single[6] = crc >> 8;
  assert(parseReadResponse(single, sizeof(single), 0x02, 1, values) == ReadStatus::Ok);
  assert(values[0] == 300);

  // Exception reply (illegal data address).
  uint8_t exception[5] = {0x03, 0x83, 0x02};
  const uint16_t exceptionCrc = crc16(exception, 3);
  exception[3] = exceptionCrc & 0xFF;
  exception[4] = exceptionCrc >> 8;
  assert(parseReadResponse(exception, sizeof(exception), 0x03, 1, values) == ReadStatus::Exception);

  // Echoed request bytes are recognised whole or partially received.
  assert(echoLength(expectedRequest, sizeof(expectedRequest), request) == READ_REQUEST_LENGTH);
  assert(echoLength(expectedRequest, 3, request) == 3);
  assert(echoLength(reply, sizeof(reply), request) == 0);

  std::puts("soil probe protocol tests passed");
  return 0;
}
