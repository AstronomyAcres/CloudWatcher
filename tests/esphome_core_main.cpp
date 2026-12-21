// Runs the ESPHome component's core with simulated time, for test_esphome_core.py.
// stdin: the settings on one line, then one reply line ( hex ) for every command.
// stdout: "W <hex>" for a command, "S|P <key> <json>" for static / cycle readings,
// "C" at the end of a cycle.
#include <cstdio>
#include <iostream>
#include <sstream>

#include "../esphome/components/cloudwatcher/cw_core.h"

using namespace esphome::cloudwatcher;

class TestHost : public Host {
 public:
  void serial_write(const uint8_t *data, size_t len) override {
    printf("W ");
    for (size_t i = 0; i < len; i++)
      printf("%02x", data[i]);
    printf("\n");
    fflush(stdout);
    std::string line;
    std::getline(std::cin, line);
    for (size_t i = 0; i + 1 < line.size(); i += 2)
      this->rx.push_back(static_cast<uint8_t>(std::stoi(line.substr(i, 2), nullptr, 16)));
  }
  size_t serial_read(uint8_t *data, size_t len) override {
    size_t n = 0;
    // a few bytes at a time, as they would arrive
    while (n < len && n < 7 && !this->rx.empty()) {
      data[n++] = this->rx.front();
      this->rx.erase(this->rx.begin());
    }
    return n;
  }
  int64_t epoch() override { return 1797819365; }
  void on_static(const Reading &r) override { printf("S %s %s\n", r.key.c_str(), r.json().c_str()); }
  void on_cycle(std::vector<Reading> &&readings) override {
    for (const auto &r : readings)
      printf("P %s %s\n", r.key.c_str(), r.json().c_str());
    printf("P status %s\nC\n", status_json(readings).c_str());
    this->cycles++;
  }
  void on_reply(bool replied) override {}
  void on_message(const std::string &message) override {}

  std::vector<uint8_t> rx;
  int cycles{0};
};

int main() {
  std::string line;
  std::getline(std::cin, line);
  std::istringstream in(line);
  Config cfg;
  int cycles, black, limits, heater;
  RainLimits rain;
  HeaterConfig h;
  uint32_t now;  // where millis() starts
  in >> cycles >> now >> cfg.elevation >> cfg.interval_ms >> black >> cfg.sqm_reference;
  for (auto &k : cfg.sky_model)
    in >> k;
  in >> limits >> rain.dry >> rain.wet >> rain.unknown_below >> heater >> h.low_temp >> h.low_delta >> h.high_temp >>
      h.high_delta >> h.min_power >> h.impulse_temp >> h.impulse_duration >> h.impulse_cycle;
  if (!in) {
    fprintf(stderr, "bad settings\n");
    return 1;
  }
  cfg.black_anemometer = black != 0;
  cfg.rain_limits.reset();
  if (limits)
    cfg.rain_limits = rain;
  if (heater) {
    h.dry_threshold = rain.dry;
    h.unknown_below = rain.unknown_below;
    cfg.heater = h;
  }
  TestHost host;
  Poller poller(cfg, &host);
  while (host.cycles < cycles) {
    poller.tick(now);
    now += 10;
  }
  poller.request_stop();
  for (int i = 0; i < 1000 && !poller.stopped(); i++) {
    poller.tick(now);
    now += 10;
  }
  printf("%s\n", poller.stopped() ? "END" : "NOT STOPPED");
  return 0;
}
