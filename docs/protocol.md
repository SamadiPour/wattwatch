# Protocol

Everything here was captured between a stick and the real cloud broker and reproduced locally by
[dimagord/wattseek-wifi](https://github.com/dimagord/wattseek-wifi/blob/main/PROTOCOL.md); see that file for the
full message examples. The register map is the JSD Solar 3KU family's, as used by the ESPHome JSDSolar project
and validated by wattseek-wifi/-ble.

## Transport

| | |
|---|---|
| Broker | `iot-broker-eur.ifpserver.com:8883` (EU), TLS 1.2/1.3, a public certificate (`*.ifpserver.com`, DigiCert), not checked by the stick |
| MQTT | 3.1.1, keepalive 420 s, clean session off, QoS 1 |
| Login | client id = username = stick id (19 digits); per-device 32-hex password |
| Up | `/sys/<product_key>/<stick_id>/thing/post` |
| Down | `/sys/<product_key>/<stick_id>/rpc/request/<request_id>` |

## Messages

| Method | Direction | Purpose |
|---|---|---|
| `thing.event.stickUp.post` | up | `sub.device.register`, `stick.time.sync.request`, `ota.upgrade.request` (each repeated about every 16 s until answered; no data until then), `stick.status` (Wi-Fi, signal, upload cycle) |
| `thing.service.stickDownCmd` | down | The answers: `sub.device.register.response` (hands out the inverter id), `stick.time.sync.response`, `ota.upgrade.response` |
| `thing.service.down` | down | Modbus passthrough: `params.cmds` = RTU frames as hex (slave 1, CRC included), `params.executeId` |
| `thing.event.up.post` | up | `params.content` = `[{cmd, data}]` raw RTU answers; with the request's `executeId`, or without one for the periodic upload (17 fixed reads every `dataUploadCycle` minutes, 5 by default) |

wattwatch tells its own answers from the cloud's by the `executeId`: it generates its own (19 digits, like the
cloud's), remembers them for 15 minutes, and never forwards an answer carrying one.

## Register map

[`src/wattwatch/protocol/registers.py`](../src/wattwatch/protocol/registers.py): addresses, scales, signedness,
32-bit pairs (high word first), the state machine (0x0042), fault and alarm bits (0x0046-0x0049), charge stage
(0x0176) and the settings block (0x4100-0x4143, read only). Reads that cross unmapped addresses are rejected by
the inverter; the read plan uses spans verified on hardware and falls back to smaller blocks when a span keeps
failing.

Differences from wattseek-wifi, both checked on hardware against the vendor cloud's own values:

- The output span is `0x0218+0x11` (not `0x10`), so the low word of the 32-bit output energy total at
  0x0227-0x0228 is read too.
- BMS temperature (0x008B) is in 0.1 °C (raw 232 = 23.2 °C), not whole degrees.

The cloud's "output" values (voltage, current, active and apparent power, percentage) are the load registers
0x0058-0x005D here.
