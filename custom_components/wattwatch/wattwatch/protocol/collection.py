"""The stick's own read list, and the wider one wattwatch can hand it instead (sans-I/O).

At every connect the stick asks the cloud which Modbus reads to make (`stick.data.collection.request`); the
cloud answers with a list of RTU read frames (`stick.data.collection.response`, `body.data.collection`). The
stick runs that list against the inverter every few seconds and its periodic upload is the list with the
inverter's answers. The cloud's list leaves out values wattwatch shows (the inverter state, charge stage,
temperatures, fan, DC bus, most of the BMS block), and reading them with wattwatch's own requests is what
freezes the stick (docs/stick.md).

With `cloud.collection = "wide"` wattwatch hands the stick `widen(cloud list)` instead: the same number of
frames, each one a read the stick already makes or a wider one that covers it, so the stick does the reading
itself and is sent no extra requests. Before an upload goes to the cloud, `narrow()` turns it back into the
answers to the cloud's own list, rebuilt from the same register values, so the cloud sees what it asked for.
"""

from __future__ import annotations

from typing import Any

from . import modbus

FUNC_DATA = "stick.data.collection.request"
REPLY_DATA = "stick.data.collection.response"

MAX_REGISTERS = 16  # the longest read the cloud ever hands the stick; the wide list keeps to it

Span = tuple[int, int]
# Every span is a read wattwatch made on hardware (its member blocks in registers.py), one of the cloud's own, or
# (0x008F+15) part of the 0x0042+92 span wattwatch read before 0.5.0. Together they cover all of the cloud's list
# (as seen in 2026-12) and the values it leaves out, in as many reads.
WIDE: tuple[Span, ...] = (
    (0x0000, 0x0A),  # serial (cloud's own)
    (0x0010, 0x02),  # protocol version (cloud's own)
    (0x001A, 0x02),  # firmware version (cloud's own)
    (0x0042, 0x08),  # state, faults, alarms (cloud: 0x0044+1, 0x0046+4)
    (0x0050, 0x0E),  # grid and load (cloud: 0x0050+4, 0x0058+6)
    (0x0080, 0x0C),  # battery and BMS (cloud: 0x0080+2, 0x0084+2)
    (0x008F, 0x0F),  # BMS status, fault and alarm words, PV (cloud: 0x008F+4, 0x0096+3)
    (0x0150, 0x08),  # DC bus
    (0x0176, 0x01),  # charge stage
    (0x0190, 0x10),  # BMS block (cloud: 0x0195+3, 0x019B+2)
    (0x01B7, 0x10),  # energy counters (cloud's own)
    (0x0218, 0x0F),  # output voltage, frequency, current, power, load
    (0x0221, 0x08),  # output energy (cloud's own)
    (0x0275, 0x08),  # PV statistics (cloud's own)
    (0x0320, 0x02),  # fan
    (0x0330, 0x06),  # temperatures
)


def frames(message: dict[str, Any] | None) -> list[str] | None:
    """The read list in a collection response (hex frames, upper case), or None if it is not one."""
    params = (message or {}).get("params") or {}
    if params.get("funcKey") != REPLY_DATA:
        return None
    data = (params.get("body") or {}).get("data") or {}
    items = data.get("collection") if isinstance(data, dict) else None
    if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
        return None
    return [i.upper() for i in items]


def with_frames(message: dict[str, Any], new: list[str]) -> dict[str, Any]:
    """A copy of a collection response with another read list."""
    params = dict(message.get("params") or {})
    body = dict(params.get("body") or {})
    body["data"] = {**(body.get("data") or {}), "collection": list(new)}
    params["body"] = body
    return {**message, "params": params}


def _read(frame_hex: str) -> tuple[int, int] | None:
    """(start, count) of a function 0x03 read of slave 1, else None."""
    try:
        req = modbus.parse_read_request(bytes.fromhex(frame_hex))
    except ValueError:
        return None
    if req is None or req[0] != modbus.SLAVE or req[1] != modbus.FC_READ_HOLDING:
        return None
    return req[2], req[3]


def _covering(start: int, count: int, spans: tuple[Span, ...] | list[Span]) -> Span | None:
    return next(((s, c) for s, c in spans if s <= start and start + count <= s + c), None)


def widen(cloud: list[str]) -> list[str] | None:
    """The wide list for this cloud list: every WIDE span plus any cloud frame none of them covers, in address
    order. None when the result would not be a safe stand-in for the cloud's list: a cloud frame that is not a
    plain read, or more frames than the cloud's own list."""
    keep: list[Span] = []
    for f in cloud:
        read = _read(f)
        if read is None:
            return None
        if _covering(*read, WIDE) is None and read not in keep:
            keep.append(read)
    spans = sorted(set(WIDE) | set(keep))
    if len(spans) > len(cloud):
        return None
    return [modbus.build_read(s, c).hex().upper() for s, c in spans]


def is_wide(in_use: list[str] | None, cloud: list[str] | None) -> bool:
    """Whether the stick's reads (the cmds of an upload) are the wide list for this cloud list."""
    return bool(in_use and cloud) and in_use == widen(cloud)


def narrow(content: list[dict[str, Any]], cloud: list[str]) -> list[dict[str, Any]] | None:
    """An upload's content as the cloud's own list would have made it, or None if it already is (every cmd one
    of the cloud's). Each of the cloud's frames gets the inverter's answer rebuilt from the register values of
    the wider reads; where those have no usable answer, the stick's own answer to the wider read that covers
    the frame's first register (an exception answer applies unchanged, as it names no addresses)."""
    if not isinstance(content, list):
        return None
    cmds = [str(i.get("cmd", "")).upper() for i in content if isinstance(i, dict)]
    if all(c in cloud for c in cmds):
        return None
    words: dict[int, int] = {}
    spans: list[tuple[Span, Any]] = []  # (wide read, the stick's answer to it)
    for item in content:
        if not isinstance(item, dict):
            continue
        cmd = str(item.get("cmd", "")).upper()
        words.update(modbus.words_from_exchange(cmd, item.get("data")))
        read = _read(cmd)
        if read is not None:
            spans.append((read, item.get("data")))
    out: list[dict[str, Any]] = []
    for f in cloud:
        read = _read(f)
        if read is None:
            continue
        start, count = read
        regs = [words.get(start + i) for i in range(count)]
        if all(r is not None for r in regs):
            data = modbus.read_answer(modbus.SLAVE, modbus.FC_READ_HOLDING, regs).hex().upper()
        else:
            data = next((d for (s, c), d in spans if s <= start < s + c), None)
        out.append({"cmd": f, "data": data})
    return out


def unanswered(content: list[dict[str, Any]]) -> list[str]:
    """The cmds of an upload that got no usable answer from the inverter."""
    return [str(i.get("cmd", "")).upper() for i in content
            if isinstance(i, dict) and not modbus.words_from_exchange(str(i.get("cmd", "")), i.get("data"))]
