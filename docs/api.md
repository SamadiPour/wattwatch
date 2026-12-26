# MQTT and HTTP API

## MQTT

`base` = `mqtt.base_topic` (default `wattwatch`), `<device>` = the `[[devices]]` name (or the stick id).

| Topic | Retained | Payload |
|---|---|---|
| `<base>/status` | yes | `online` / `offline` (last will) |
| `<base>/<device>/state` | `mqtt.retain` | The latest reading, every key present (`null` = no data yet) |
| `<base>/<device>/status` | `mqtt.retain` | Health: stick, cloud relay, reading age, counters. `transport` is `wifi` or `ble`; over Bluetooth `stick_connected` and `stick_signal` are about that connection and `link_error` says why there is none |
| `<base>/<device>/availability` | `mqtt.retain` | `online` while the stick or a Bluetooth relay is connected and readings are fresh |
| `<base>/<device>/event` | no | `{"kind", "message", "severity", ...}`: the events listed under HTTP below |
| `<base>/<device>/cloud_mode/set` | | Only with `mqtt.cloud_mode_control`: `off`, `readonly` or `mirror` |
| `<discovery_prefix>/device/wattwatch_<device>/config` | yes | Home Assistant device discovery |

State example (abridged):

```json
{"ts": 1767225600.0, "source": "poll", "grid_voltage": 230.1, "grid_power": 640, "load_power": 600,
 "battery_voltage": 52.8, "battery_soc": 95, "battery_power": 0, "pv_total_power": 0,
 "output_energy_total": 120.5, "inverter_state": "grid_mode", "charge_stage": "float",
 "faults": "none", "alarms": "none", "problem": false, "operating_mode": "UPS"}
```

`source` is `poll` (wattwatch's read), `upload` (the stick's own 5-minute upload) or `cloud` (an answer to the
cloud's request, e.g. the app's Refresh) or `relay` (a [Bluetooth relay](relay.md)). Keys: [`protocol/registers.py`](../src/wattwatch/protocol/registers.py).

Status example:

```json
{"device": "inverter", "connected": true, "stick_connected": true, "relay": null, "cloud_mode": "readonly",
 "cloud": {"state": "connected", "error": null, "host": "iot-broker-eur.ifpserver.com"},
 "reading_age": 4.2, "polls_ok": 120, "polls_failed": 0, "readings_dropped": 0, "stick_signal": -60,
 "to_cloud": 25, "from_cloud": 3, "dropped": 0, "kept_local": 120, "local_replies": 0}
```

`connected` is true while the stick or a Bluetooth relay is connected. `relay` is `null` without `[relay]`, else
its health: `online`, `inverter` (linked over Bluetooth), `seen_age`, `ble_rssi`, `wifi_rssi`, `queued`, `lost`,
`missed`, `readings`, `late`, `uptime`, `fw`, ...

## HTTP

Enable with `[web]`; the dashboard is at `/`. JSON everywhere. Times are epoch seconds. Range parameters:
`from`, `to` (epoch) or `hours` (back from now).

Reads need no token unless `web.auth = "all"`. The one change (marked ✎) needs `Authorization: Bearer <token>`
(or `?token=`); with no token set, only a server listening on loopback accepts it, and only for requests that
did not come through a reverse proxy. Nothing in this API can change the inverter.

