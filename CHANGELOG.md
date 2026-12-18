# Changelog

## 0.2.0

History and a dashboard, ported from packwatch's.

- Storage: every reading in SQLite (`[storage]`, `data_dir/wattwatch.db`, WAL), one column per register (a
  register added later gets its column on the next start), the inverter's settings stored only when they
  change, hourly summaries that outlive reading retention. Hours follow the local clock, so days split at
  local midnight also in half-hour time zones.
- Energy per hour and day from the inverter's own lifetime counters (grid import, feed-in, output, PV), so the
  totals match the vendor app; battery charge and discharge integrated from battery power; time without grid.
- Events in plain words with the inverter's state at that moment: grid lost and back (with the outage length),
  inverter state, charge stage, faults and alarms, settings changes, stick and cloud relay up and down.
  Fault and alarm alerts now come from these events (same wording).
- Web dashboard (`[web]`): live power flow, tiles, charts from 1 hour to a year with grid outages shaded, a
  table view, daily and monthly energy, events, the inverter's settings and their history, the cloud relay
  switch, exports, light and dark themes. Plain JavaScript, no external requests.
- REST API: overview, history, samples, daily energy, events, settings history, registers, exports (CSV, JSON,
  JSON Lines, InfluxDB line protocol) and a Server-Sent Events stream. `/api/v1/devices` keeps its shape.
  `web.auth` (`changes`, `all`, `none`) and `web.cors`; with no token only a loopback listener accepts changes.
- Command line: `wattwatch export` and `wattwatch db info|backup|prune|vacuum|rollup`.
- `scripts/dev_dashboard.py` runs the dashboard against a simulated inverter with made-up history.
- The Home Assistant integration keeps storage off (Home Assistant's recorder has the history).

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
