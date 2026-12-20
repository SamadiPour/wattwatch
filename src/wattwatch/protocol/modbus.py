"""Modbus RTU framing for the stick's passthrough command (sans-I/O).

The stick runs raw RTU frames (hex, CRC included) against the inverter and returns the inverter's raw
answers, so wattwatch builds and checks the frames itself. Adapted from dimagord/wattseek-wifi (MIT).

There is deliberately no write builder anywhere in wattwatch: `build_read` is the only request builder
(`read_answer` rebuilds an inverter's answer for the cloud's copy of an upload and never goes to the stick),
and `tests/test_safety.py` fails if a write builder ever appears.
"""

from __future__ import annotations

SLAVE = 0x01
FC_READ_HOLDING = 0x03
FC_READ_INPUT = 0x04
MAX_READ = 125  # Modbus limit for one read


class ModbusError(ValueError):
    """A bad, truncated or exception response."""


def crc16(data: bytes) -> bytes:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc.to_bytes(2, "little")


def crc_ok(frame: bytes) -> bool:
    return len(frame) >= 4 and crc16(frame[:-2]) == frame[-2:]


def build_read(start: int, count: int, slave: int = SLAVE) -> bytes:
    """Function 0x03, read holding registers. The only frame builder in wattwatch."""
    if not 0 <= start <= 0xFFFF or not 1 <= count <= MAX_READ or start + count > 0x10000:
        raise ValueError(f"bad read {start:#06x}+{count}")
    body = bytes([slave, FC_READ_HOLDING]) + start.to_bytes(2, "big") + count.to_bytes(2, "big")
    return body + crc16(body)


def read_answer(slave: int, function: int, regs: list[int]) -> bytes:
    """The inverter's answer to a read, rebuilt from register values (never sent to the stick: it makes the
    cloud's copy of an upload, see collection.narrow)."""
    if function not in (FC_READ_HOLDING, FC_READ_INPUT) or not 1 <= len(regs) <= MAX_READ:
        raise ValueError(f"not a read answer: function {function:#x}, {len(regs)} registers")
    data = b"".join((r & 0xFFFF).to_bytes(2, "big") for r in regs)
    body = bytes((slave, function, len(data))) + data
    return body + crc16(body)


def parse_read_request(frame: bytes) -> tuple[int, int, int, int] | None:
    """(slave, function, start, count) of a read request (0x03 or 0x04), else None."""
    if len(frame) != 8 or frame[1] not in (FC_READ_HOLDING, FC_READ_INPUT) or not crc_ok(frame):
        return None
    return frame[0], frame[1], int.from_bytes(frame[2:4], "big"), int.from_bytes(frame[4:6], "big")


def parse_read_response(resp: bytes, slave: int, function: int, count: int) -> list[int]:
    """Register values of a read answer; raises ModbusError on anything unexpected."""
    if len(resp) < 5:
        raise ModbusError(f"short response {resp.hex()}")
    if not crc_ok(resp):
        raise ModbusError(f"bad CRC {resp.hex()}")
    if resp[0] != slave:
        raise ModbusError(f"answer from slave {resp[0]}")
    if resp[1] == function | 0x80:
        raise ModbusError(f"exception code {resp[2]}")
    if resp[1] != function:
        raise ModbusError(f"unexpected function {resp[1]:#x}")
    n = resp[2]
    if n != count * 2 or len(resp) != 3 + n + 2:
        raise ModbusError(f"expected {count} registers, got {resp.hex()}")
    data = resp[3:3 + n]
    return [int.from_bytes(data[i:i + 2], "big") for i in range(0, n, 2)]


def words_from_exchange(cmd_hex: str, data_hex: str | None) -> dict[int, int]:
    """{address: word} from one passthrough item (request + raw answer); empty if unusable."""
    try:
        req = parse_read_request(bytes.fromhex(cmd_hex))
        if req is None or not data_hex:
            return {}
        slave, function, start, count = req
        regs = parse_read_response(bytes.fromhex(data_hex), slave, function, count)
    except (ValueError, ModbusError):
        return {}
    return {start + i: v for i, v in enumerate(regs)}
