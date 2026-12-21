#include "cw_core.h"

#include <algorithm>
#include <cctype>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>

namespace esphome::cloudwatcher {

static constexpr size_t BLOCK_SIZE = 15;
static constexpr uint8_t BANG = 0x21;
static constexpr uint8_t HANDSHAKE = 0x11;  // second byte of the block that ends a reply
static constexpr double ABS_ZERO = 273.15;

// NTC ambient sensor of old units
static constexpr double AMB_PULL_UP = 9.9;
static constexpr double AMB_AT25 = 10.0;
static constexpr double AMB_BETA = 3811.0;
// An open rain sensor NTC reads near full scale, a shorted one near 0
static constexpr int64_t RAIN_NTC_OPEN_RAW = 1000;
static constexpr double RAIN_NTC_MAX = 150;
// Outside this range both readings of the RH sensor are invalid
static constexpr double RH_TEMP_MIN = -40;
static constexpr double RH_TEMP_MAX = 80;
// Seconds a temperature is used as the ambient temperature
static constexpr uint32_t AMBIENT_MAX_AGE = 300;
static constexpr double RAIN_UNKNOWN_ABOVE = 8000;

// Wait before the first command (Rs232_Comms_v130, pocket CloudWatcher)
static constexpr uint32_t STARTUP_DELAY_MS = 2000;
static constexpr uint32_t REPLY_TIMEOUT_MS = 5000;
// When stopping there is little time left before the reboot
static constexpr uint32_t STOP_WAIT_MS = 300;
static constexpr uint32_t STOP_REPLY_MS = 400;

static constexpr size_t POLL_ROUNDS = 5;
static constexpr size_t MAX_WIND = 25;
static constexpr size_t MAX_CLOUDS = 21;
// A command without a reply this many times in a row, while others get theirs, is
// skipped for SKIP_CYCLES cycles: an absent sensor must not cost 5 s per read
static constexpr uint8_t MAX_TIMEOUTS = 2;
static constexpr uint8_t SKIP_CYCLES = 20;

struct PollCommand {
  const char *command;
  const char *name;
};
static const PollCommand POLL_COMMANDS[] = {
    {"t!", "hum_temp"}, {"h!", "humidity"},    {"C!", "values"},     {"E!", "rain_freq"},  {"p!", "pressure"},
    {"q!", "atm_temp"}, {"T!", "sensor_temp"}, {"V!", "wind_speed"}, {"S!", "sky_irtemp"},
};

// ---------------------------------------------------------------- helpers

double round_to(double value, int decimals) {
  if (!std::isfinite(value))
    return value;
  char buf[352];
  snprintf(buf, sizeof(buf), "%.*f", decimals, value);
  return strtod(buf, nullptr) + 0.0;
}

static bool is_space(uint8_t c) { return c == ' ' || (c >= 0x09 && c <= 0x0D) || (c >= 0x1C && c <= 0x1F); }

static std::string strip(const std::string &text, bool nul = false) {
  auto drop = [nul](char c) { return nul ? (c == ' ' || c == '\0') : is_space(static_cast<uint8_t>(c)); };
  size_t begin = 0, end = text.size();
  while (begin < end && drop(text[begin]))
    begin++;
  while (end > begin && drop(text[end - 1]))
    end--;
  return text.substr(begin, end - begin);
}

/// The whole text as a decimal integer, or nothing
static std::optional<int64_t> parse_int(const std::string &input) {
  const std::string text = strip(input);
  size_t i = (!text.empty() && (text[0] == '-' || text[0] == '+')) ? 1 : 0;
  if (i == text.size())
    return {};
  int64_t value = 0;
  for (size_t j = i; j < text.size(); j++) {
    if (text[j] < '0' || text[j] > '9')
      return {};
    value = value * 10 + (text[j] - '0');
  }
  return text[0] == '-' ? -value : value;
}

static std::string number(double value) {
  if (!std::isfinite(value))
    return "null";
  char buf[32];
  snprintf(buf, sizeof(buf), "%.10g", value);
  return buf;
}

static std::string integer(int64_t value) {
  char buf[24];
  snprintf(buf, sizeof(buf), "%lld", static_cast<long long>(value));
  return buf;
}

static std::string quoted(const std::string &text) {
  std::string out = "\"";
  for (char c : text) {
    if (c == '"' || c == '\\') {
      out += '\\';
      out += c;
    } else if (static_cast<uint8_t>(c) < 0x20) {
      char buf[8];
      snprintf(buf, sizeof(buf), "\\u%04x", c);
      out += buf;
    } else {
      out += c;
    }
  }
  return out + "\"";
}

/// Compensated sum, as Python's sum() since 3.12: averages then round alike
static double sum(const std::vector<double> &values) {
  double total = 0, lost = 0;
  for (double v : values) {
    const double next = total + v;
    lost += std::fabs(total) >= std::fabs(v) ? (total - next) + v : (v - next) + total;
    total = next;
  }
  return total + lost;
}

static double average(const std::vector<double> &values) { return sum(values) / values.size(); }

/// Average of the values within 1 standard deviation of the mean (Rs232_Comms_v100)
static double trimmed_average(const std::vector<double> &values) {
  const double mean = average(values);
  std::vector<double> squares;
  for (double v : values)
    squares.push_back((v - mean) * (v - mean));
  const double stdev = std::sqrt(sum(squares) / (values.size() - 1));
  std::vector<double> kept;
  for (double v : values) {
    if (mean - stdev <= v && v <= mean + stdev)
      kept.push_back(v);
  }
  return kept.empty() ? mean : average(kept);
}

// ---------------------------------------------------------------- JSON

std::string Reading::json() const {
  std::string out = "{\"name\": " + quoted(this->name);
  if (this->raw)
    out += ", \"raw\": " + integer(*this->raw);
  out += ", \"value\": " + (this->text ? quoted(*this->text) : number(this->value));
  if (!this->unit.empty())
    out += ", \"unit\": " + quoted(this->unit);
  if (this->freq)
    out += ", \"freq\": " + number(*this->freq);
  if (this->is_heater) {
    out += ", \"mode\": " + quoted(this->mode);
    out += ", \"target\": " + (this->target ? number(*this->target) : std::string("null"));
    out += ", \"pwm\": " + (this->pwm ? integer(*this->pwm) : std::string("null"));
  }
  if (this->epoch != 0)
    out += ", \"epoch\": " + integer(this->epoch);
  if (!this->list.empty()) {
    out += this->key == "clouds" ? ", \"cloud_list\": [" : ", \"list\": [";
    for (size_t i = 0; i < this->list.size(); i++) {
      if (i != 0)
        out += ", ";
      out += number(this->list[i]);
    }
    out += "]";
  }
  return out + "}";
}

std::string status_json(const std::vector<Reading> &readings) {
  std::string out = "{";
  for (const auto &reading : readings) {
    if (out.size() > 1)
      out += ", ";
    out += quoted(reading.key) + ": " + reading.json();
  }
  return out + "}";
}

// ---------------------------------------------------------------- calculations

const char *RainLimits::condition(double value) const {
  if (value < this->unknown_below || value > RAIN_UNKNOWN_ABOVE)
    return "unknown";
  // A dry sensor may read exactly the limit (e.g. 3072): that is dry
  if (value >= this->dry)
    return "dry";
  return value >= this->wet ? "wet" : "rain";
}

static double sgn(double value) { return value > 0 ? 1 : (value < 0 ? -1 : 0); }

double adjusted_sky(double sky, double ambient, const std::array<double, 7> &k) {
  const double from_k2 = ambient - k[1] / 10;
  double t67;
  if (std::fabs(from_k2) < 1) {
    t67 = sgn(k[5]) * sgn(from_k2) * std::fabs(from_k2);
  } else {
    t67 = k[5] / 10 * sgn(from_k2) * (std::log(std::fabs(from_k2)) / std::log(10.0) + k[6] / 100);
  }
  const double correction =
      (k[0] / 100) * from_k2 + (k[2] / 100) * std::pow(std::exp(ambient * k[3] / 1000), k[4] / 100) + t67;
  return round_to(sky - correction, 2);
}

// ---------------------------------------------------------------- rain sensor heater

double RainHeater::clamp(double power) const {
  return std::min(std::max({power, this->config.min_power, 0.0}), 100.0);
}

double RainHeater::target_temp(double ambient) const {
  const auto &cfg = this->config;
  if (ambient < cfg.low_temp)
    return cfg.low_temp + cfg.low_delta;
  if (ambient > cfg.high_temp || cfg.high_temp <= cfg.low_temp)
    return ambient + cfg.high_delta;
  return ambient + cfg.low_delta +
         (ambient - cfg.low_temp) * (cfg.high_delta - cfg.low_delta) / (cfg.high_temp - cfg.low_temp);
}

double RainHeater::step(double difference, double period) {
  // temperature difference > degC, power change in % for a 10 second read cycle
  static const double STEPS[][2] = {{8, 40}, {4, 20}, {3, 10}, {2, 6}, {1, 4}, {0.5, 2}, {0.3, 1}};
  for (const auto &row : STEPS) {
    if (std::fabs(difference) > row[0])
      return row[1] * period / 10;
  }
  return 0;
}

void RainHeater::set_state_(State state) {
  static const char *const NAMES[] = {"normal", "impulse", "impulse_hold", "no_data"};
  this->state_ = state;
  this->mode = NAMES[static_cast<uint8_t>(state)];
}

void RainHeater::regulate_(double rain_temp, double period) {
  const double difference = rain_temp - *this->target;
  const double change = step(difference, period);
  if (difference > 0) {
    this->power = this->clamp(this->power - change);
  } else if (difference < 0) {
    this->power = this->clamp(this->power + change);
  }
}

void RainHeater::track_wet_(std::optional<double> rain_freq, double now) {
  if (!rain_freq)
    return;
  if (this->config.unknown_below <= *rain_freq && *rain_freq < this->config.dry_threshold &&
      *rain_freq <= RAIN_UNKNOWN_ABOVE) {
    if (!this->wet_since_)
      this->wet_since_ = now;
  } else {
    this->wet_since_.reset();
  }
}

void RainHeater::end_impulse_(double now) {
  this->set_state_(State::NORMAL);
  // another impulse only after another full cycle of wet / rain
  if (this->wet_since_)
    this->wet_since_ = now;
}

double RainHeater::update(std::optional<double> ambient, std::optional<double> rain_temp,
                          std::optional<double> rain_freq, double now) {
  const auto &cfg = this->config;
  const double period = this->last_update_ ? std::min(std::max(now - *this->last_update_, 0.0), 60.0) : 10;
  this->last_update_ = now;

  if (!ambient || !rain_temp) {
    this->set_state_(State::NO_DATA);
    this->target.reset();
    this->power = this->clamp(cfg.min_power);
    return this->power;
  }
  if (this->state_ == State::NO_DATA)
    this->set_state_(State::NORMAL);

  this->track_wet_(rain_freq, now);

  if (this->state_ == State::NORMAL && cfg.impulse_enabled() && this->wet_since_ &&
      now - *this->wet_since_ >= cfg.impulse_cycle) {
    this->set_state_(State::IMPULSE);
    this->phase_since_ = now;
  }

  if (this->state_ == State::IMPULSE) {
    this->target = *ambient + cfg.impulse_temp;
    if (*rain_temp >= *this->target) {
      this->set_state_(State::HOLD);
      this->phase_since_ = now;
    } else if (now - this->phase_since_ >= cfg.impulse_cycle) {
      this->end_impulse_(now);  // never reached the impulse temperature: give up
    } else {
      this->power = 100;
      return this->power;
    }
  }

  if (this->state_ == State::HOLD) {
    if (now - this->phase_since_ >= cfg.impulse_duration) {
      this->end_impulse_(now);
    } else {
      this->target = *ambient + cfg.impulse_temp;
    }
  }

  if (this->state_ == State::NORMAL)
    this->target = this->target_temp(*ambient);

  this->regulate_(*rain_temp, period);
  return this->power;
}

// ---------------------------------------------------------------- decoder

/// Add a reading, or replace the one with the same key. Impossible values are dropped.
static void put(std::vector<Reading> &result, Reading reading) {
  if (!std::isfinite(reading.value))
    return;
  for (auto &r : result) {
    if (r.key == reading.key) {
      r = std::move(reading);
      return;
    }
  }
  result.push_back(std::move(reading));
}

static Reading make(const char *key, const char *name, const char *unit, double value,
                    std::optional<int64_t> raw = {}) {
  Reading r;
  r.key = key;
  r.name = name;
  r.unit = unit;
  r.value = value;
  r.raw = raw;
  return r;
}

std::optional<double> Decoder::ntc_(int64_t raw, double pull_up, double at25, double beta) {
  raw = std::clamp<int64_t>(raw, 1, 1022);
  const double ratio = pull_up / (1023.0 / raw - 1) / at25;
  // Constants that make no sense
  if (!std::isfinite(ratio) || ratio <= 0 || beta == 0)
    return {};
  return round_to(1 / (std::log(ratio) / beta + 1 / (ABS_ZERO + 25)) - ABS_ZERO, 1);
}

bool Decoder::set_rh_temp_(double value, uint32_t now_s) {
  this->rh_valid_ = value >= RH_TEMP_MIN && value <= RH_TEMP_MAX;
  if (this->rh_valid_) {
    this->rh_temp_ = Timed{value, now_s};
  } else {
    this->rh_temp_.reset();
  }
  return this->rh_valid_;
}

std::optional<double> Decoder::ambient_temp(uint32_t now_s) const {
  for (const auto &reading : {this->rh_temp_, this->ir_temp_}) {
    if (reading && now_s - reading->at <= AMBIENT_MAX_AGE)
      return reading->value;
  }
  return {};
}

void Decoder::constants_(const uint8_t *raw, std::vector<Reading> &result) {
  auto word = [raw](int i) { return 256.0 * raw[2 * i] + raw[2 * i + 1]; };
  this->zener_voltage_ = word(0) / 100;
  this->ldr_pull_up_ = word(2) / 10;
  this->rain_beta_ = word(3);
  this->rain_at25_ = word(4) / 10;
  this->rain_pull_up_ = word(5) / 10;
  this->constants_read = true;
  put(result, make("zener_voltage", "Zener Constant", "", this->zener_voltage_));
  put(result, make("ldr_max_resistance", "LDR Max Resistance", "", word(1)));
  put(result, make("ldr_pull_up_resistance", "LDR Pull Up Resistance", "", this->ldr_pull_up_));
  put(result, make("rain_beta", "Rain Beta", "", this->rain_beta_));
  put(result, make("rain_res_at_25", "Rain Resistance at 25C", "", this->rain_at25_));
  put(result, make("rain_pull_up_resistance", "Rain Pull Up Resistance", "", this->rain_pull_up_));
}

void Decoder::process(const uint8_t *block, uint32_t now_s, std::vector<Reading> &result) {
  if (block[1] == 'M') {
    this->constants_(block + 2, result);  // binary
    return;
  }
  for (size_t i = 1; i < BLOCK_SIZE; i++) {
    if (block[i] >= 0x80)
      return;  // not ASCII: damaged
  }
  const std::string body(reinterpret_cast<const char *>(block) + 2, BLOCK_SIZE - 2);

  if (block[1] == 'K') {
    Reading r = make("serial", "Serial Number", "", 0);
    r.text = strip(body.substr(0, 12), true);
    put(result, std::move(r));
    return;
  }
  if (block[1] == 'V') {
    // "5.89" or "589"; some units end the block with a NUL
    const std::string text = strip(body, true);
    double version;
    if (text.find('.') != std::string::npos) {
      char *end = nullptr;
      version = strtod(text.c_str(), &end);
      if (end == text.c_str() || *end != '\0')
        return;
    } else {
      const auto raw = parse_int(text);
      if (!raw)
        return;
      version = *raw / 100.0;
    }
    put(result, make("version", "FW Version", "", version));
    return;
  }

  // hh and th: the high resolution RH sensor
  const bool high_res = (block[1] == 'h' || block[1] == 't') && block[2] == 'h';
  const auto parsed = parse_int(high_res ? body.substr(1) : body);
  if (!parsed)
    return;
  const int64_t raw = *parsed;

  switch (block[1]) {
    case '1':
      put(result, make("skyir", "Sky IR Temp", "degC", round_to(raw / 100.0, 2), raw));
      break;
    case '2':
      this->ir_temp_ = Timed{raw / 100.0, now_s};
      put(result, make("ambir", "Ambient IR Temp", "degC", round_to(raw / 100.0, 2), raw));
      break;
    case '3': {
      const auto temp = ntc_(raw, AMB_PULL_UP, AMB_AT25, AMB_BETA);
      if (temp && *temp >= -40)  // below: not fitted
        put(result, make("ntc_temp", "NTC Ambient Temp", "degC", *temp, raw));
      break;
    }
    case '4': {
      // With the new light sensor (block 8) this one is synthesized
      if (this->has8_)
        break;
      const int64_t limited = std::clamp<int64_t>(raw, 1, 1022);
      put(result, make("light", "Ambient Light", "kOhm", round_to(this->ldr_pull_up_ / (1023.0 / limited - 1), 1),
                       limited));
      break;
    }
    case '5': {
      if (raw <= 0 || raw >= RAIN_NTC_OPEN_RAW)
        break;
      const auto temp = ntc_(raw, this->rain_pull_up_, this->rain_at25_, this->rain_beta_);
      if (temp && *temp <= RAIN_NTC_MAX)
        put(result, make("rain_temp", "Rain Sensor NTC Temperature", "degC", *temp, raw));
      break;
    }
    case '6':
      if (raw != 0)
        put(result, make("zvolt", "Zener Voltage", "V", round_to(1023 * this->zener_voltage_ / raw, 3), raw));
      break;
    case '8': {
      this->has8_ = true;
      if (raw <= 0)
        break;
      double mpsas = this->config_.sqm_reference - 2.5 * std::log10(250000.0 / raw);
      if (const auto ambient = this->ambient_temp(now_s))
        mpsas = (mpsas - 0.042) + 0.00212 * *ambient;
      put(result, make("mpsas", "SQM", "mpsas", round_to(mpsas, 1), raw));
      break;
    }
    case 'h':
      if (!this->rh_valid_ || (!high_res && raw == 100))  // 100: sensor error
        break;
      put(result, make("hum", "Humidity", "%",
                       round_to(std::clamp(raw * 125.0 / (high_res ? 65536 : 100) - 6, 0.0, 100.0), 1), raw));
      break;
    case 't': {
      double temp = high_res ? raw * 175.72 / 65536 - 46.85 : raw * 1.7572 - 46.85;
      if (!high_res && raw == 100)
        temp = -999;  // sensor error
      if (this->set_rh_temp_(temp, now_s))
        put(result, make("hum_temp", "Temperature at Humidity Sensor", "degC", round_to(temp, 1), raw));
      break;
    }
    case 'p': {
      // The protocol document says raw / 16 is in Pa, but on real units it is in hPa
      const double pressure = raw / 16.0;
      put(result, make("abspress", "Absolute Pressure", "hPa", round_to(pressure, 1), raw));
      if (const auto ambient = this->ambient_temp(now_s)) {
        const double column = 0.0065 * this->config_.elevation;
        const double relative = pressure * std::pow(1 - column / (*ambient + column + ABS_ZERO), -5.275);
        put(result, make("relpress", "Relative Pressure", "hPa", round_to(relative, 1), raw));
      }
      break;
    }
    case 'Q':
      put(result, make("pwm", "PWM Level", "%", round_to(raw * 100 / 1023.0, 1), raw));
      break;
    case 'q': {
      // 1/100 degC, sent unsigned: two's complement below 0
      const int64_t value = raw >= 32768 ? raw - 65536 : raw;
      put(result, make("atm_temp", "Temperature at Atm Press Sensor", "degC", round_to(value / 100.0, 1), raw));
      break;
    }
    case 'R':
      put(result, make("rain_freq", "Rain Sensor Frequency", "Hz", raw));
      break;
    case 'w':
      put(result, make("wind", "Wind Speed", "km/h",
                       round_to(this->config_.black_anemometer && raw != 0 ? raw * 0.84 + 3 : raw, 1), raw));
      break;
    default:
      break;
  }
}

// ---------------------------------------------------------------- poller

Poller::Poller(const Config &config, Host *host) : config_(config), host_(host), decoder_(this->config_) {
  if (this->config_.heater)
    this->heater_.emplace(*this->config_.heater);
}

static std::string pwm_command(double power) {
  char buf[8];
  // nearbyint: to even, as Python
  snprintf(buf, sizeof(buf), "P%04d!", static_cast<int>(std::nearbyint(std::clamp(power, 0.0, 100.0) * 1023 / 100)));
  return buf;
}

std::string Poller::heater_minimum_command() const {
  return this->heater_ ? pwm_command(this->heater_->config.min_power) : "";
}

void Poller::request_stop() { this->stop_requested_ = true; }

void Poller::tick(uint32_t now_ms) {
  if (!this->started_) {
    this->started_ = true;
    this->last_tick_ = now_ms;
  }
  // 64 bit time: millis() wraps after 49 days
  this->now_ += static_cast<uint32_t>(now_ms - this->last_tick_);
  this->last_tick_ = now_ms;

  if (this->phase_ == Phase::STOPPED)
    return;
  if (this->stop_requested_ && this->phase_ != Phase::STOPPING) {
    if (!this->heater_) {
      this->phase_ = Phase::STOPPED;
      return;
    }
    // Let a reply that is coming in finish, but not for long
    if (this->waiting_ && !this->recovering_ && this->now_ - this->sent_at_ < STOP_WAIT_MS) {
      this->receive_();
      if (this->waiting_)
        return;
    }
    this->phase_ = Phase::STOPPING;
    this->recovering_ = false;
    this->send_(this->heater_minimum_command());
    return;
  }

  if (this->waiting_) {
    this->receive_();
    return;
  }
  if (this->phase_ == Phase::STARTUP_DELAY && this->now_ - this->phase_since_ >= STARTUP_DELAY_MS) {
    this->run_(Phase::RESET);
  } else if (this->phase_ == Phase::IDLE && this->now_ - this->cycle_started_ >= this->config_.interval_ms) {
    this->begin_cycle_();
  }
}

void Poller::transmit_(const std::string &command) {
  uint8_t stale[32];
  while (this->host_->serial_read(stale, sizeof(stale)) > 0) {
  }
  this->buffer_.clear();
  this->host_->serial_write(reinterpret_cast<const uint8_t *>(command.data()), command.size());
  this->waiting_ = true;
  this->sent_at_ = this->now_;
}

void Poller::send_(const std::string &command) {
  this->result_.clear();
  this->transmit_(command);
}

/// Take in what has arrived: blocks of 15 bytes, up to the handshake block. After a lost
/// or extra byte, the block boundaries are found again from the next '!'.
void Poller::receive_() {
  uint8_t chunk[64];
  size_t len;
  while ((len = this->host_->serial_read(chunk, sizeof(chunk))) > 0) {
    for (size_t i = 0; i < len; i++) {
      this->buffer_.push_back(chunk[i]);
      if (this->buffer_.front() != BANG) {
        this->buffer_.clear();
        continue;
      }
      while (this->buffer_.size() >= BLOCK_SIZE) {
        auto &buf = this->buffer_;
        if (buf[1] == HANDSHAKE) {
          this->complete_(true);
          return;
        }
        // M and m are binary, and may hold a '!'
        const auto inner = std::find(buf.begin() + 1, buf.end(), BANG);
        if (inner != buf.end() && buf[1] != 'M' && buf[1] != 'm') {
          buf.erase(buf.begin(), inner);  // a byte was lost: this runs into the next block
          break;
        }
        if (!this->recovering_)
          this->decoder_.process(buf.data(), this->seconds_(), this->result_);
        buf.clear();
      }
    }
  }
  const uint32_t timeout = this->phase_ == Phase::STOPPING ? STOP_REPLY_MS : REPLY_TIMEOUT_MS;
  if (this->now_ - this->sent_at_ >= timeout)
    this->complete_(false);
}

void Poller::complete_(bool clean) {
  this->waiting_ = false;
  if (this->phase_ == Phase::STOPPING) {
    this->phase_ = Phase::STOPPED;
    return;
  }
  if (this->recovering_) {
    this->recovering_ = false;
    this->handle_(this->phase_, false);
    return;
  }
  // With the new light sensor, the LDR value is synthesized
  if (this->find_("mpsas") != nullptr) {
    std::erase_if(this->result_, [](const Reading &r) { return r.key == "light"; });
  }
  this->host_->on_reply(clean);
  if (!clean && this->phase_ != Phase::RESET) {
    // z! resets the device's RS232 buffers, so the next command starts clean
    this->recovering_ = true;
    this->transmit_("z!");
    return;
  }
  this->handle_(this->phase_, clean);
}

const Reading *Poller::find_(const char *key) const {
  for (const auto &r : this->result_) {
    if (r.key == key)
      return &r;
  }
  return nullptr;
}

void Poller::run_(Phase phase) {
  this->phase_ = phase;
  switch (phase) {
    case Phase::RESET:
      this->send_("z!");
      break;
    case Phase::SERIAL:
      this->send_("K!");
      break;
    case Phase::VERSION:
      this->send_("B!");
      break;
    case Phase::CONSTANTS:
      this->send_("M!");
      break;
    case Phase::HEATER_READ:
      this->send_("Q!");
      break;
    default:
      break;
  }
}

/// The reply to the command of a phase is complete (or timed out): use it, go on
void Poller::handle_(Phase phase, bool replied) {
  switch (phase) {
    case Phase::RESET:
      this->run_(Phase::SERIAL);
      return;
    case Phase::SERIAL:
    case Phase::VERSION: {
      const bool is_serial = phase == Phase::SERIAL;
      const Reading *reading = this->find_(is_serial ? "serial" : "version");
      bool &known = is_serial ? this->serial_known_ : this->version_known_;
      if (reading != nullptr)
        this->host_->on_static(*reading);
      known = replied || reading != nullptr;
      if (is_serial && (this->startup_ || !this->version_known_)) {
        this->run_(Phase::VERSION);
      } else if (!this->constants_known_) {
        this->run_(Phase::CONSTANTS);
      } else {
        this->next_poll_();
      }
      return;
    }
    case Phase::CONSTANTS:
      // A reply without constants: firmware before 3.xx, the defaults apply
      if (this->decoder_.constants_read) {
        for (const auto &reading : this->result_)
          this->host_->on_static(reading);
        this->constants_known_ = true;
        this->host_->on_message("Electrical constants read from the device");
      } else if (replied) {
        this->constants_known_ = true;
        this->host_->on_message("The device does not report its electrical constants: using the defaults");
      } else if (!this->constants_failed_) {
        this->constants_failed_ = true;
        this->host_->on_message("Could not read the electrical constants: retrying every cycle");
      }
      if (!this->startup_) {
        this->next_poll_();
      } else if (this->heater_) {
        this->run_(Phase::HEATER_READ);
      } else {
        this->begin_cycle_();
      }
      return;
    case Phase::HEATER_READ:
      // carry on from the device's current heater power
      if (const Reading *pwm = this->find_("pwm"))
        this->heater_->power = this->heater_->clamp(pwm->value);
      this->begin_cycle_();
      return;
    case Phase::POLL: {
      const size_t index = this->poll_index_ % POLLED;
      this->track_reply_(index, replied);
      const int64_t epoch = this->host_->epoch();
      for (auto &reading : this->result_) {
        if (reading.text)
          continue;
        reading.epoch = epoch;
        this->lists_[reading.key].push_back(reading.value);
        put(this->last_, reading);
      }
      this->poll_index_++;
      this->next_poll_();
      return;
    }
    case Phase::HEATER_SET: {
      Reading r = make("heater", "Rain Sensor Heater", "%", round_to(this->heater_->power, 1));
      r.is_heater = true;
      r.mode = this->heater_->mode;
      if (this->heater_->target)
        r.target = round_to(*this->heater_->target, 1);
      if (const Reading *pwm = this->find_("pwm"))
        r.pwm = pwm->raw;
      r.epoch = this->host_->epoch();
      this->add_(std::move(r));
      this->finish_cycle_();
      return;
    }
    default:
      return;
  }
}

void Poller::begin_cycle_() {
  this->startup_ = false;
  this->cycle_started_ = this->now_;
  this->last_.clear();
  this->poll_index_ = 0;
  this->poll_replied_ = false;
  for (auto &left : this->skip_) {
    if (left > 0)
      left--;
  }
  // What the startup could not read, e.g. as the unit was still starting itself
  if (!this->serial_known_) {
    this->run_(Phase::SERIAL);
  } else if (!this->version_known_) {
    this->run_(Phase::VERSION);
  } else if (!this->constants_known_) {
    this->run_(Phase::CONSTANTS);
  } else {
    this->next_poll_();
  }
}

void Poller::next_poll_() {
  this->phase_ = Phase::POLL;
  for (; this->poll_index_ < POLL_ROUNDS * POLLED; this->poll_index_++) {
    const size_t index = this->poll_index_ % POLLED;
    if (this->skip_[index] > 0 || (this->poll_replied_ && this->timeouts_[index] >= MAX_TIMEOUTS))
      continue;
    this->send_(POLL_COMMANDS[index].command);
    return;
  }
  this->end_poll_();
}

void Poller::track_reply_(size_t index, bool replied) {
  if (replied) {
    this->timeouts_[index] = 0;
    this->poll_replied_ = true;
  } else if (this->timeouts_[index] < UINT8_MAX) {
    this->timeouts_[index]++;
  }
}

void Poller::add_(Reading reading) { put(this->last_, std::move(reading)); }

/// Averaged ambient of this cycle: RH sensor, else IR sensor temperature
std::optional<double> Poller::ambient_() const {
  for (const char *key : {"hum_temp", "ambir"}) {
    for (const auto &r : this->last_) {
      if (r.key == key)
        return r.value;
    }
  }
  return this->decoder_.ambient_temp(this->seconds_());
}

void Poller::end_poll_() {
  for (size_t i = 0; i < POLLED; i++) {
    if (this->timeouts_[i] >= MAX_TIMEOUTS && this->poll_replied_) {
      this->host_->on_message(std::string("No reply to '") + POLL_COMMANDS[i].name + "': skipping it for " +
                              integer(SKIP_CYCLES) + " cycles");
      this->skip_[i] = SKIP_CYCLES;
    }
    if (this->skip_[i] > 0)
      this->timeouts_[i] = 0;
  }

  const int64_t epoch = this->host_->epoch();
  std::optional<double> gust, sky, hum, hum_temp, rain_temp, rain_freq, rain_sample;
  for (auto &reading : this->last_) {
    auto &values = this->lists_[reading.key];
    const bool wind = reading.key == "wind";
    if (wind && values.size() > MAX_WIND)
      values.erase(values.begin(), values.end() - MAX_WIND);
    if (values.size() > 1) {
      reading.value = round_to(wind ? average(values) : trimmed_average(values), 2);
      reading.list = values;
    }
    if (wind) {
      gust = *std::max_element(values.begin(), values.end());
      continue;
    }
    if (reading.key == "rain_freq") {
      // The median, not the average: no passing 'wet' between dry and rain
      std::vector<double> sorted = values;
      std::sort(sorted.begin(), sorted.end());
      rain_sample = sorted[(sorted.size() - 1) / 2];
      rain_freq = reading.value;
    } else if (reading.key == "skyir") {
      sky = reading.value;
    } else if (reading.key == "hum") {
      hum = reading.value;
    } else if (reading.key == "hum_temp") {
      hum_temp = reading.value;
    } else if (reading.key == "rain_temp") {
      rain_temp = reading.value;
    }
    values.clear();
  }

  auto derived = [epoch](const char *key, const char *name, const char *unit, double value) {
    Reading r = make(key, name, unit, value);
    r.epoch = epoch;
    return r;
  };
  const auto ambient = this->ambient_();

  if (gust)
    this->add_(derived("gust", "Wind Gust", "km/h", *gust));

  if (this->config_.rain_limits && rain_sample) {
    Reading r = derived("rain_state", "Rain Condition", "", 0);
    r.text = this->config_.rain_limits->condition(*rain_sample);
    r.freq = rain_sample;
    this->add_(std::move(r));
  }

  if (sky && ambient) {
    const double corrected = adjusted_sky(*sky, *ambient, this->config_.sky_model);
    if (std::isfinite(corrected))
      this->clouds_.push_back(corrected);
  }
  if (this->clouds_.size() > MAX_CLOUDS)
    this->clouds_.erase(this->clouds_.begin(), this->clouds_.end() - MAX_CLOUDS);
  if (sky && !this->clouds_.empty()) {
    Reading r = derived("clouds", "Clouds", "degC", round_to(average(this->clouds_), 1));
    r.list = this->clouds_;
    this->add_(std::move(r));
  }

  if (hum && hum_temp && *hum > 0) {
    const double hum_part = std::log(*hum / 100);
    const double temp_part = 17.625 * *hum_temp / (243.04 + *hum_temp);
    const double dew = round_to(243.04 * (hum_part + temp_part) / (17.625 - hum_part - temp_part), 1);
    this->add_(derived("dewpt", "Dew Point", "degC", dew));
    this->add_(derived("dew_delta", "Dew Delta", "degC", round_to(*hum_temp - dew, 1)));
  }

  if (!this->heater_) {
    this->finish_cycle_();
    return;
  }
  // Without the constants, the rain sensor temperature may be wrong
  if (!this->constants_known_)
    rain_temp.reset();
  const double power = this->heater_->update(ambient, rain_temp, rain_freq, this->now_ / 1000.0);
  this->phase_ = Phase::HEATER_SET;
  this->send_(pwm_command(power));
}

void Poller::finish_cycle_() {
  this->phase_ = Phase::IDLE;
  this->host_->on_cycle(std::move(this->last_));
  this->last_.clear();
}

}  // namespace esphome::cloudwatcher