| Method | Path | Returns |
|---|---|---|
| GET | `/healthz` | 200 while every inverter's stick or relay is connected and readings are fresh, else 503; `{ok, devices: [status]}` |
| GET | `/metrics` | Prometheus text: `wattwatch_<key>{device="..."}` for every numeric reading, plus `wattwatch_stick_connected`, `wattwatch_cloud_connected`, `wattwatch_reading_age_seconds`, `wattwatch_relay_*`, counters |
| GET | `/api/v1/overview` | Version, start time, devices, stick server, cloud and poll settings, storage, outputs, alert settings and rules with their state (no secrets) |
| GET | `/api/v1/auth` | `{auth, token_set, changes_allowed}` |
| GET | `/api/v1/registers` | Every reading key: name, register address, unit, kind, decimals, group (`measurement`, `energy`, `setting`) |
| GET | `/api/v1/stats` | Database row counts, size, first and last reading |
| GET | `/api/v1/devices` | Every inverter, connected or known from the database: `{id, status, reading, stick_id, connected, last_ok, poll, ...}` |
| GET | `/api/v1/devices/{id}` | One inverter |
| GET | `/api/v1/devices/{id}/now` | Latest reading (live, else the last stored one), its age and the status |
| GET | `/api/v1/devices/{id}/history` | Bucketed history: `fields=grid_power,load_power,...`, `points` (≤ 5000); each row has `t`, `n` and per field the average, `_min` and `_max`; `bucket` size and `source` (`samples` or `hourly`) |
| GET | `/api/v1/devices/{id}/samples` | Raw readings in a range (`limit` ≤ 20000) |
| GET | `/api/v1/devices/{id}/daily` | Per local day: energy, battery in and out, time without grid, extremes (`days` ≤ 3660); see [storage.md](storage.md#energy) |
| GET | `/api/v1/devices/{id}/events`, `/api/v1/events` | Events: `limit`, `severity` (minimum), `kinds=a,b`, `from`, `to`, `device` (`wattwatch` for its own) |
| GET | `/api/v1/events/kinds` | Event kinds and counts |
| GET | `/api/v1/devices/{id}/config` | The inverter's settings: latest and history (one entry per change), and `bms_full_capacity`, the last full capacity (Ah) the inverter reported for the battery, however old |
| GET | `/api/v1/devices/{id}/cloud` | Cloud relay: mode, config mode, state, error, host, counters |
| GET | `/api/v1/devices/{id}/raw` | Every register word seen (address, value, source, age, the reading key it feeds) and the stored raw messages between the stick, wattwatch and the cloud (`frames`, `kinds`, `direction`, `from`, `to`) |
| POST ✎ | `/api/v1/devices/{id}/read` | `{"what": "live" \| "counters" \| "settings" \| "all"}`: read now (reads only); 409 while the stick is not connected |
| PUT ✎ | `/api/v1/sinks/{name}` | `{"enabled": true \| false}`: switch an output (`mqtt`, `influxdb`) on or off; remembered |
| PUT ✎ | `/api/v1/devices/{id}/cloud` | `{"mode": "off" \| "readonly" \| "mirror"}`: changes wattwatch's relay, never the inverter. 409 while the stick is not connected |
| POST | `/api/v1/relay` | A Bluetooth relay's readings; only with `relay.token`. Format: [relay.md](relay.md#the-protocol) |
| GET | `/api/v1/relay/firmware` | The relay's firmware (`relay.firmware`); only with `relay.token` |
| GET | `/api/v1/export` | Download: `format=csv\|jsonl\|json\|influx`, `table=samples\|events\|daily\|settings`, `device`, range, `utc=1` |
| GET | `/api/v1/stream` | Server-Sent Events: `reading`, `status`, `event`; `device=` filters, `topics=` selects. The latest reading of each inverter comes first |

Event kinds: `grid` (lost, back with `outage_s`), `state`, `charge`, `fault`, `alarm` (`active`, `cleared`),
`settings` (`changes`, `old`, `new`; every register of the settings block, unnamed ones as `register 0x41..`),
`alert` (a rule fired, repeated or resolved: `rule`, `state`), `link` (stick connected or not; relay reporting, linked
to the inverter or not), `cloud` (relay up
or down, dropped messages), `guard` (a blocked message, always critical), `app` (wattwatch started, an output
switched). `data.at` holds the inverter's state at the moment of the event.

Readings also carry `firmware_version`, `protocol_version` and `inverter_serial` (as the vendor app shows them)
and `settings_raw` (the settings block's unnamed registers). A reading's `source` is `poll`, `upload`, `cloud`,
`relay` or `replay` (an upload the stick replayed after a disconnect; stored at the time it was taken, never shown as
current).

```bash
curl -s localhost:8080/api/v1/devices/inverter/now | jq '.reading | {grid_power, load_power, battery_soc}'
curl -s "localhost:8080/api/v1/devices/inverter/history?hours=24&points=200&fields=grid_power,battery_soc" | jq '.rows[0]'
curl -s "localhost:8080/api/v1/devices/inverter/daily?days=7" | jq '.[] | {day, grid_import_kwh, grid_off_s}'
curl -N localhost:8080/api/v1/stream?device=inverter
curl -o week.csv "localhost:8080/api/v1/export?format=csv&device=inverter&hours=168"
```
