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
| `thing.service.down` | down | Modbus passthrough: `params.cmds` = RTU frames as hex (slave 1, CRC included), `params.executeId`. The stick answers only the first 10 frames and drops the rest without a word, so wattwatch sends at most 10 per message, none reading more than 16 registers (the cloud never does). The stick answers, waits for the broker's PUBACK of the answer, and only then PUBACKs the request; the vendor's broker sends the next request only after that, and so does wattwatch, 2 s later |
| `thing.event.up.post` | up | `params.content` = `[{cmd, data}]` raw RTU answers; with the request's `executeId`, or without one for the periodic upload (the reads of its read list every `dataUploadCycle` minutes, 5 by default) |

The stick's read list: at every connect the stick asks `stick.data.collection.request` (and on newer firmware
`stick.alarm.collection.request`), and the cloud answers with `stick.data.collection.response` (or
`stick.alarm.collection.response`), `body.data.collection` = RTU read frames as hex. The stick runs that list
against the inverter every 6 s (`dataCollectionCycle` 0.1 min in its `stick.status`) and its periodic upload is
the list's answers; it asks only when it connects. Seen in 2026-12 on a MARSRIVA stick (firmware 1.0.3.3.7): 17
reads, 0x0000+10, 0x0010+2, 0x001A+2, 0x0044+1, 0x0046+4, 0x0050+4, 0x0058+6, 0x0080+2, 0x0084+2, 0x008F+4,
0x0096+3, 0x0140+1, 0x0195+3, 0x019B+2, 0x01B7+16, 0x0221+8, 0x0275+8; the alarm list 0x0046+4 and 0x0091+2,
uploaded when they change. The stick also takes a collection response it did not ask for. Do not change the list:
[stick.md](stick.md#never-change-the-sticks-read-list).

wattwatch tells its own answers from the cloud's by the `executeId`: it generates its own (19 digits, like the
cloud's), remembers them for 15 minutes, and never forwards an answer carrying one.

## Bluetooth

The stick's local protocol for the vendor's app, from
[dimagord/wattseek-ble](https://github.com/dimagord/wattseek-ble/blob/main/PROTOCOL.md); the frame layout is at the top of
[`src/wattwatch/protocol/ble.py`](../src/wattwatch/protocol/ble.py).

| | |
|---|---|
| Service, characteristic | `0x00FF`, `0xFF01`: writes with response and notifications on the same one |
| Frame | Length, protocol id 6, content length, device 1, function, AES-128-CBC content, CRC-16/Modbus (big-endian) |
| Key | A constant of the vendor's app, the same for every unit, also used as the IV |
| Session | The app's opening frame (function 0x18, parameter 54, a second constant), then reads |
| Read | Function 0x17: the Modbus request without slave and function; the answer is byte count, data and the inverter's Modbus CRC. No request id: one at a time, matched by the number of registers |
| Quirk | An answer declares two bytes more than it has. With 15 registers they no longer fit into the encrypted part, so the length declared is one more than what is sent: not an error |
| Exception | The inverter's exception code and the CRC of `01 83 <code>`, without a byte count |

Reads of up to 92 registers in one frame work here with a good signal. Their answers go out as single 250-byte radio
packets, though, which at about -80 dBm never arrived and ended the connection, while 16 registers did arrive
(2026-12-26), so wattwatch keeps to 16 here too. When notifications are switched on, the stick first sends the bytes
0, 1, 2, ... (not a frame).

## Register map

[`src/wattwatch/protocol/registers.py`](../src/wattwatch/protocol/registers.py): addresses, scales, signedness,
32-bit pairs (high word first), the state machine (0x0042), fault and alarm bits (0x0046-0x0049), charge stage
(0x0176) and the settings block (0x4100-0x414C, read only; the inverter's clock at 0x4134-0x4139 and the stick's
Wi-Fi state at 0x4143 sit inside it but are not settings). Reads that cross unmapped addresses are rejected by
the inverter; the read plan uses spans verified on hardware and falls back to smaller blocks when a span keeps
failing.

Differences from wattseek-wifi, both checked on hardware against the vendor cloud's own values:

- The output span is `0x0218+0x11` (not `0x10`), so the low word of the 32-bit output energy total at
  0x0227-0x0228 is read too.
- BMS temperature (0x008B) is in 0.1 °C (raw 232 = 23.2 °C), not whole degrees.

Beyond wattseek-wifi, checked on a VMH6KU-class unit (Marsriva MR-SPF6.5K, firmware V1.0.40) against the values
its Bluetooth link and the vendor app show:

| Span | Values |
|---|---|
| `0x0150+0x08` | DC bus voltage (0x0154, 0.1 V): about 435 V on grid, 455 V on battery; fault 3 "Bus undervoltage" is it falling too low |
| `0x0190+0x13` | The BMS block: link state (0x0191), remaining and full capacity (0x0198-0x0199, 10 mAh; 0xFFF6 in both means none reported, as with the BMS protocol on Pylon), the charge voltage the BMS asks for (0x019A), its current limits (0x019B-0x019C), alarm and fault words (0x01A1-0x01A2). 0x0193-0x0194 repeat 0x0088-0x0089. Read every poll: a BMS stops the output by dropping its discharge limit to 0, and the drop can be short |
| `0x4100+0x44`, `0x4144+0x09` | Every setting the vendor app shows, named (output, battery, equalization, BMS, SOC, switches, feed-in, maximum discharge current); 0xFFF1 and 0xFFF2 mean "off" and "unlimited" |

Read by a Bluetooth [relay](relay.md) only, on the same unit in 2026-12:

| Span | Values |
|---|---|
| `0x0150+0x34` | The DC bus as above, and what the charger aims for after the BMS's wishes: constant and float voltage (0x0177-0x0178, 0.1 V), their currents (0x0179-0x017A, 0.1 A) |
| `0x02AA+0x10` | The inverter stage: voltage, frequency, current, DC component (0x02AD, mV, signed), and the energy it delivered on battery or PV today, this month and in total (0x02B4-0x02B9, 32-bit, 10 Wh). Checked against the output counter over a power cut |
| `0x0000+0x1C` | Not in one read: it crosses unmapped addresses and is answered with exception 04. `0x0000+0x0A` and `0x0010+0x0C` are fine |

The cloud's "output" values (voltage, current, active and apparent power, percentage) are the load registers
0x0058-0x005D here.
