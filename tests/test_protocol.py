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
