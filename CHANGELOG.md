# Changelog

## 0.1.0

First release.

- Built-in TLS MQTT server for the WattSeek Wi-Fi stick; the stick's login is learned from its connection and
  kept in memory only.
- Cloud relay modes `off`, `readonly` and `mirror`, switchable at runtime; wattwatch's own reads never reach the
  cloud; periodic uploads are held while the cloud is unreachable; startup requests are answered locally when
  the cloud does not answer.
- Reads every 30 s (energy counters every 5 min, settings every 15 min, all read-only); decoding of grid, load,
  output, battery, BMS, PV, energy counters, temperatures, state, charge stage, faults, alarms and settings.
- Read-only guard on every message wattwatch sends; no write code anywhere.
- MQTT with Home Assistant device discovery, Prometheus `/metrics`, REST API, alerts (Telegram, ntfy, webhook).
- Home Assistant custom integration (HACS) that runs wattwatch inside Home Assistant.
- Docker image (amd64, arm64).
- Checked on hardware against the vendor cloud's own values; BMS temperature is in 0.1 °C.
