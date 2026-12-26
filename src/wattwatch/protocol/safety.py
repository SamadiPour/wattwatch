"""Read-only guard.

wattwatch never changes an inverter. Every message wattwatch itself sends to the stick passes
`check_local_message`, which only lets through:

- Modbus passthrough whose every frame is a CRC-valid function 0x03 read of slave 1 inside the register
  map's own address ranges (`registers.ALLOWED_READ_RANGES`), and
- answers to the stick's housekeeping requests (register, time sync, "no firmware update").

Over Bluetooth every frame passes `check_ble_frame`, which lets through the same reads and the fixed frame that
opens a session (`ble.UNLOCK`).

There is no write builder anywhere in the code base. In `readonly` cloud mode, `cloud_readonly_verdict`
decides what the vendor cloud may send: read requests (any address) and housekeeping answers that do
not offer firmware.
"""

from __future__ import annotations

from typing import Any

from . import ble, modbus, registers, stick


class ReadOnlyViolation(ValueError):
    """Something that is not a known read was about to be sent to the stick."""


def is_read_frame(frame: bytes) -> bool:
    """Any CRC-valid Modbus read request (0x03/0x04), at any address."""
    req = modbus.parse_read_request(frame)
    return req is not None and 1 <= req[3] <= modbus.MAX_READ


def check_local_frame(frame: bytes) -> bytes:
    req = modbus.parse_read_request(frame)
    if req is None:
        raise ReadOnlyViolation(f"not a read request: {frame[:8].hex()}")
    slave, function, start, count = req
    if slave != modbus.SLAVE or function != modbus.FC_READ_HOLDING or not 1 <= count <= modbus.MAX_READ:
        raise ReadOnlyViolation(f"unexpected read {frame.hex()}")
    if not any(lo <= start and start + count <= hi for lo, hi in registers.ALLOWED_READ_RANGES):
        raise ReadOnlyViolation(f"read {start:#06x}+{count} is outside the register map")
    return frame


def check_local_message(message: dict[str, Any]) -> dict[str, Any]:
    """Raise ReadOnlyViolation unless wattwatch may send this message to the stick."""
    method = message.get("method")
    params = message.get("params") or {}
    if method == stick.METHOD_DOWN:
        cmds = params.get("cmds")
        if not isinstance(cmds, list) or not cmds:
            raise ReadOnlyViolation("passthrough without frames")
        for cmd in cmds:
            try:
                frame = bytes.fromhex(cmd)
            except (TypeError, ValueError) as e:
                raise ReadOnlyViolation(f"frame is not hex: {cmd!r}") from e
            check_local_frame(frame)
        return message
    if method == stick.METHOD_STICK_DOWN:
        func = params.get("funcKey")
        if func not in stick.HOUSEKEEPING_REPLIES:
            raise ReadOnlyViolation(f"stick command {func!r} is not a housekeeping answer")
        if func == stick.REPLY_OTA and ((params.get("body") or {}).get("data") or {}).get("hasUpdate"):
            raise ReadOnlyViolation("wattwatch never offers firmware")
        return message
    raise ReadOnlyViolation(f"method {method!r} is not allowed")


def check_ble_frame(frame: bytes) -> bytes:
    """Raise ReadOnlyViolation unless wattwatch may send this frame over Bluetooth. It opens the finished frame, so
    it judges what goes out and not what was meant to."""
    if frame == ble.UNLOCK:
        return frame
    rtu = ble.unwrap_read(frame)
    if rtu is None:
        raise ReadOnlyViolation(f"not a read request over Bluetooth: {frame[:8].hex()}")
    check_local_frame(rtu)
    return frame


def cloud_readonly_verdict(message: dict[str, Any] | None) -> tuple[bool, str]:
    """(allowed, reason) for one message from the vendor cloud in readonly mode."""
    if message is None:
        return False, "unreadable message"
    method = message.get("method")
    params = message.get("params") or {}
    if method == stick.METHOD_DOWN:
        cmds = params.get("cmds")
        if not isinstance(cmds, list) or not cmds:
            return False, "passthrough without frames"
        for cmd in cmds:
            try:
                frame = bytes.fromhex(cmd)
            except (TypeError, ValueError):
                return False, "frame is not hex"
            if not is_read_frame(frame):
                return False, f"not a read: {frame[:8].hex()}"
        return True, "read request"
    if method == stick.METHOD_STICK_DOWN:
        func = params.get("funcKey")
        if func not in stick.HOUSEKEEPING_REPLIES:
            return False, f"stick command {func}"
        if func == stick.REPLY_OTA and ((params.get("body") or {}).get("data") or {}).get("hasUpdate"):
            return False, "firmware offer"
        return True, "housekeeping answer"
    return False, f"method {method}"
