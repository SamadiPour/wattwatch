# Bluetooth relay

The inverter's Wi-Fi module also speaks Bluetooth. A relay is a small board (ESP32) near the inverter that reads it
that way and posts the raw registers to wattwatch over Wi-Fi. The firmware is a project of its own,
[wattwatch-relay](https://github.com/SamadiPour/wattwatch-relay).

```
 inverter ··· Bluetooth ··· ESP32 (queue in flash) ─── Wi-Fi, HTTP ───► wattwatch ─► SQLite, dashboard, ...
    └── Wi-Fi stick ─── MQTT over TLS ──────────────────────────────────►   └─► vendor cloud (as before)
```

## Why

| | Stick only | With a relay |
|---|---|---|
| Live values | The stick's own upload every 5 min; reads through the stick (`poll.interval`) make some firmware hang | Every 30 s, without a request to the stick |
| Values | Not in the uploads: inverter state, charge stage, DC bus voltage, temperatures, fan, settings | All of the register map |
| wattwatch or the network down | The stick replays some of its uploads | Every reading is kept, about 17 hours at 30 s, and delivered afterwards |
| Vendor app | Works by the cloud mode | The same; but its Bluetooth connection is taken while the relay is linked (the module accepts one) |

The two work side by side: both feed the same inverter, and the relay's readings fill what the stick's leave out. A
relay alone, without the stick redirected to wattwatch, is enough too.

If the machine wattwatch runs on is in Bluetooth range of the inverter, it can read it [without a relay](bluetooth.md).
The relay is for when it is not, or when no reading may be missing: it goes on while wattwatch is down. One or the
other per inverter, as the module accepts one Bluetooth connection.

## Set up

1. In wattwatch.toml, with a long random token:

   ```toml
   [relay]
   enabled = true
   token = "${WATTWATCH_RELAY_TOKEN}"

   [web]
   listen = "0.0.0.0:8080"      # the relay must reach it (or a reverse proxy in front of it)
   ```

2. Flash the board and give it your Wi-Fi, wattwatch's address (`http://<host>:8080/api/v1/relay`) and the token: see
   [the firmware's README](https://github.com/SamadiPour/wattwatch-relay#set-up).
3. Put it where its LED blinks once every two seconds: linked to the inverter, and wattwatch answers. Two blinks:
   wattwatch does not answer. Three: no Bluetooth link to the inverter.

The Inverter page then shows the relay's card. A Bluetooth signal above about -80 dBm is fine.

If another device holds the inverter's Bluetooth (the vendor app, another logger), the relay cannot see it: the module
stops advertising while it is connected.

## How often it reads

Every live value every `relay.interval` seconds (30), the settings every `settings_every` (300), serial number and
versions every hour. wattwatch hands the relay its read plan (`RELAY_PLAN` in
[`protocol/registers.py`](../src/wattwatch/protocol/registers.py)), so a change there needs no new firmware.

That is about 20 reads a minute, next to the stick's own 170. The firmware refuses a plan of more than one read a
second: too many reads have made an inverter reset ([stick.md](stick.md#never-change-the-sticks-read-list)). A block
the inverter does not answer is tried less and less often, one it refuses only every 20th reading.

## Nothing gets lost

- The relay writes each reading to flash before it sends it, and deletes it only once wattwatch has answered.
- wattwatch answers only once the reading is in the database.
- After an outage the backlog comes first, oldest reading first, at the time each was taken. Readings older than two
  minutes are history: they fill the charts, energy and exports, but raise no events or alerts.
- A reading sent twice, because the answer got lost, is stored once.
- When the flash is full, the oldest readings go; the relay's card counts them.
- The relay gets its clock from wattwatch. Only readings it takes after a power cut, before it has reached wattwatch
  once, and loses power again before it does, cannot be dated and are dropped (and counted).

## Firmware updates

Point `relay.firmware` at a new `wattwatch-relay.bin`. Relays on another version fetch it with their next post, once
their queue is empty, and restart into it. A version that cannot reach wattwatch within ten minutes is undone.

## The protocol

`POST /api/v1/relay`, `Authorization: Bearer <relay.token>`:

```json
{"v": 1, "plan": "3f2a90c1",
 "readings": [{"seq": 83886081, "age": 1.503, "blocks": [[80, "0901010F1388FE0C"], [132, "0064"]]}],
 "relay": {"id": "a0b1c2d3e4f5-1a2b", "fw": "1.0.0", "uptime": 86400, "ble": true, "ble_rssi": -62, "queued": 0}}
```

| Field | Meaning |
|---|---|
| `plan` | The plan the relay follows; `""` if it has none |
| `readings` | Oldest first, up to 64 |
| `seq` | Rises with every reading, across restarts |
| `age` | Seconds since the reading was taken, so the relay's clock does not matter |
| `blocks` | `[first register, the words as the inverter sent them, in hex]` |
| `relay` | `id` and its health; everything but `id` is optional |

The answer, once everything is stored:

```json
{"seq": 83886081, "time": 1767225600.123, "plan": "3f2a90c1", "interval": 30,
 "reads": [[66, 92, 1], [16640, 68, 10]], "firmware": "1.1.0"}
```

`seq` is the last reading stored: the relay may forget everything up to it. `plan`, `interval` and `reads` (`[first
register, count, with every n-th reading]`) are there only when the relay follows another plan, `firmware` only when
there is another version at `GET /api/v1/relay/firmware`. Anything but a 200 means: keep the readings, try again.

The Bluetooth side (service `00FF`, Modbus reads in AES frames) is described in
[wattseek-ble's PROTOCOL.md](https://github.com/dimagord/wattseek-ble/blob/main/PROTOCOL.md).
