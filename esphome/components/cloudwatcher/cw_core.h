#pragma once
/*
 * CloudWatcher protocol, calculations and polling: a port of CloudWatcher/__init__.py and
 * the Bridge of CloudWatcher/cw2mqtt.py.
 *
 * No ESPHome code in here, so tests/test_esphome_core.py can build it for the computer it
 * runs on and compare it with the Python version. Keep the two in step.
 */
#include <array>
#include <cstddef>
#include <cstdint>
#include <map>
#include <optional>
#include <string>
#include <vector>

namespace esphome::cloudwatcher {

/// Round to a number of decimals as Python's round() does
double round_to(double value, int decimals);

/// One reading, as published to <topic>/<key>
struct Reading {
  std::string key;
  std::string name;
  std::string unit{};                 // empty: none
  double value{0};
  std::optional<std::string> text{};  // the value, when it is not a number
  std::optional<int64_t> raw{};
  std::vector<double> list{};         // the samples behind an averaged value
  int64_t epoch{0};                   // 0: the time is not known (yet)
  // rain_state
  std::optional<double> freq{};
  // heater
  bool is_heater{false};
  std::string mode{};
  std::optional<double> target{};
  std::optional<int64_t> pwm{};

  std::string json() const;
};

/// All readings of a cycle in one object, as published to <topic>/status
std::string status_json(const std::vector<Reading> &readings);

struct RainLimits {
  double dry{3072};
  double wet{2800};
  double unknown_below{40};
  const char *condition(double value) const;
};

struct HeaterConfig {
  double low_temp{0};
  double low_delta{6};
  double high_temp{20};
  double high_delta{4};
  double min_power{10};
  double impulse_temp{10};
  double impulse_duration{60};
  double impulse_cycle{600};
  double dry_threshold{3072};
  double unknown_below{40};
  bool impulse_enabled() const {
    return this->impulse_temp != 0 && this->impulse_duration != 0 && this->impulse_cycle != 0;
  }
};

/// Rain sensor heater control loop (RainSensorHeaterAlgorithm.pdf)
class RainHeater {
 public:
  explicit RainHeater(const HeaterConfig &config = {}) : config(config) { this->power = this->clamp(config.min_power); }

  double clamp(double power) const;
  double target_temp(double ambient) const;
  /// Power change (%) for a temperature difference over a read period (seconds)
  static double step(double difference, double period);
  /// One control step; now in seconds. Returns the power in %
  double update(std::optional<double> ambient, std::optional<double> rain_temp, std::optional<double> rain_freq,
                double now);

  HeaterConfig config;
  double power;
  const char *mode{"normal"};
  std::optional<double> target{};

 protected:
  void regulate_(double rain_temp, double period);
  void track_wet_(std::optional<double> rain_freq, double now);
  void end_impulse_(double now);

  enum class State : uint8_t { NORMAL, IMPULSE, HOLD, NO_DATA };
  void set_state_(State state);
  State state_{State::NORMAL};
  std::optional<double> wet_since_{};
  double phase_since_{0};
  std::optional<double> last_update_{};
};

struct Config {
  double elevation{0};
  uint32_t interval_ms{15000};
  bool black_anemometer{true};
  double sqm_reference{19.6};
  std::array<double, 7> sky_model{33, 0, 0, 0, 0, 0, 0};
  std::optional<RainLimits> rain_limits{RainLimits{}};  // none: no rain condition
  std::optional<HeaterConfig> heater{};                 // none: the heater is left alone
};

/// Sky temperature corrected for the ambient temperature, Lunatico's formula
double adjusted_sky(double sky, double ambient, const std::array<double, 7> &k);

/// Decodes the 15 byte blocks of the replies
class Decoder {
 public:
  explicit Decoder(const Config &config) : config_(config) {}
  /// Decode a block into result; anything unexpected is ignored
  void process(const uint8_t *block, uint32_t now_s, std::vector<Reading> &result);
  std::optional<double> ambient_temp(uint32_t now_s) const;
  bool constants_read{false};

