# Bluetooth

The Wi-Fi stick also speaks Bluetooth LE, for the vendor's app. wattwatch can read the inverter that way: no DNS
override, no certificate, nothing on the network changes, and the stick's own connection to the cloud stays as it
is. Reads only, like everything in wattwatch ([safety.md](safety.md)).

| | Wi-Fi stick ([stick.md](stick.md)) | Bluetooth |
|---|---|---|
| Needs | The stick redirected to wattwatch | A Bluetooth adapter in range of the inverter, and the `bleak` package |
| Values | Everything; only what the stick uploads with `poll.interval = 0` | Everything |
| Cloud relay | `off`, `readonly`, `mirror` | None: the stick talks to the cloud by itself, if at all |
| Vendor app | Works through the relay | Its cloud view works; its Bluetooth does not while wattwatch is connected |
| History from a gap | The stick replays its uploads | No |

Some sticks freeze when wattwatch reads through them over Wi-Fi. Bluetooth reads take another path through the stick,
so for those it is the way to values their uploads leave out (inverter state, charge stage, temperatures, DC bus,
settings).

## Set up

```bash
pip install 'wattwatch[ble] @ git+https://github.com/ahbanavi/wattwatch'
wattwatch scan                        # AA:BB:CC:DD:EE:FF   -71 dBm  80250900000001
wattwatch listen --ble AA:BB:CC:DD:EE:FF    # prints every reading, no config needed
```

Then in wattwatch.toml:

```toml
[[devices]]
name = "inverter"
transport = "ble"
address = "AA:BB:CC:DD:EE:FF"   # or the name `wattwatch scan` shows
interval = 30                   # optional; default: poll.interval
```

With only Bluetooth inverters listed, wattwatch opens no port for sticks and `[server]` and `[cloud]` do nothing.
A stick and a Bluetooth inverter can run side by side, also for the same inverter, under two names:

```toml
[poll]
interval = 0                    # the stick: only its own uploads

[[devices]]
stick_id = "*"
name = "inverter"

[[devices]]
name = "inverter-ble"
transport = "ble"
address = "AA:BB:CC:DD:EE:FF"
interval = 30
```

## One client at a time

The stick takes one Bluetooth connection and stops advertising while it has it. wattwatch stays connected, so the
vendor's app cannot use Bluetooth meanwhile; and while the app (or anything else) is connected, wattwatch cannot
find the stick and keeps trying.

## A weak signal

`wattwatch scan` shows the signal. With a good one a read takes about half a second, a poll of the live values 8 of
them. Around -80 dBm it still works, but connections take several tries and break after a handful of reads: in a
10-minute test at -78 to -80 dBm it connected 10 times, no poll failed, and live values came every 1 to 4 minutes.
wattwatch is built for that:

- It reads at most 16 registers at a time. Longer answers are longer radio packets, which stop getting through first.
- When a connection breaks (or the stick stops answering, which some do every few minutes at any distance) it makes
  a new one and goes on where it was. Only after 3 minutes without one does it report `Bluetooth disconnected`.
- Live values are read first and shown at once; counters, temperatures and settings follow, which can take minutes
  the first time.

On Linux one setting helps a lot. The kernel gives up on a new connection after 0.42 s without a packet; allow it 6 s,
in the `[LE]` section of `/etc/bluetooth/main.conf` (the unit is 10 ms), then `systemctl restart bluetooth`:

```ini
[LE]
ConnectionSupervisionTimeout=600
```

Out of range altogether? An ESP32 near the inverter can read it and pass the values on over Wi-Fi: see
[relay.md](relay.md).

Beyond that, distance is what counts: a USB Bluetooth adapter on an extension cable, away from USB 3 devices (they
disturb 2.4 GHz) and out of metal cases, does more than any setting.

## Platforms

| | |
|---|---|
| Linux | BlueZ (`apt install bluez`) with its service running. A user other than root may need the `bluetooth` group (the systemd unit in [`deploy/systemd/`](../deploy/systemd/) shows how) |
| Docker | The image has bleak; it uses the host's BlueZ through D-Bus: mount `/run/dbus` ([`docker-compose.yml`](../deploy/docker/docker-compose.yml)) |
| macOS | `address` is an id that only this Mac uses, or the name. The app that runs wattwatch (Terminal, ...) needs the Bluetooth permission, or macOS stops the process |
| Home Assistant | The integration has no Bluetooth yet: run the daemon with MQTT discovery |

## Troubleshooting

| Symptom | Check |
|---|---|
| `not seen in 45 s` | Is the vendor's app, or another computer, connected to the stick? Is it in range (`wattwatch scan`, `--all` for every device)? Metal cases and walls cost a lot of signal |
| `cannot connect over Bluetooth` again and again | [A weak signal](#a-weak-signal). wattwatch keeps trying |
| `not seen in 45 s` after wattwatch crashed or was killed (Linux) | BlueZ keeps the old connection open, and a connected stick does not advertise: `bluetoothctl disconnect ADDRESS`. A normal stop closes it |
| `Bluetooth needs bleak` | `pip install bleak` in the environment wattwatch runs from |
| Nothing answers, Wi-Fi is gone too | The stick has hung; see [stick.md](stick.md#troubleshooting) |
