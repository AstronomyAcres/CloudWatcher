#include "cloudwatcher.h"

#include <algorithm>
#include <cinttypes>
#include <cmath>
#include <cstring>
#include <ctime>

#include "esphome/core/hal.h"
#include "esphome/core/log.h"
#ifdef USE_MQTT
#include "esphome/components/mqtt/mqtt_client.h"
#endif

namespace esphome::cloudwatcher {

static const char *const TAG = "cloudwatcher";

// No reply to any command for this long: not connected
static constexpr uint32_t CONNECTION_TIMEOUT_MS = 30000;
static constexpr uint32_t CHECK_INTERVAL_MS = 5000;

void CloudWatcherComponent::setup() {
  this->last_reply_ = millis();
  this->poller_ = std::make_unique<Poller>(this->config_, this);
  this->set_interval("age", CHECK_INTERVAL_MS, [this]() { this->check_age_(); });
}

void CloudWatcherComponent::loop() {
  this->poller_->tick(millis());
  this->publish_next_();
}

void CloudWatcherComponent::dump_config() {
  const auto &cfg = this->config_;
  ESP_LOGCONFIG(TAG,
                "CloudWatcher:\n"
                "  Interval: %.1f s\n"
                "  Elevation: %.0f m\n"
                "  Anemometer: %s\n"
                "  SQM reference: %.2f\n"
                "  Sky model: %g %g %g %g %g %g %g",
                cfg.interval_ms / 1000.0, cfg.elevation, cfg.black_anemometer ? "black" : "gray", cfg.sqm_reference,
                cfg.sky_model[0], cfg.sky_model[1], cfg.sky_model[2], cfg.sky_model[3], cfg.sky_model[4],
                cfg.sky_model[5], cfg.sky_model[6]);
  if (cfg.rain_limits) {
    ESP_LOGCONFIG(TAG, "  Rain limits: dry %g, wet %g, unknown %g", cfg.rain_limits->dry, cfg.rain_limits->wet,
                  cfg.rain_limits->unknown_below);
  } else {
    ESP_LOGCONFIG(TAG, "  Rain limits: none until rain_dry and rain_wet are set from a calibration");
  }
  if (cfg.heater) {
    ESP_LOGCONFIG(TAG, "  Heater control: low %g %g, high %g %g, minimum %g %%, impulse %g %g %g",
                  cfg.heater->low_temp, cfg.heater->low_delta, cfg.heater->high_temp, cfg.heater->high_delta,
                  cfg.heater->min_power, cfg.heater->impulse_temp, cfg.heater->impulse_duration,
                  cfg.heater->impulse_cycle);
  } else {
    ESP_LOGCONFIG(TAG, "  Heater control: off");
  }
  if (!this->topic_.empty())
    ESP_LOGCONFIG(TAG, "  MQTT topic: %s%s", this->topic_.c_str(), this->retain_ ? " (retained)" : "");
}

// ---------------------------------------------------------------- shutdown

// A normal reboot (e.g. after an update) calls on_safe_shutdown(), on_shutdown(), then
// teardown() until it returns true; a forced one only on_shutdown().
void CloudWatcherComponent::on_safe_shutdown() { this->safe_shutdown_ = true; }

void CloudWatcherComponent::on_shutdown() {
  if (this->poller_ == nullptr)
    return;
  if (this->safe_shutdown_) {
    this->poller_->request_stop();
    return;
  }
  const std::string command = this->poller_->heater_minimum_command();
  if (!command.empty()) {
    this->write_str(command.c_str());
    this->flush();
  }
}

bool CloudWatcherComponent::teardown() {
  if (this->poller_ == nullptr)
    return true;
  this->poller_->request_stop();
  this->poller_->tick(millis());
  return this->poller_->stopped();
}

// ---------------------------------------------------------------- Host

size_t CloudWatcherComponent::serial_read(uint8_t *data, size_t len) {
  len = std::min<size_t>(len, this->available());
  return len > 0 && this->read_array(data, len) ? len : 0;
}

int64_t CloudWatcherComponent::epoch() {
  // Any time platform sets the system clock; before that it starts at 1970
  const auto now = static_cast<int64_t>(::time(nullptr));
  return now > 1700000000 ? now : 0;
}

void CloudWatcherComponent::on_message(const std::string &message) { ESP_LOGI(TAG, "%s", message.c_str()); }

void CloudWatcherComponent::on_reply(bool replied) {
  if (!replied)
    return;
  this->last_reply_ = millis();
  if (this->connected_)
    return;
  this->connected_ = true;
  this->status_clear_warning();
#ifdef USE_BINARY_SENSOR
  if (this->connection_ != nullptr)
    this->connection_->publish_state(true);
#endif
}

void CloudWatcherComponent::on_static(const Reading &reading) {
  this->publish_entities_(reading);
  for (auto &known : this->statics_) {
    if (known.key == reading.key) {
      known = reading;
      this->next_static_ = 0;
      return;
    }
  }
  this->statics_.push_back(reading);
}

void CloudWatcherComponent::on_cycle(std::vector<Reading> &&readings) {
  this->cycle_ = std::move(readings);
  this->next_reading_ = 0;
  this->cycle_pending_ = true;
}

// ---------------------------------------------------------------- publishing

#ifdef USE_MQTT
bool CloudWatcherComponent::publish_mqtt_(const std::string &key, const std::string &payload, bool retain) {
  return mqtt::global_mqtt_client->publish(this->topic_ + "/" + key, payload, 0, retain);
}
#endif

/// One message per loop(), so that a cycle's 20 or so do not hold up everything else
void CloudWatcherComponent::publish_next_() {
#ifdef USE_MQTT
  const bool mqtt = !this->topic_.empty() && mqtt::global_mqtt_client != nullptr &&
                    mqtt::global_mqtt_client->is_connected();
  if (mqtt && !this->mqtt_connected_)
    this->next_static_ = 0;
  this->mqtt_connected_ = mqtt;
  if (mqtt && this->next_static_ < this->statics_.size()) {
    const auto &reading = this->statics_[this->next_static_];
    if (this->publish_mqtt_(reading.key, reading.json(), true))
      this->next_static_++;
    return;
  }
#endif
  if (!this->cycle_pending_)
    return;
  if (this->next_reading_ < this->cycle_.size()) {
    const auto &reading = this->cycle_[this->next_reading_++];
    this->publish_entities_(reading);
#ifdef USE_MQTT
    if (mqtt)
      this->publish_mqtt_(reading.key, reading.json(), this->retain_);
#endif
    return;
  }
#ifdef USE_MQTT
  if (mqtt)
    this->publish_mqtt_("status", status_json(this->cycle_), this->retain_);
#endif
  this->cycle_pending_ = false;
  this->cycle_.clear();
}

void CloudWatcherComponent::publish_entities_(const Reading &reading) {
  const uint32_t now = millis();
#ifdef USE_SENSOR
  for (auto &entry : this->sensors_) {
    if (reading.key != entry.key)
      continue;
    if (entry.target && !reading.target) {
      // no target temperature without data
      if (entry.valid)
        entry.sensor->publish_state(NAN);
      entry.valid = false;
      continue;
    }
    entry.sensor->publish_state(entry.target ? *reading.target : reading.value);
    entry.updated = now;
    entry.valid = true;
  }
#endif
#ifdef USE_TEXT_SENSOR
  for (auto &entry : this->text_sensors_) {
    if (reading.key != entry.key)
      continue;
    if (reading.is_heater) {
      entry.sensor->publish_state(reading.mode);
    } else if (reading.text) {
      entry.sensor->publish_state(*reading.text);
    } else {
      char buf[16];
      snprintf(buf, sizeof(buf), "%.2f", reading.value);
      entry.sensor->publish_state(buf);
    }
    entry.updated = now;
    entry.valid = true;
  }
#endif
#ifdef USE_BINARY_SENSOR
  if (this->rain_ != nullptr && reading.key == "rain_state" && reading.text) {
    this->rain_updated_ = now;
    if (*reading.text == "unknown") {
      this->rain_->invalidate_state();
    } else {
      this->rain_->publish_state(*reading.text != "dry");
    }
  }
#endif
}

uint32_t CloudWatcherComponent::max_age_ms_() const {
  return std::max<uint32_t>(5 * this->config_.interval_ms, 120000);
}

/// Do not keep showing old values: without a new reading for 5 intervals (at least 2
/// minutes) an entity becomes unknown, e.g. rain does not stay at 'dry'
void CloudWatcherComponent::check_age_() {
  const uint32_t now = millis();
  const uint32_t max_age = this->max_age_ms_();
  if (now - this->last_reply_ > CONNECTION_TIMEOUT_MS) {
    if (!this->status_has_warning()) {
      ESP_LOGW(TAG, "No reply from the CloudWatcher: check its power and the serial wiring");
      this->status_set_warning();
#ifdef USE_BINARY_SENSOR
      if (this->connection_ != nullptr)
        this->connection_->publish_state(false);
#endif
    }
    this->connected_ = false;
  }
#ifdef USE_SENSOR
  for (auto &entry : this->sensors_) {
    if (entry.valid && now - entry.updated > max_age) {
      entry.sensor->publish_state(NAN);
      entry.valid = false;
    }
  }
#endif
#ifdef USE_TEXT_SENSOR
  for (auto &entry : this->text_sensors_) {
    if (!entry.valid || now - entry.updated <= max_age)
      continue;
    // The serial number and firmware version do not age
    if (strcmp(entry.key, "rain_state") == 0) {
      entry.sensor->publish_state("unknown");
    } else if (strcmp(entry.key, "heater") == 0) {
      entry.sensor->publish_state("no_data");
    }
    entry.valid = false;
  }
#endif
#ifdef USE_BINARY_SENSOR
  if (this->rain_ != nullptr && this->rain_->has_state() && now - this->rain_updated_ > max_age)
    this->rain_->invalidate_state();
#endif
}

}  // namespace esphome::cloudwatcher
