# MQTT and HTTP API

## MQTT

`base` = `mqtt.base_topic` (default `wattwatch`), `<device>` = the `[[devices]]` name (or the stick id).

| Topic | Retained | Payload |
|---|---|---|
| `<base>/status` | yes | `online` / `offline` (last will) |
| `<base>/<device>/state` | `mqtt.retain` | The latest reading, every key present (`null` = no data yet) |
| `<base>/<device>/status` | `mqtt.retain` | Health: stick, cloud relay, reading age, counters |
| `<base>/<device>/availability` | `mqtt.retain` | `online` while the stick is connected and readings are fresh |
| `<base>/<device>/event` | no | `{"kind", "message", ...}`: cloud messages dropped, local answers, guard blocks |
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
cloud's request, e.g. the app's Refresh). Keys: [`protocol/registers.py`](../src/wattwatch/protocol/registers.py).

Status example:

```json
{"device": "inverter", "stick_connected": true, "cloud_mode": "readonly",
 "cloud": {"state": "connected", "error": null, "host": "iot-broker-eur.ifpserver.com"},
 "reading_age": 4.2, "polls_ok": 120, "polls_failed": 0, "stick_signal": -60,
 "to_cloud": 25, "from_cloud": 3, "dropped": 0, "kept_local": 120, "local_replies": 0}
```

## HTTP

Enable with `[web]`. JSON unless noted.

| Request | Answer |
|---|---|
| `GET /api/v1/devices` | Every device: `{id, status, reading}` |
| `GET /api/v1/devices/<id>` | One device |
| `GET /healthz` | 200 while every stick is connected and readings are fresh, else 503 |
| `GET /metrics` | Prometheus text: `wattwatch_<key>{device="..."}` for every numeric reading, plus `wattwatch_stick_connected`, `wattwatch_cloud_connected`, `wattwatch_reading_age_seconds`, counters |
| `PUT /api/v1/devices/<id>/cloud` `{"mode": "off"}` | Changes the cloud relay mode. Needs `Authorization: Bearer <web.token>` |
