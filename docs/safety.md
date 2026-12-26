# Safety and privacy

## wattwatch cannot change your inverter

- **No write code.** `protocol/modbus.py` has one frame builder, `build_read` (function 0x03). There is no
  write builder anywhere; `tests/test_safety.py` parses every source file and fails if one appears.
- **A guard on every message wattwatch sends.** `protocol/safety.check_local_message` runs in
  `StickLink._send_local`, the only path for wattwatch's own messages to the stick. It lets through only
  - Modbus passthrough whose every frame is a CRC-valid 0x03 read of slave 1, inside the register map's own
    address ranges, and
  - answers to the stick's startup requests (registration, time sync, "no firmware update").
  Anything else raises `ReadOnlyViolation`, is not sent, and is reported (event, alert).
- **The same over Bluetooth.** `safety.check_ble_frame` runs in `BleLink._send`, the only place that writes to the
  stick. It decrypts the finished frame and lets through only the same register reads, and one fixed frame: the
  one the vendor's app opens a Bluetooth session with. That one hands the stick a constant of the app and changes
  nothing.
- **A Bluetooth relay can only read.** Its firmware builds one kind of request, a 0x03 read, and refuses a plan of
  more than one read a second. The plan wattwatch hands out passes the same guard as wattwatch's own reads. The
  relay's token lets it post readings, nothing else ([relay.md](relay.md)).
- **No controls.** The Home Assistant integration and MQTT discovery create sensors and binary sensors only.
  The one select (cloud relay mode) changes wattwatch, not the inverter.
- **The vendor cloud, by mode.** `off`: nothing from the cloud reaches the stick. `readonly`: only read
  requests (any address) and startup answers pass; writes, other commands and firmware offers are dropped and
  reported. `mirror`: the cloud keeps the control it had without wattwatch. Choose `readonly` or `off` if you
  do not want the vendor to be able to change settings or firmware.

## Privacy

- The stick's credentials are read from its connection and kept in memory only, for the cloud relay. They are
  never logged, stored or shown.
- `data_dir/state.json` holds only the inverter id from registration and any runtime cloud mode.
- `off` mode sends nothing to the vendor. In `readonly` and `mirror` the vendor receives what it received
  without wattwatch, and nothing of wattwatch's own reads.
- The HTTP API changes nothing but the cloud mode, and only with `web.token`. Keep it on your LAN.
