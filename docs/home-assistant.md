# Home Assistant

Two ways, pick one. Both are read-only: they create sensors and binary sensors only, plus a select for
wattwatch's own cloud relay mode.

## Integration

`custom_components/wattwatch` runs wattwatch inside Home Assistant: its stick server listens on a port of the
Home Assistant host, and every inverter that connects becomes a device. It carries its own copy of the
library, so nothing is installed from PyPI.

**Install (HACS custom repository)**

1. HACS > three-dot menu > **Custom repositories**: `https://github.com/ahbanavi/wattwatch`, type
   **Integration**.
2. Download **wattwatch (WattSeek inverter)**, restart Home Assistant.
3. **Settings > Devices & services > Add integration > wattwatch**: port (8883), cloud mode, poll interval,
   optionally the stick's address.
4. Point the stick at the Home Assistant host ([stick.md](stick.md)) and make it reconnect. The device appears
   with its first reading.

Manual: copy `custom_components/wattwatch/` into `<config>/custom_components/` and restart.

The certificate for the stick listener is created on first start in `<config>/wattwatch/tls/`.

| Entity | Notes |
|---|---|
| Sensors for every register | Grid, load, output, battery, BMS, PV, energy counters (Energy dashboard ready), temperatures; settings as diagnostic sensors |
| Inverter state, Charge stage, Faults, Alarms | Text |
| Problem | On while any fault or alarm is active |
| Wi-Fi stick connected, Cloud relay connected | Diagnostic |
| Cloud relay state, Reading age, Wi-Fi signal | Diagnostic |
| Cloud relay mode | Select: `off`, `readonly`, `mirror`. Changes wattwatch only |

Restarting Home Assistant restarts the stick server: the stick reconnects within seconds, and in `readonly`
or `mirror` mode the vendor cloud sees a short gap. If that matters, use the daemon.

## Daemon with MQTT discovery

Run wattwatch on its own (Docker, systemd) with:

```toml
[mqtt]
enabled = true
host = "192.168.1.10"
username = "wattwatch"
password = "${WATTWATCH_MQTT_PASSWORD}"
cloud_mode_control = true   # optional: the cloud mode select
```

Home Assistant's MQTT integration then shows one device per inverter with the same entities. Entity ids are
`sensor.<device>_<key>`, e.g. `sensor.inverter_grid_power`, with `[[devices]] name = "inverter"`.

## Energy dashboard

| Dashboard field | Entity |
|---|---|
| Grid consumption | Grid import total |
| Return to grid | Grid feed-in total |
| Solar production | PV energy total (all strings) |
| Battery | no dedicated charge/discharge counters; use a Riemann sum (integration) helper on Battery power |

## Diagnostics

*Settings ▸ Devices & services ▸ wattwatch ▸ ⋮ ▸ Download diagnostics* gives the status, the latest reading and
the link counters of each inverter, with stick ids, serial numbers and hosts redacted. Attach it to a bug report.

