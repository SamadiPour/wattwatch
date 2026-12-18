# Configuration

One TOML file: `wattwatch run -c wattwatch.toml` (or `$WATTWATCH_CONFIG`). `wattwatch config` prints a
commented example with every setting and its default ([`examples/wattwatch.example.toml`](../examples/wattwatch.example.toml)).
`"${NAME}"` anywhere in a string is replaced by the environment variable `NAME`, so passwords and tokens can
stay out of the file. Unknown settings are an error.

| Section | Setting | Default | Meaning |
|---|---|---|---|
| | `data_dir` | `./data` | Where `state.json` (the inverter id from registration, runtime cloud mode; never credentials) and the database live |
| | `log_level` | `info` | `debug` shows every relay decision |
| `[server]` | `listen` | `0.0.0.0:8883` | Where the stick connects. The stick always uses TLS on 8883 |
| | `tls` | `true` | `false` only for testing with a simulated stick |
| | `certfile`, `keyfile` | | Any certificate: the stick does not check it. `wattwatch run` creates a self-signed one if the files do not exist |
| | `allow_from` | `[]` | IPs or CIDRs that may connect; empty = anyone. Set it to the stick's address |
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
| `[[devices]]` | `stick_id`, `name` | `*`, the stick id | Names an inverter for topics and entity ids. If any are listed, sticks that match none are refused |
| `[mqtt]` | `enabled`, `host`, `port`, `username`, `password`, `tls`, `client_id` | off | The broker readings are published to |
| | `base_topic` | `wattwatch` | See [api.md](api.md) |
| | `discovery`, `discovery_prefix` | `true`, `homeassistant` | Home Assistant device discovery |
| | `retain` | `true` | Retain state messages |
| | `cloud_mode_control` | `false` | Adds a "Cloud relay mode" select (MQTT command topic) |
| `[web]` | `enabled`, `listen` | off, `127.0.0.1:8080` | Dashboard and HTTP API ([api.md](api.md)) |
| | `token` | | Bearer token for changes (the cloud relay mode). Empty: only a loopback listener accepts changes, and only from requests that did not come through a reverse proxy |
| | `auth` | `changes` | `changes`: the token is needed for changes only; `all`: for reads too (the dashboard asks for it); `none`: never |
| | `cors` | `false` | Answer cross-origin requests (for a dashboard served elsewhere) |
| `[alerts]` | `telegram_token`, `telegram_chat`, `webhook`, `ntfy` | | Where alerts go |
| | `stick_offline_minutes`, `cloud_down_minutes`, `stale_minutes` | 15, 30, 15 | How long a problem lasts before it alerts |
| | `on` | all | Which alerts: `stick`, `cloud`, `stale`, `guard`, `cloud_dropped`, `fault`, `alarm` |

The stick's clock is set from wattwatch's local time when the cloud does not answer its time sync, so run
wattwatch in your local time zone (`TZ` in Docker).
