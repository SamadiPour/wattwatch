# Configuration

One TOML file: `wattwatch run -c wattwatch.toml` (or `$WATTWATCH_CONFIG`). `wattwatch config` prints a
commented example with every setting and its default ([`examples/wattwatch.example.toml`](../examples/wattwatch.example.toml)).
`"${NAME}"` anywhere in a string is replaced by the environment variable `NAME`, so passwords and tokens can
stay out of the file. Unknown settings are an error.

| Section | Setting | Default | Meaning |
|---|---|---|---|
| | `data_dir` | `./data` | Where `state.json` (the inverter id from registration, the stick's last registration, runtime cloud mode; never credentials) and the database live |
| | `log_level` | `info` | `debug` shows every relay decision |
| `[server]` | `listen` | `0.0.0.0:8883` | Where the stick connects. The stick always uses TLS on 8883 |
| | `tls` | `true` | `false` only for testing with a simulated stick |
| | `certfile`, `keyfile` | | Any certificate: the stick does not check it. `wattwatch run` creates a self-signed one if the files do not exist |
| | `allow_from` | `[]` | IPs or CIDRs that may connect; empty = anyone. Set it to the stick's address |
| | `behind_edge` | `false` | The stick comes through `wattwatch edge`, which keeps its connection open across restarts ([stick.md](stick.md#4-updates-without-dropping-the-stick-the-edge)). Then `tls = false` and a `listen` only the edge can reach |
| `[cloud]` | `mode` | `off` | `off`, `readonly` or `mirror` ([docs/stick.md](stick.md#3-cloud-relay-off-read-only-or-mirror)) |
| | `host`, `port` | `iot-broker-eur.ifpserver.com`, `8883` | The stick's broker (EU region) |
| | `resolver` | | A DNS server to ask directly for the real broker, when your override is not scoped to the stick |
| | `verify_tls` | `true` | wattwatch checks the cloud's certificate |
| | `buffer_uploads` | `288` | Periodic uploads held while the cloud is unreachable (a day at 5 min) |
| `[poll]` | `interval` | `30` | Seconds between reads of the live values; `0` = only the stick's own uploads |
| | `medium_every` | `300` | Energy counters, temperatures, charge stage |
| | `slow_every` | `900` | Settings (shown read-only) |
| | `settle_seconds` | `10` | Wait after the stick connects before the first read |
| `[storage]` | `enabled` | `true` | History in SQLite: charts, energy, events, exports ([storage.md](storage.md)) |
| | `path` | `wattwatch.db` | Relative to `data_dir` |
| | `sample_interval` | `0` | Keep at most one reading per N seconds; `0` = every reading |
| | `retention_days`, `event_retention_days` | `0`, `0` | Delete readings or events older than this; `0` = never. Hourly summaries always stay |
| | `raw_retention_days` | `3` | Keep the raw messages between the stick, wattwatch and the cloud this long, for debugging (`/api/v1/devices/<id>/raw`); `0` = do not store |
| | `raw_own` | `false` | Store wattwatch's own reads and their answers too (about 5 MB a day) |
| `[relay]` | `enabled` | `false` | Take readings from a Bluetooth relay ([relay.md](relay.md)). Needs `[web]` |
| | `token` | | The relay's own token (not `web.token`): it can post readings and fetch its firmware, nothing else |
| | `device` | the first `[[devices]]` name not on `transport = "ble"`, or `inverter` | The inverter its readings belong to. Not one wattwatch reads over Bluetooth itself: an inverter takes one Bluetooth connection |
| | `interval` | `30` | Seconds between readings of every live value; at least 15 |
| | `settings_every` | `300` | Seconds between reads of the inverter's settings |
| | `firmware` | | A `wattwatch-relay.bin` to offer to relays that run another version |
| `[[devices]]` | `stick_id`, `name` | `*`, the stick id | Names an inverter for topics and entity ids. If any are listed, sticks that match none are refused |
| | `transport`, `address` | `wifi` | `ble`: read this inverter over Bluetooth, at this address or name ([bluetooth.md](bluetooth.md)). When every inverter listed is `ble`, `[server]` stays closed |
| | `interval` | `poll.interval` | Seconds between reads of this inverter's live values. Over Bluetooth 30 when `poll.interval` is `0` |
| `[mqtt]` | `enabled`, `host`, `port`, `username`, `password`, `tls`, `client_id` | off | The broker readings are published to |
| | `base_topic` | `wattwatch` | See [api.md](api.md) |
| | `discovery`, `discovery_prefix` | `true`, `homeassistant` | Home Assistant device discovery |
| | `retain` | `true` | Retain state messages |
| | `cloud_mode_control` | `false` | Adds a "Cloud relay mode" select (MQTT command topic) |
| `[web]` | `enabled`, `listen` | on, `127.0.0.1:8080` | Dashboard and HTTP API ([api.md](api.md)); `0.0.0.0:8080` opens it to the network |
| | `token` | | Bearer token for changes (the cloud relay mode). Empty: only a loopback listener accepts changes, and only from requests that did not come through a reverse proxy |
| | `auth` | `changes` | `changes`: the token is needed for changes only; `all`: for reads too (the dashboard asks for it); `none`: never |
| | `cors` | `false` | Answer cross-origin requests (for a dashboard served elsewhere) |
| `[alerts]` | `telegram_token`, `telegram_chat`, `webhook`, `ntfy` | | Where alerts go |
| | `stick_offline_minutes`, `cloud_down_minutes`, `stale_minutes`, `relay_offline_minutes` | 15, 30, 15, 15 | How long a problem lasts before it alerts. `relay`: silent, or not linked to the inverter |
| | `on` | all | Which alerts: `stick`, `cloud`, `stale`, `guard`, `cloud_dropped`, `fault`, `alarm`, `rules`, `relay` |
| | `builtin_rules` | `true` | The built-in rules: battery low (SOC < 20 % for 2 min), almost empty (< 10 %), overloaded (load > 90 % for 1 min), hot (inverter > 75 °C for 2 min) |
| `[[alerts.rules]]` | `name`, `when`, `for`, `severity`, `repeat`, `devices`, `enabled` | | A rule of your own: fires when `when` has held for `for` (`"2m"`), repeats every `repeat` while it holds (`"0"` = never), sends a note when it clears. `when` is an expression over the reading keys ([api.md](api.md)): `battery_soc < 30 and grid_voltage < 90`, `inverter_state == "battery_mode"`, `faults`, `(load_power - output_power) > 200`; a value the reading does not have makes it false |
| `[influxdb]` | `enabled`, `url`, `version` (1 or 2), `org`, `bucket`, `token` (v2), `database`, `username`, `password` (v1), `measurement`, `batch_seconds` | off | Write every reading and event to InfluxDB (line protocol, batched, held while InfluxDB is unreachable) |

The stick's clock is set from wattwatch's local time when the cloud does not answer its time sync, so run
wattwatch in your local time zone (`TZ` in Docker).
