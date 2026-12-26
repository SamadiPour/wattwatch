# wattwatch

**Local, read-only monitoring for WattSeek hybrid inverters.** Many hybrid inverters sold under various brands
(the JSD Solar family, used with the WattSeek / MAXHUB Solar app) carry a built-in Wi-Fi stick that reports to
the vendor cloud over MQTT every five minutes. wattwatch takes the cloud's place on your network: it reads the
inverter every 30 seconds, keeps every reading in SQLite, shows it on a live dashboard with daily energy and
power cuts, feeds Home Assistant, MQTT and Prometheus, sends alerts, and passes the stick's traffic on to the
vendor cloud unchanged, read-only, or not at all. wattwatch can never change a setting on your inverter.

A sibling of [packwatch](https://github.com/SamadiPour/packwatch), which does the same for JBD battery BMSs.

![wattwatch dashboard: power flow, today's energy, live tiles and a week of history with power cuts shaded](docs/images/dashboard-dark.png)

<sub>Screenshot from `wattwatch demo`: a simulated inverter with made-up data.</sub>

**Live demo: https://ahbanavi.github.io/wattwatch/** (the dashboard in your browser, with a simulated inverter)

## Features

| | |
|---|---|
| **Connection** | The inverter's own Wi-Fi stick, redirected to wattwatch with a DNS override; no extra hardware. Or Bluetooth, with nothing to redirect: [from this machine](docs/bluetooth.md), or through a [relay](docs/relay.md), an ESP32 near the inverter |
| **Readings** | Grid, load, output, battery and BMS, PV, energy counters, temperatures, state, charge stage, faults and alarms, settings (shown read-only) |
| **Speed** | Every 30 s by default (the cloud gets one upload every 5 min) |
| **Cloud relay** | `off` (local only, nothing reaches the vendor), `readonly` (the vendor app sees data; the cloud can only read), `mirror` (as without wattwatch); switchable at runtime |
| **Storage** | SQLite (WAL, crash-safe), hourly summaries that outlive reading retention, the inverter's settings kept as a change history |
| **Energy** | Per hour, day and month from the inverter's own counters (grid import, feed-in, output, PV), so it matches the vendor app; battery in and out; time without grid |
| **Dashboard** | Live power flow, tiles, charts from 1 hour to a year that drag back and forward in time, with power cuts shaded, daily and monthly energy, events, settings and their history, the cloud relay switch, exports; light and dark; no cloud, no CDN |
| **Events** | Grid lost and back (with the outage length), inverter state, charge stage, faults and alarms, settings changes, stick and cloud relay up and down; in plain words, with the inverter's state at that moment |
| **Export** | CSV · JSON Lines · JSON · InfluxDB line protocol · Parquet · SQLite copy · import back |
| **Cloud history** | `wattwatch import-cloud` fills the database with the vendor cloud's history from before wattwatch was set up |
| **Integrations** | Home Assistant (custom integration, or MQTT discovery from the daemon), MQTT JSON, InfluxDB 1/2, Prometheus `/metrics`, REST API + Server-Sent Events; outputs switch on and off at runtime |
| **No gaps** | A Bluetooth relay keeps its readings in flash while wattwatch or the network is down (17 hours at 30 s) and delivers them afterwards, at their own times |
| **Alerts** | Stick offline, cloud relay down, stale readings, inverter faults and alarms, blocked commands, and rules like `battery_soc < 30 and grid_voltage < 90` held for `5m` (built-in ones for low battery, overload and heat) → Telegram, ntfy, webhook |
| **Updates** | `wattwatch edge` holds the stick's connection while wattwatch restarts, so an update never makes the stick reconnect (some stick firmware hangs on that) |
| **Safety** | Read-only by construction: no write code anywhere, a guard on every frame wattwatch sends, tested |
| **Footprint** | Pure Python standard library (Bluetooth needs `bleak`); runs on a Raspberry Pi, a NAS or in Docker |

## How it works

```
                    TLS, MQTT                           TLS, MQTT (certificate checked)
 inverter ─ stick ───────────────► wattwatch ─────────────────────────────► WattSeek cloud ─► vendor app
          (Modbus)   DNS override  │  ▲ reads every 30 s (kept local)       (off: never; readonly: reads only)
                                   ▼
            SQLite history · dashboard · MQTT / Home Assistant · Prometheus · REST · alerts
```

The stick talks MQTT over TLS to `iot-broker-eur.ifpserver.com` but does not check the server's certificate.
A DNS override for that name, scoped to the stick, sends it to wattwatch. wattwatch logs in to the real cloud
with the stick's own credentials (kept in memory only), forwards the stick's messages up and the cloud's down
through the chosen mode, and sends its own Modbus read requests through the same stick. Its own answers never
reach the cloud, so the vendor sees exactly what it saw before.

## Quick start

```bash
pip install git+https://github.com/ahbanavi/wattwatch
wattwatch demo                         # try the dashboard with a simulated inverter
wattwatch listen                       # TLS on 8883, prints every reading, cloud off
wattwatch listen --cloud readonly      # the same, and the vendor app keeps working
```

Then point the stick at this machine (AdGuard Home, dnsmasq or a router rule; see [docs/stick.md](docs/stick.md))
and make it reconnect. Readings appear within a minute.

Or, within Bluetooth range of the inverter, with nothing to redirect: `pip install bleak`, `wattwatch scan`,
`wattwatch listen --ble ADDRESS` ([docs/bluetooth.md](docs/bluetooth.md)).

To run it for good: `wattwatch config > wattwatch.toml`, edit, `wattwatch run`; the dashboard is then on
http://localhost:8080 (`[web] listen` opens it to your network). Docker files are in [`deploy/docker/`](deploy/docker/).

```bash
wattwatch export --since 7d -o week.csv          # or --table daily|events|settings, --format jsonl|json|influx
wattwatch db info                                # size, readings, first and last; also backup, prune, vacuum
wattwatch last; wattwatch events --since 1d      # the latest reading, recent events
wattwatch config check                           # validate a config, rules included
```

## Home Assistant

Two ways, pick one:

- **Integration** (HACS custom repository `https://github.com/ahbanavi/wattwatch`): runs wattwatch inside Home
  Assistant; every value is an entity, plus a cloud mode select. [docs/home-assistant.md](docs/home-assistant.md)
- **wattwatch daemon + MQTT discovery**: `[mqtt] enabled = true`; every value appears as an entity of an MQTT
  device. Keeps running while Home Assistant restarts, so the vendor cloud never sees a gap.

## Documentation

| | |
|---|---|
| [The Wi-Fi stick](docs/stick.md) | Redirecting it, cloud relay modes, troubleshooting |
| [Bluetooth](docs/bluetooth.md) | Reading the inverter over Bluetooth instead, or as well |
| [Bluetooth relay](docs/relay.md) | Reading the inverter with an ESP32 ([wattwatch-relay](https://github.com/SamadiPour/wattwatch-relay)) instead of, or next to, the stick |
| [Configuration](docs/configuration.md) | Every setting |
| [Home Assistant](docs/home-assistant.md) | Integration and MQTT discovery |
| [MQTT and HTTP API](docs/api.md) | Topics, payloads, endpoints, metrics |
| [Storage and exports](docs/storage.md) | The database, how energy is counted, retention, exports |
| [Safety and privacy](docs/safety.md) | Why wattwatch cannot change your inverter; what stays private |
| [Protocol](docs/protocol.md) | The stick's cloud protocol and the register map |
| [Architecture](docs/architecture.md) | Layers and data flow |
| [Development](docs/development.md) | Tests and releases |

## Status

Beta. The stick protocol and the register map come from captures and hardware checks by
[wattseek-wifi](https://github.com/dimagord/wattseek-wifi) and [wattseek-ble](https://github.com/dimagord/wattseek-ble)
(JSD Solar J6500HC). wattwatch's relay, guard and decoding are covered by tests against a simulated stick and
cloud over TLS, and the Home Assistant integration by tests on a real Home Assistant. Reports from other
inverter models are welcome.

wattwatch is not affiliated with WattSeek, CVTE, MAXHUB, JSD Solar or any inverter brand.

## Credits

- [dimagord/wattseek-wifi](https://github.com/dimagord/wattseek-wifi) and
  [wattseek-ble](https://github.com/dimagord/wattseek-ble) (MIT): the stick's cloud protocol, Modbus framing,
  register map and status tables.
- [SamadiPour/packwatch](https://github.com/SamadiPour/packwatch) (MIT): the standard-library MQTT code, the
  embedded server and cloud relay design, the read-only-by-construction approach, and the storage, web server
  and dashboard (layout, look, charts, dropdowns, events in plain words) that wattwatch's are ported from.

## License

MIT. Third-party notices: [NOTICE.md](NOTICE.md).
