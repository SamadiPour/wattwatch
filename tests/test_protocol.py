import pytest

from wattwatch.protocol import modbus, registers, stick


def test_crc_known_frame():
    # From wattseek-wifi's PROTOCOL.md: read 0x4104+10.
    assert modbus.build_read(0x4104, 0x0A).hex().upper() == "01034104000A9030"


def test_build_read_limits():
    with pytest.raises(ValueError):
        modbus.build_read(0x0000, 0)
    with pytest.raises(ValueError):
        modbus.build_read(0x0000, 126)
    with pytest.raises(ValueError):
        modbus.build_read(0xFFFF, 2)


def test_parse_read_response_roundtrip():
    body = bytes([1, 3, 4, 0x09, 0x0B, 0xFB, 0xC6])
    resp = body + modbus.crc16(body)
    assert modbus.parse_read_response(resp, 1, 3, 2) == [0x090B, 0xFBC6]
    with pytest.raises(modbus.ModbusError):
        modbus.parse_read_response(resp[:-1] + b"\x00", 1, 3, 2)
    exc = bytes([1, 0x83, 2])
    with pytest.raises(modbus.ModbusError):
        modbus.parse_read_response(exc + modbus.crc16(exc), 1, 3, 2)


def test_words_from_exchange():
    req = modbus.build_read(0x0050, 2)
    body = bytes([1, 3, 4, 0x09, 0x0B, 0xFB, 0xC6])
    assert modbus.words_from_exchange(req.hex(), (body + modbus.crc16(body)).hex()) == {0x50: 0x090B, 0x51: 0xFBC6}
    assert modbus.words_from_exchange("zz", "00") == {}
    assert modbus.words_from_exchange(req.hex(), None) == {}


def test_decode_scales_signs_and_texts():
    words = {
        0x0050: 2315,  # 231.5 V
        0x0053: (-1082) & 0xFFFF,  # inverter reports import as negative
        0x0081: (-25) & 0xFFFF,  # -2.5 A
        0x0084: 100,
        0x008B: 232,  # BMS temperature, 0.1 °C
        0x0042: 3, 0x0046: 0, 0x0047: 0, 0x0048: 0b1000000, 0x0049: 0,
        0x0176: 2,
        0x0227: 0x0001, 0x0228: 0x2C9A,  # (65536 + 11418) * 0.01 = 769.54 kWh
        0x0096: 0x7FFF,  # no data
        0x4103: 1,
    }
    r = registers.decode(words)
    assert r["grid_voltage"] == 231.5
    assert r["grid_power"] == 1082
    assert r["battery_current"] == -2.5
    assert r["battery_soc"] == 100
    assert r["bms_temperature"] == 23.2
    assert r["output_energy_total"] == 769.54
    assert "pv1_voltage" not in r
    assert r["inverter_state"] == "grid_mode"
    assert r["charge_stage"] == "float"
    assert r["faults"] == [] and r["alarms"] == ["BMS lost"]
    assert r["problem"] is True
    assert r["operating_mode"] == "UPS"


def test_every_register_is_inside_the_read_plan():
    for reg in registers.REGISTERS:
        for addr in range(reg.address, reg.address + reg.words):
            assert any(lo <= addr < hi for lo, hi in registers.ALLOWED_READ_RANGES), reg.key
    for setting in registers.ENUM_SETTINGS:
        assert any(lo <= setting.address < hi for lo, hi in registers.ALLOWED_READ_RANGES)


def test_split_topic_and_ids():
    assert stick.split_topic("/sys/pk/123/thing/post") == ("/sys/pk/123/", "thing/post")
    assert stick.split_topic("/sys/pk/123/rpc/request/+") == ("/sys/pk/123/", "rpc/request/+")
    assert stick.stick_id_from_prefix("/sys/pk/123/") == "123"
    eid = stick.new_execute_id()
    assert len(eid) == 19 and eid.isdigit()


def test_passthrough_message_shape():
    suffix, msg = stick.passthrough([modbus.build_read(0x50, 2)], "1234567890123456789")
    assert suffix.startswith(stick.REQUEST_SUFFIX) and suffix.endswith(msg["requestId"])
    assert msg["method"] == stick.METHOD_DOWN
    assert msg["params"] == {"cmds": [modbus.build_read(0x50, 2).hex().upper()], "executeId": "1234567890123456789"}


def test_bus_voltage_bms_block_and_status_words():
    words = {0x0154: 4553, 0x019A: 584, 0x019B: 1000, 0x019C: 0, 0x01A1: 0x0004, 0x01A2: 0,
             0x008F: 0x2072, 0x0091: 0, 0x0092: 0x0010, 0x0321: 3, 0x0191: 1, 0x0198: 10200, 0x0199: 10200}
    r = registers.decode(words)
    assert (r["bms_link_state"], r["bms_remaining_capacity"], r["bms_full_capacity"]) == (1, 102.0, 102.0)
    assert r["bus_voltage"] == 455.3
    assert r["bms_charge_voltage_limit"] == 58.4
    assert r["bms_discharge_current_limit"] == 0.0
    assert (r["bms_comm_status"], r["bms_alarm_code"], r["bms_alarm2_code"], r["fan_status"]) == (0x2072, 16, 4, 3)


def test_no_capacity_marker_is_not_a_capacity():
    # A MARSRIVA with the BMS protocol on Pylon answers 0xFFF6 for both: no 655 Ah battery.
    r = registers.decode({0x0198: 0xFFF6, 0x0199: 0xFFF6, 0x019A: 568})
    assert "bms_remaining_capacity" not in r and "bms_full_capacity" not in r
    assert r["bms_charge_voltage_limit"] == 56.8
    assert registers.decode({0x0081: 0xFFF6})["battery_current"] == -1.0  # an ordinary value elsewhere


