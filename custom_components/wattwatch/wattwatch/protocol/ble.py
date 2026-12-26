"""The Wi-Fi stick's local Bluetooth protocol (sans-I/O).

The stick also speaks Bluetooth LE, for the vendor's app: one characteristic for both directions, which tunnels
Modbus reads to the inverter in AES frames. From dimagord/wattseek-ble (PROTOCOL.md, MIT), checked on a MARSRIVA
unit. A frame:

    2  length of everything after these two bytes (all numbers big-endian)
    2  protocol id, 6
    2  length of the plain content before zero-padding
    1  device address, 1
    1  function: 0x17 a tunnelled Modbus frame, 0x18 set a parameter of the stick, 0x19 query one
    n  AES-128-CBC of the content padded to 16, with the key as the IV
    2  CRC-16/Modbus of everything before it

The content starts with a 9-byte id (zeros from the app, the stick's own in its answers) and a 5-byte header. A read
is sent without its first two bytes (slave 1, function 0x03), and its answer comes without them too: byte count,
data and the inverter's Modbus CRC. The stick declares two bytes more than that, also when they do not fit into the
encrypted part (15 registers). It sends 0x18 status frames on its own.

wattwatch sends two kinds of frame only: `UNLOCK`, the fixed frame the vendor's app opens every session with (it
hands the stick the app's own key and changes nothing), and reads (`wrap_read`). There is no builder for anything
else, and `safety.check_ble_frame` checks every frame before it goes out.
"""

from __future__ import annotations

from . import aes, modbus

SERVICE_UUID = "000000ff-0000-1000-8000-00805f9b34fb"
CHAR_UUID = "0000ff01-0000-1000-8000-00805f9b34fb"

PROTOCOL_ID = 6
DEVICE_ADDRESS = 1
TUNNEL = 0x17
SET_PARAMETER = 0x18
MAX_FRAME = 1024  # longer than any answer: a length above this means the stream is out of step

# Both keys are constants of the vendor's app, the same for every unit.
_KEY = b"sxd_aiot_key_001"
_APP_KEY = b"shuoxd_aiot_local_wireless_key01"
_ID = b"000000000"
_READ_HEADER = _ID + b"\x69\x55\x43\x6c\x6c"
_SET_HEADER = _ID + b"\x69\x55\x4a\x6c\x6c"
_HEADER = len(_READ_HEADER)
_PARAM_APP_KEY = 54
_READ = bytes((modbus.SLAVE, modbus.FC_READ_HOLDING))


def _frame(function: int, content: bytes) -> bytes:
    padded = content + bytes(-len(content) % 16)
    body = (PROTOCOL_ID.to_bytes(2, "big") + len(content).to_bytes(2, "big") + bytes((DEVICE_ADDRESS, function))
            + aes.cbc_encrypt(padded, _KEY, _KEY))
    out = (len(body) + 2).to_bytes(2, "big") + body
    return out + modbus.crc16(out)[::-1]  # the outer CRC is big-endian, unlike Modbus's own


UNLOCK = _frame(SET_PARAMETER, _SET_HEADER + _PARAM_APP_KEY.to_bytes(2, "big") + len(_APP_KEY).to_bytes(2, "big")
                + _APP_KEY)


def wrap_read(rtu: bytes) -> bytes:
    """The Bluetooth frame for a Modbus read request (`modbus.build_read`)."""
    if modbus.parse_read_request(rtu) is None or rtu[:2] != _READ:
        raise ValueError(f"not a read of slave 1: {rtu[:8].hex()}")
    return _frame(TUNNEL, _READ_HEADER + rtu[2:])


def open_frame(frame: bytes) -> tuple[int, bytes] | None:
    """(function, content) of a complete frame, or None if it is damaged or something else. The content can be
    shorter than declared (see above)."""
    if (len(frame) < 26 or (len(frame) - 10) % 16 or int.from_bytes(frame[:2], "big") != len(frame) - 2
            or int.from_bytes(frame[2:4], "big") != PROTOCOL_ID or modbus.crc16(frame[:-2])[::-1] != frame[-2:]):
        return None
    size = int.from_bytes(frame[4:6], "big")
    return frame[7], aes.cbc_decrypt(frame[8:-2], _KEY, _KEY)[:size]


def unwrap_read(frame: bytes) -> bytes | None:
    """The Modbus read request inside one of our own frames, or None if it holds anything else (for the guard)."""
    opened = open_frame(frame)
    if opened is None or opened[0] != TUNNEL or not opened[1].startswith(_READ_HEADER):
        return None
    return _READ + opened[1][_HEADER:]


def parse_answer(frame: bytes) -> list[int] | None:
    """The registers in a read answer; None for the stick's status frames and anything damaged. An answer does not
    say which read it belongs to: the caller sends one read at a time and checks the number of registers."""
    opened = open_frame(frame)
    if opened is None or opened[0] != TUNNEL:
        return None
    content = opened[1]
    if len(content) <= _HEADER:
        return None
    n = content[_HEADER]
    rtu = _READ + content[_HEADER:_HEADER + 1 + n + 2]
    try:
        return modbus.parse_read_response(rtu, modbus.SLAVE, modbus.FC_READ_HOLDING, n // 2)
    except modbus.ModbusError:
        return None


class FrameBuffer:
    """Puts notifications (a frame arrives in pieces) back together."""

    def __init__(self) -> None:
        self._data = bytearray()

    def feed(self, chunk: bytes) -> list[bytes]:
        self._data += chunk
        frames = []
        while len(self._data) >= 4:
            size = int.from_bytes(self._data[:2], "big") + 2
            if size > MAX_FRAME or int.from_bytes(self._data[2:4], "big") != PROTOCOL_ID:
                self._data.clear()  # out of step: the next frame starts with the next notification
                break
            if len(self._data) < size:
                break
            frames.append(bytes(self._data[:size]))
            del self._data[:size]
        return frames
