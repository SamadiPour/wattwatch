"""Read-only guard.

wattwatch never changes an inverter. Every message wattwatch itself sends to the stick passes
`check_local_message`, which only lets through:

- Modbus passthrough whose every frame is a CRC-valid function 0x03 read of slave 1 inside the register
  map's own address ranges (`registers.ALLOWED_READ_RANGES`), and
- answers to the stick's housekeeping requests (register, time sync, "no firmware update"), and
- a read list for the stick's own uploads (`collection.REPLY_DATA`) whose every frame is a function 0x03 read
  of slave 1, at most 16 registers, inside the register map's ranges or one of the cloud's own list's frames.

There is no write builder anywhere in the code base. In `readonly` cloud mode, `cloud_readonly_verdict`
decides what the vendor cloud may send: read requests (any address) and housekeeping answers that do
not offer firmware.
"""

from __future__ import annotations

from typing import Any

from . import collection, modbus, registers, stick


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


def check_collection(frames: list[Any] | None, cloud_frames: frozenset[str] | set[str] = frozenset()) -> None:
    """A read list wattwatch hands the stick: plain short reads of the map, or the cloud's own frames."""
    if not isinstance(frames, list) or not frames:
        raise ReadOnlyViolation("read list without frames")
    for f in frames:
        try:
            frame = bytes.fromhex(f)
        except (TypeError, ValueError) as e:
            raise ReadOnlyViolation(f"frame is not hex: {f!r}") from e
        req = modbus.parse_read_request(frame)
        if req is None or req[0] != modbus.SLAVE or req[1] != modbus.FC_READ_HOLDING \
                or not 1 <= req[3] <= collection.MAX_REGISTERS:
            raise ReadOnlyViolation(f"not a short read: {frame[:8].hex()}")
        if f.upper() not in cloud_frames:
            check_local_frame(frame)


def check_local_message(message: dict[str, Any], cloud_frames: frozenset[str] | set[str] = frozenset()
                        ) -> dict[str, Any]:
    """Raise ReadOnlyViolation unless wattwatch may send this message to the stick. `cloud_frames`: the frames
    of the cloud's own read list, which a read list wattwatch sends may contain."""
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
        if func == collection.REPLY_DATA:
            check_collection(collection.frames(message) or [], cloud_frames)
            return message
        if func not in stick.HOUSEKEEPING_REPLIES:
            raise ReadOnlyViolation(f"stick command {func!r} is not a housekeeping answer")
        if func == stick.REPLY_OTA and ((params.get("body") or {}).get("data") or {}).get("hasUpdate"):
            raise ReadOnlyViolation("wattwatch never offers firmware")
        return message
    raise ReadOnlyViolation(f"method {method!r} is not allowed")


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
