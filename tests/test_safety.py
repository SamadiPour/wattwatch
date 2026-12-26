"""The read-only guard: wattwatch itself can only ever send reads of the register map to the stick."""

import ast
from pathlib import Path

import pytest

from wattwatch.protocol import ble, modbus, safety, stick

SRC = Path(__file__).resolve().parents[1] / "src" / "wattwatch"


def frame(body: bytes) -> bytes:
    return body + modbus.crc16(body)


def down(*frames: bytes) -> dict:
    return stick.passthrough(list(frames), "1234567890123456789")[1]


def test_reads_of_the_map_pass():
    safety.check_local_message(down(modbus.build_read(0x0042, 0x5C), modbus.build_read(0x4100, 0x44)))


@pytest.mark.parametrize("bad", [
    frame(bytes([1, 0x06, 0x41, 0x02, 0x00, 0x01])),  # write single register
    frame(bytes([1, 0x10, 0x41, 0x02, 0x00, 0x01, 0x02, 0x00, 0x01])),  # write multiple registers
    frame(bytes([2, 0x03, 0x00, 0x50, 0x00, 0x02])),  # another slave
    frame(bytes([1, 0x04, 0x00, 0x50, 0x00, 0x02])),  # input registers: not something wattwatch reads
    frame(bytes([1, 0x03, 0x10, 0x00, 0x00, 0x02])),  # outside the register map
    frame(bytes([1, 0x03, 0x00, 0x9C, 0x00, 0x08])),  # runs past the end of an allowed span
    bytes([1, 0x03, 0x00, 0x50, 0x00, 0x02, 0x00, 0x00]),  # bad CRC
])
def test_anything_else_is_refused(bad):
    with pytest.raises(safety.ReadOnlyViolation):
        safety.check_local_message(down(modbus.build_read(0x0050, 2), bad))


def test_message_level_checks():
    with pytest.raises(safety.ReadOnlyViolation):
        safety.check_local_message({"method": stick.METHOD_DOWN, "params": {"cmds": []}})
    with pytest.raises(safety.ReadOnlyViolation):
        safety.check_local_message({"method": stick.METHOD_DOWN, "params": {"cmds": ["not hex"]}})
    with pytest.raises(safety.ReadOnlyViolation):
        safety.check_local_message({"method": "thing.service.property.set", "params": {}})
    with pytest.raises(safety.ReadOnlyViolation):
        safety.check_local_message(stick.stick_down("t", "stick.reboot", {})[1])
    with pytest.raises(safety.ReadOnlyViolation):
        safety.check_local_message(stick.stick_down("t", stick.REPLY_OTA, {"data": {"hasUpdate": True}})[1])
    safety.check_local_message(stick.stick_down("t", stick.REPLY_OTA, {"data": {"hasUpdate": False}})[1])
    safety.check_local_message(stick.stick_down("t", stick.REPLY_TIME_SYNC, {"data": {"currentTime": "x"}})[1])


def test_cloud_readonly_verdicts():
    assert safety.cloud_readonly_verdict(down(frame(bytes([1, 0x03, 0x12, 0x34, 0x00, 0x02]))))[0]  # any read
    assert safety.cloud_readonly_verdict(down(frame(bytes([1, 0x04, 0x00, 0x00, 0x00, 0x02]))))[0]
    assert not safety.cloud_readonly_verdict(down(frame(bytes([1, 0x06, 0x41, 0x02, 0x00, 0x01]))))[0]
    assert not safety.cloud_readonly_verdict(
        down(modbus.build_read(0x50, 2), frame(bytes([1, 0x10, 0x41, 0x02, 0x00, 0x01, 0x02, 0x00, 0x01]))))[0]
    assert safety.cloud_readonly_verdict(stick.stick_down("t", stick.REPLY_REGISTER, {"data": {}})[1])[0]
    assert not safety.cloud_readonly_verdict(
        stick.stick_down("t", stick.REPLY_OTA, {"data": {"hasUpdate": True, "url": "x"}})[1])[0]
    assert not safety.cloud_readonly_verdict({"method": "thing.service.set", "params": {}})[0]
    assert not safety.cloud_readonly_verdict(None)[0]


def test_build_read_only_ever_builds_reads():
    for start, count in [(0, 1), (0x42, 0x5C), (0x4100, 0x44), (0xFF00, 0x10)]:
        f = modbus.build_read(start, count)
        assert f[1] == modbus.FC_READ_HOLDING and safety.is_read_frame(f)


def test_bluetooth_reads_of_the_map_and_the_unlock_pass():
    safety.check_ble_frame(ble.wrap_read(modbus.build_read(0x0042, 0x5C)))
    safety.check_ble_frame(ble.UNLOCK)


def _tunnel(header: bytes, body: bytes, function: int = ble.TUNNEL) -> bytes:
    return ble._frame(function, b"000000000" + header + body)


@pytest.mark.parametrize("bad", [
    _tunnel(b"\x69\x55\x40\x6c\x7f", frame(bytes([1, 0x10, 0x41, 0x02, 0, 1, 2, 0, 1]))[2:]),  # the app's write
    _tunnel(b"\x69\x55\x43\x6c\x6c", frame(bytes([1, 0x10, 0x41, 0x02, 0, 1, 2, 0, 1]))[2:]),  # dressed as a read
    _tunnel(b"\x69\x55\x43\x6c\x6c", frame(bytes([1, 0x06, 0x41, 0x02, 0x00, 0x01]))[2:]),
    _tunnel(b"\x69\x55\x43\x6c\x6c", modbus.build_read(0x1000, 2)[2:]),  # outside the register map
    _tunnel(b"\x69\x55\x43\x6c\x6c", modbus.build_read(0x0050, 2)[2:], ble.SET_PARAMETER),
    _tunnel(b"\x69\x55\x4a\x6c\x6c", b"\x00\x11\x00\x09192.0.2.1", ble.SET_PARAMETER),  # the stick's server
    _tunnel(b"\x69\x55\x4a\x6c\x6c", b"\x00\x36\x00\x04abcd", ble.SET_PARAMETER),  # another key
    ble.UNLOCK[:-1] + b"\x00",
    b"",
])
def test_anything_else_is_refused_over_bluetooth(bad):
    with pytest.raises(safety.ReadOnlyViolation):
        safety.check_ble_frame(bad)


def test_bluetooth_is_written_in_one_guarded_place():
    calls = [(path.name, line.strip()) for path in SRC.rglob("*.py")
             for line in path.read_text(encoding="utf-8").splitlines() if "write_gatt" in line]
    assert [name for name, _ in calls] == ["ble.py"]
    source = (SRC / "transports" / "ble.py").read_text(encoding="utf-8")
    send = source[source.index("async def _send("):source.index("def _on_notify(")]
    assert send.index("safety.check_ble_frame(frame)") < send.index("write_gatt_char")


def test_no_write_builder_anywhere():
    """No function in wattwatch may build a Modbus write: no 'write' builders, and no byte literal or
    bytes([...]) call that puts function code 0x06/0x10 right after a slave address."""
    offenders = []
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and "write" in node.name.lower() \
                    and "build" in node.name.lower():
                offenders.append(f"{path.name}:{node.lineno} {node.name}")
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "bytes" and node.args \
                    and isinstance(node.args[0], ast.List) and len(node.args[0].elts) >= 2:
                second = node.args[0].elts[1]
                if isinstance(second, ast.Constant) and second.value in (0x05, 0x06, 0x0F, 0x10, 0x15, 0x16, 0x17):
                    offenders.append(f"{path.name}:{node.lineno} bytes([.., {second.value:#x}])")
    assert offenders == []