 protected:
  struct Timed {
    double value;
    uint32_t at;
  };
  bool set_rh_temp_(double value, uint32_t now_s);
  static std::optional<double> ntc_(int64_t raw, double pull_up, double at25, double beta);
  void constants_(const uint8_t *raw, std::vector<Reading> &result);

  const Config &config_;
  bool has8_{false};
  bool rh_valid_{true};
  std::optional<Timed> rh_temp_{};
  std::optional<Timed> ir_temp_{};
  double zener_voltage_{3.0};
  double ldr_pull_up_{56};
  double rain_beta_{3450};
  double rain_pull_up_{1.0};
  double rain_at25_{1.0};
};

/// What the poller needs from the outside
class Host {
 public:
  virtual ~Host() = default;
  virtual void serial_write(const uint8_t *data, size_t len) = 0;
  /// Read up to len waiting bytes, without blocking; returns how many
  virtual size_t serial_read(uint8_t *data, size_t len) = 0;
  /// Unix time, or 0 when not known
  virtual int64_t epoch() = 0;
  /// Serial number, firmware version and constants: read once
  virtual void on_static(const Reading &reading) = 0;
  /// The readings of a complete cycle
  virtual void on_cycle(std::vector<Reading> &&readings) = 0;
  /// The device answered, or not, to a command
  virtual void on_reply(bool replied) = 0;
  virtual void on_message(const std::string &message) = 0;
};

/// Polls a CloudWatcher; never blocks. Call tick() often.
class Poller {
 public:
  Poller(const Config &config, Host *host);
  void tick(uint32_t now_ms);
  /// Set the heater to its minimum power and stop. Keep calling tick() until stopped().
  void request_stop();
  bool stopped() const { return this->phase_ == Phase::STOPPED; }
  /// The command that sets the heater's minimum power, empty without heater control
  std::string heater_minimum_command() const;

 protected:
  enum class Phase : uint8_t {
    STARTUP_DELAY,
    RESET,
    SERIAL,
    VERSION,
    CONSTANTS,
    HEATER_READ,
    POLL,
    HEATER_SET,
    IDLE,
    STOPPING,
    STOPPED,
  };
  void send_(const std::string &command);
  void transmit_(const std::string &command);
  void receive_();
  void complete_(bool clean);
  void handle_(Phase phase, bool replied);
  void run_(Phase phase);
  void begin_cycle_();
  void next_poll_();
  void end_poll_();
  void finish_cycle_();
  void track_reply_(size_t index, bool replied);
  void add_(Reading reading);
  const Reading *find_(const char *key) const;
  std::optional<double> ambient_() const;
  uint32_t seconds_() const { return static_cast<uint32_t>(this->now_ / 1000); }

  const Config config_;
  Host *host_;
  Decoder decoder_;
  std::optional<RainHeater> heater_{};

  uint64_t now_{0};
  uint32_t last_tick_{0};
  bool started_{false};

  Phase phase_{Phase::STARTUP_DELAY};
  bool startup_{true};
  bool stop_requested_{false};
  uint64_t phase_since_{0};
  uint64_t cycle_started_{0};

  // The command in progress
  bool waiting_{false};
  bool recovering_{false};  // after a timeout: z! was sent
  uint64_t sent_at_{0};
  std::vector<uint8_t> buffer_{};
  std::vector<Reading> result_{};

  bool serial_known_{false};
  bool version_known_{false};
  bool constants_known_{false};
  bool constants_failed_{false};

  static constexpr size_t POLLED = 9;
  size_t poll_index_{0};  // round * POLLED + command
  bool poll_replied_{false};
  std::array<uint8_t, POLLED> timeouts_{};
  std::array<uint8_t, POLLED> skip_{};

  std::vector<Reading> last_{};
  std::map<std::string, std::vector<double>> lists_{};
  std::vector<double> clouds_{};
};

}  // namespace esphome::cloudwatcher