def test_bus_and_bms_block_are_read_every_few_minutes():
    fast = [span for span, _ in registers.FAST]
    medium = [span for span, _ in registers.MEDIUM]
    assert len(fast) == 3  # the stick's load every poll stays what it was up to 0.3.3
    assert (0x0150, 0x08) in medium and (0x0190, 0x13) in medium
    for key in ("bus_voltage", "bms_charge_current_limit", "bms_discharge_current_limit", "bms_charge_voltage_limit",
                "bms_alarm2_code", "bms_fault2_code", "bms_link_state", "bms_remaining_capacity"):
        addr = registers.BY_KEY[key].address
        assert any(s <= addr < s + n for s, n in medium), key


def test_settings_fallback_blocks_cover_every_named_setting():
    span, members = registers.SLOW[0]
    named = [r.address for r in registers.REGISTERS if r.key in registers.SETTING_KEYS]
    named += [s.address for s in registers.ENUM_SETTINGS]
    for addr in named:
        assert span[0] <= addr < span[0] + span[1]
        assert any(s <= addr < s + n for s, n in members), hex(addr)


def test_named_settings_and_inverter_markers():
    words = {0x4100: 2, 0x4106: 0, 0x4107: 3, 0x4119: registers.OFF, 0x411E: 3, 0x411F: registers.OFF,
             0x4120: 20, 0x4122: registers.OFF, 0x4142: registers.OFF, 0x4108: 480, 0x412F: 60, 0x4126: 1}
    r = registers.decode(words)
    assert (r["output_voltage_setting"], r["max_charging_current"], r["battery_type"]) == ("230V", "2A", "LiFePO4")
    assert (r["dual_output_time"], r["bms_protocol"], r["bms_id"]) == ("off", "Voltronic", "auto")
    assert (r["shutdown_soc"], r["back_to_grid_soc"], r["max_discharging_current"]) == ("20%", "off", "off")
    assert registers.decode({0x4119: 120, 0x4142: 18})["dual_output_time"] == "120 min"
    assert registers.decode({0x4142: 18})["max_discharging_current"] == "100A"
    assert (r["battery_low_voltage"], r["feed_in_power"]) == (48.0, 6.0)
    assert r["settings_raw"] == {"0x4126": 1}  # named settings are not repeated as raw registers


def test_clock_and_wifi_state_are_not_settings():
    words = {0x4134: 47, 0x4135: 29, 0x4136: 1, 0x4137: 19, 0x4138: 12, 0x4139: 26, 0x4143: 4, 0x4133: 0}
    r = registers.decode(words)
    assert r["inverter_clock"] == "2026-12-19 01:29:47"
    assert r["wifi_status"] == 4
    assert r["settings_raw"] == {"0x4133": 0}
    assert "inverter_clock" not in registers.decode(words | {0x4138: 13})  # not a date: left out


def test_powered_down_is_grid_battery_and_pv_all_at_zero():
    off = {"grid_voltage": 0.0, "battery_voltage": 0.0, "pv1_voltage": 0.0, "load_power": 0, "battery_soc": 0}
    assert registers.powered_down(off)
    assert registers.powered_down({**off, "pv1_voltage": 1.2, "bms_voltage": None})  # noise, no source
    assert not registers.powered_down({**off, "battery_voltage": 51.3})  # on battery
    assert not registers.powered_down({**off, "grid_voltage": 229.0})  # on the grid, battery off
    assert not registers.powered_down({**off, "pv1_voltage": 180.0})  # on PV alone
    assert not registers.powered_down({**off, "bms_voltage": 52.0})
    assert not registers.powered_down({"grid_voltage": 0.0})  # one block: not judged
    assert not registers.powered_down({"output_energy_total": 55.6})


def test_powered_down_also_when_the_bms_is_gone_and_nothing_runs():
    # 2026-12-18 23:06: the battery switched off with the inverter; its voltage still read 42.3 V
    going = {"grid_voltage": 0.0, "load_voltage": 0.0, "battery_voltage": 42.3, "battery_soc": 0.0, "bms_soh": 0.0}
    assert registers.powered_down(going)
    assert not registers.powered_down({**going, "bms_soh": 100.0})  # a real, empty battery
    assert not registers.powered_down({**going, "load_voltage": 230.0})  # still supplying the house
    assert not registers.powered_down({**going, "grid_voltage": 228.0})
    assert not registers.powered_down({k: v for k, v in going.items() if k != "bms_soh"})  # not read: not judged


def test_no_read_is_longer_than_the_cloud_ever_reads():
    from wattwatch.transports.link import MAX_REGS_PER_READ
    assert MAX_REGS_PER_READ == 16
    for plan in registers.TIERS.values():
        for span, members in plan:
            assert all(n <= MAX_REGS_PER_READ for _, n in members), (hex(span[0]), members)


def test_member_blocks_cover_everything_their_span_decodes():
    """Spans over 16 registers are read as their member blocks only, so nothing decoded may sit in a gap."""
    specs = [a for a, _ in registers.FAULT_SPEC] + [a for a, _ in getattr(registers, "ALARM_SPEC", ())]
    for plan in registers.TIERS.values():
        for (start, count), members in plan:
            def covered(a, members=members):
                return any(s <= a < s + n for s, n in members)
            for reg in registers.REGISTERS:
                words = [reg.address] + ([reg.address + 1] if reg.words == 2 else [])
                if all(start <= w < start + count for w in words):
                    assert all(covered(w) for w in words), (reg.key, hex(reg.address))
            for a in [registers.STATE_ADDR, registers.CHARGE_STAGE_ADDR, *specs]:
                if start <= a < start + count:
                    assert covered(a), hex(a)
