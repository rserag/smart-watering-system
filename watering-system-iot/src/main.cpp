#include <Arduino.h>

#include "config_store.h"
#include "display_manager.h"
#include "network_manager.h"
#include "soil_probe.h"
#include "telegram_notifier.h"
#include "watering_controller.h"
#include "watering_types.h"

namespace {

// Zone 5's relay uses GPIO 18, not 32: the old tank wire may still be on 32.
constexpr uint8_t RELAY_PINS[watering::ZONE_COUNT] = {27, 26, 25, 33, 18};
constexpr uint8_t SENSOR_PINS[watering::ZONE_COUNT] = {
    34, 35, 36, 39, watering::PROBE_SENSOR_PIN};
constexpr int8_t PROBE_RX_PIN = 16;
constexpr int8_t PROBE_TX_PIN = 17;
constexpr int8_t PROBE_DE_PIN = 4;
constexpr uint8_t MAIN_TANK_LEVEL_PIN = 23;
constexpr uint8_t OLED_SDA_PIN = 21;
constexpr uint8_t OLED_SCL_PIN = 22;
constexpr uint8_t OLED_I2C_ADDRESS = 0x3C;

watering::SystemConfig systemConfig;
watering::ConfigStore configStore;
watering::WateringController controller(RELAY_PINS, SENSOR_PINS,
                                        MAIN_TANK_LEVEL_PIN);
watering::TelegramNotifier telegram(controller, configStore);
watering::DisplayManager display(OLED_SDA_PIN, OLED_SCL_PIN,
                                 OLED_I2C_ADDRESS);
watering::SoilProbe probe(Serial2, PROBE_RX_PIN, PROBE_TX_PIN, PROBE_DE_PIN);
watering::NetworkManager network(controller, configStore, systemConfig,
                                 telegram, display, probe);

}  // namespace

void setup() {
  Serial.begin(115200);

  systemConfig = watering::makeDefaultConfig();
  controller.begin(systemConfig, &configStore);

  watering::SystemConfig savedConfig;
  if (configStore.load(savedConfig)) {
    systemConfig = savedConfig;
    controller.applyConfig(systemConfig, millis(), true);
    Serial.printf("Loaded saved configuration revision %lu\n",
                  static_cast<unsigned long>(systemConfig.revision));
  } else {
    Serial.println("Using safe default watering configuration");
  }

  Serial.printf("Automatic watering: %s\n",
                systemConfig.automaticWateringEnabled ? "enabled" : "disabled");
  for (size_t zone = 0; zone < watering::ZONE_COUNT; ++zone) {
    Serial.printf("Zone %u: %s\n", static_cast<unsigned>(zone + 1),
                  systemConfig.zones[zone].enabled ? "enabled" : "disabled");
  }

  bool telegramDebugEnabled = false;
  configStore.loadTelegramDebugEnabled(telegramDebugEnabled);
  bool telegramHourlySilent = false;
  configStore.loadTelegramHourlySilent(telegramHourlySilent);
  telegram.begin(telegramDebugEnabled, telegramHourlySilent);

  probe.begin();
  display.begin();
  display.update(controller, false, false, millis(), true);
  network.begin();
}

void loop() {
  // Each service needs a timestamp after the preceding work: network callbacks
  // can start or renew tests, and network/NVS operations can block this loop.
  probe.loop(millis());
  uint16_t probeRaw = 0;
  const bool probeFresh = probe.drivingReading(millis(), probeRaw);
  controller.setProbeReading(probeFresh, probeRaw);
  controller.loop(millis());
  network.loop(millis());
  telegram.loop(millis(), network.wifiConnected());
  display.update(controller, network.wifiConnected(),
                 network.backendConnected(), millis());
  delay(5);  // Yield to the Wi-Fi stack without blocking control timing.
}
