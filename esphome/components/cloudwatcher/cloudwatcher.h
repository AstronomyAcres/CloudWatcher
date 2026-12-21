#pragma once

#include <memory>
#include <string>
#include <vector>

#include "esphome/core/component.h"
#include "esphome/core/defines.h"
#include "esphome/components/uart/uart.h"
#ifdef USE_SENSOR
#include "esphome/components/sensor/sensor.h"
#endif
#ifdef USE_TEXT_SENSOR
#include "esphome/components/text_sensor/text_sensor.h"
#endif
#ifdef USE_BINARY_SENSOR
#include "esphome/components/binary_sensor/binary_sensor.h"
#endif

#include "cw_core.h"

namespace esphome::cloudwatcher {

/// Connects the poller (cw_core) to the UART, the entities and MQTT
class CloudWatcherComponent : public Component, public uart::UARTDevice, public Host {
 public:
  void setup() override;
  void loop() override;
  void dump_config() override;
  float get_setup_priority() const override { return setup_priority::DATA; }
  void on_safe_shutdown() override;
  void on_shutdown() override;
  bool teardown() override;

  void set_elevation(double elevation) { this->config_.elevation = elevation; }
  void set_interval_ms(uint32_t interval) { this->config_.interval_ms = interval; }
  void set_black_anemometer(bool black) { this->config_.black_anemometer = black; }
  void set_sqm_reference(double reference) { this->config_.sqm_reference = reference; }
  void set_sky_model(double k1, double k2, double k3, double k4, double k5, double k6, double k7) {
    this->config_.sky_model = {k1, k2, k3, k4, k5, k6, k7};
  }
  void set_rain_limits(double dry, double wet, double unknown) {
    this->config_.rain_limits = RainLimits{dry, wet, unknown};
  }
  void clear_rain_limits() { this->config_.rain_limits.reset(); }
  void set_heater(double low_temp, double low_delta, double high_temp, double high_delta, double min_power,
                  double impulse_temp, double impulse_duration, double impulse_cycle, double dry, double unknown) {
    this->config_.heater = HeaterConfig{low_temp,     low_delta,        high_temp,     high_delta, min_power,
                                        impulse_temp, impulse_duration, impulse_cycle, dry,        unknown};
  }
  void set_topic(const std::string &topic) { this->topic_ = topic; }
  void set_retain(bool retain) { this->retain_ = retain; }

#ifdef USE_SENSOR
  /// target: the heater's target temperature instead of the reading's value
  void add_sensor(const char *key, bool target, sensor::Sensor *sensor) {
    this->sensors_.push_back({key, target, sensor});
  }
#endif
#ifdef USE_TEXT_SENSOR
  void add_text_sensor(const char *key, text_sensor::TextSensor *sensor) {
    this->text_sensors_.push_back({key, sensor});
  }
#endif
#ifdef USE_BINARY_SENSOR
  void set_rain_binary_sensor(binary_sensor::BinarySensor *sensor) { this->rain_ = sensor; }
  void set_connection_binary_sensor(binary_sensor::BinarySensor *sensor) { this->connection_ = sensor; }
#endif

  // Host
  void serial_write(const uint8_t *data, size_t len) override { this->write_array(data, len); }
  size_t serial_read(uint8_t *data, size_t len) override;
  int64_t epoch() override;
  void on_static(const Reading &reading) override;
  void on_cycle(std::vector<Reading> &&readings) override;
  void on_reply(bool replied) override;
  void on_message(const std::string &message) override;

 protected:
  void publish_entities_(const Reading &reading);
  void publish_next_();
  void check_age_();
  uint32_t max_age_ms_() const;
#ifdef USE_MQTT
  bool publish_mqtt_(const std::string &key, const std::string &payload, bool retain);
  bool mqtt_connected_{false};
#endif

  Config config_{};
  std::unique_ptr<Poller> poller_{};
  std::string topic_{};
  bool retain_{false};
  bool safe_shutdown_{false};
  bool connected_{false};
  uint32_t last_reply_{0};

  std::vector<Reading> statics_{};  // sent again on every MQTT connect
  size_t next_static_{0};
  std::vector<Reading> cycle_{};  // published one per loop()
  size_t next_reading_{0};
  bool cycle_pending_{false};

#ifdef USE_SENSOR
  struct SensorEntry {
    const char *key;
    bool target;
    sensor::Sensor *sensor;
    uint32_t updated{0};
    bool valid{false};
  };
  std::vector<SensorEntry> sensors_{};
#endif
#ifdef USE_TEXT_SENSOR
  struct TextEntry {
    const char *key;
    text_sensor::TextSensor *sensor;
    uint32_t updated{0};
    bool valid{false};
  };
  std::vector<TextEntry> text_sensors_{};
#endif
#ifdef USE_BINARY_SENSOR
  binary_sensor::BinarySensor *rain_{nullptr};
  binary_sensor::BinarySensor *connection_{nullptr};
  uint32_t rain_updated_{0};
#endif
};

}  // namespace esphome::cloudwatcher
