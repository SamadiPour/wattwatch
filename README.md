# wattwatch

**Local, read-only monitoring for WattSeek hybrid inverters.** Many hybrid inverters sold under various brands
(the JSD Solar family, used with the WattSeek / MAXHUB Solar app) carry a built-in Wi-Fi stick that reports to
the vendor cloud over MQTT every five minutes. wattwatch takes the cloud's place on your network: it reads the
inverter every 30 seconds, feeds Home Assistant, MQTT and Prometheus, sends alerts, and passes the stick's
traffic on to the vendor cloud unchanged, read-only, or not at all. wattwatch can never change a setting on
your inverter.

A sibling of [packwatch](https://github.com/SamadiPour/packwatch), which does the same for JBD battery BMSs.

## Features

| | |
|---|---|
| **Connection** | The inverter's own Wi-Fi stick, redirected to wattwatch with a DNS override; no extra hardware |
| **Readings** | Grid, load, output, battery and BMS, PV, energy counters, temperatures, state, charge stage, faults and alarms, settings (shown read-only) |
| **Speed** | Every 30 s by default (the cloud gets one upload every 5 min) |
| **Cloud relay** | `off` (local only, nothing reaches the vendor), `readonly` (the vendor app sees data; the cloud can only read), `mirror` (as without wattwatch); switchable at runtime |
| **Integrations** | Home Assistant (custom integration, or MQTT discovery from the daemon), MQTT JSON, Prometheus `/metrics`, REST API |
| **Alerts** | Stick offline, cloud relay down, stale readings, inverter faults and alarms, blocked commands → Telegram, ntfy, webhook |
| **Safety** | Read-only by construction: no write code anywhere, a guard on every frame wattwatch sends, tested |
| **Footprint** | Pure Python standard library; runs on a Raspberry Pi, a NAS or in Docker |

## How it works

```
                    TLS, MQTT                           TLS, MQTT (certificate checked)
 inverter ─ stick ───────────────► wattwatch ─────────────────────────────► WattSeek cloud ─► vendor app
          (Modbus)   DNS override  │  ▲ reads every 30 s (kept local)       (off: never; readonly: reads only)
                                   ▼
                     MQTT / Home Assistant · Prometheus · REST · alerts
```

The stick talks MQTT over TLS to `iot-broker-eur.ifpserver.com` but does not check the server's certificate.
A DNS override for that name, scoped to the stick, sends it to wattwatch. wattwatch logs in to the real cloud
with the stick's own credentials (kept in memory only), forwards the stick's messages up and the cloud's down
through the chosen mode, and sends its own Modbus read requests through the same stick. Its own answers never
reach the cloud, so the vendor sees exactly what it saw before.

## Quick start

```bash
pip install git+https://github.com/ahbanavi/wattwatch
wattwatch listen                       # TLS on 8883, prints every reading, cloud off
wattwatch listen --cloud readonly      # the same, and the vendor app keeps working
```

Then point the stick at this machine (AdGuard Home, dnsmasq or a router rule; see [docs/stick.md](docs/stick.md))
and make it reconnect. Readings appear within a minute.

To run it for good: `wattwatch config > wattwatch.toml`, edit, `wattwatch run`. Docker files are in
[`deploy/docker/`](deploy/docker/).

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
| [Configuration](docs/configuration.md) | Every setting |
| [Home Assistant](docs/home-assistant.md) | Integration and MQTT discovery |
| [MQTT and HTTP API](docs/api.md) | Topics, payloads, endpoints, metrics |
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
  embedded server and cloud relay design, and the read-only-by-construction approach.

## License

MIT. Third-party notices: [NOTICE.md](NOTICE.md).
