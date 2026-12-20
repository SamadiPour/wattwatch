"""The stick's own read list: the wide stand-in for the cloud's, the cloud's copy of an upload, the guard."""

from __future__ import annotations

import asyncio
import datetime as dt
import json

import pytest
from fakes import CLOUD_COLLECTION as CLOUD
from fakes import RegisterBank

from wattwatch.protocol import collection, modbus, registers, safety, stick
from wattwatch.transports import link as link_mod
from wattwatch.transports.link import CloudMode, CollectionMode, StickLink

BANK = RegisterBank({a: (a * 7 + 3) & 0xFFFF for a in range(0x0000, 0x0340)})


def read_of(frame_hex: str) -> tuple[int, int]:
    req = modbus.parse_read_request(bytes.fromhex(frame_hex))
    assert req is not None
    return req[2], req[3]


def content(frames: list[str], bank: RegisterBank = BANK) -> list[dict]:
    return [{"cmd": f, "data": bank.answer(bytes.fromhex(f)).hex().upper()} for f in frames]


def upload(frames: list[str], bank: RegisterBank = BANK) -> dict:
    now = dt.datetime.now().isoformat(timespec="seconds")
    return {"method": stick.METHOD_UP,
            "params": {"mainDeviceId": "1", "localDateTime": now, "content": content(frames, bank)},
            "traceId": "t", "deviceId": "s", "version": "1.0.0"}


def response(frames: list[str]) -> dict:
    return stick.stick_down("trace-1", collection.REPLY_DATA, {"data": {"collection": frames}})[1]


# ----- the lists -----

def test_the_wide_list_stands_in_for_the_cloud_list():
    wide = collection.widen(CLOUD)
    assert wide is not None and len(wide) <= collection.MAX_READS
    spans = [read_of(f) for f in wide]
    assert spans == sorted(spans)
    assert all(c <= collection.MAX_REGISTERS for _, c in spans)
    for f in CLOUD:  # every read of the cloud's is inside one of the wide reads
        s, c = read_of(f)
        assert any(ws <= s and s + c <= ws + wc for ws, wc in spans), f
    assert "0103014000018422" in wide  # the cloud's read wattwatch does not map is kept as it is
    safety.check_collection(wide, frozenset(CLOUD))


def test_the_wide_list_reads_everything_the_polls_read():
    """Every register of wattwatch's own read plan (what the polls of 0.5.2 read) is in the stick's reads."""
    spans = [read_of(f) for f in collection.widen(CLOUD)]
    for plan in registers.TIERS.values():
        for _, blocks in plan:
            for start, count in blocks:
                for addr in range(start, start + count):
                    assert any(s <= addr < s + c for s, c in spans), hex(addr)


def test_the_wide_list_covers_what_the_cloud_list_leaves_out():
    spans = [read_of(f) for f in collection.widen(CLOUD)]
    for addr in (registers.STATE_ADDR, registers.CHARGE_STAGE_ADDR, 0x0154, 0x0088, 0x008B, 0x0198, 0x019A,
                 0x0320, 0x0330, 0x0335, 0x0218, 0x0219, 0x021A, 0x021C, 0x0220, 0x0099, 0x009D, 0x01A1, 0x01A2,
                 0x0260, 0x026D, 0x4100, 0x414B, registers.CLOCK_ADDR):
        assert any(s <= addr < s + c for s, c in spans), hex(addr)


def test_wide_spans_are_reads_wattwatch_may_make():
    for s, c in collection.WIDE:
        safety.check_local_frame(modbus.build_read(s, c))


def test_no_wide_list_for_odd_cloud_lists():
    write = modbus.crc16(bytes([1, 6, 0x41, 2, 0, 1]))
    assert collection.widen([*CLOUD, (bytes([1, 6, 0x41, 2, 0, 1]) + write).hex()]) is None
    assert collection.widen([*CLOUD, modbus.build_read(0x0042, 0x11).hex()]) is None  # longer than 16
    many = [modbus.build_read(0x5000 + i, 1).hex() for i in range(collection.MAX_READS)]
    assert collection.widen([*CLOUD, *many]) is None  # more reads than MAX_READS


def test_narrow_gives_the_cloud_the_answers_to_its_own_list():
    wide = collection.widen(CLOUD)
    narrowed = collection.narrow(content(wide), CLOUD)
    expected = content(CLOUD)
    assert [i["cmd"] for i in narrowed] == CLOUD
    assert [bytes.fromhex(i["data"]) for i in narrowed] == [bytes.fromhex(i["data"]) for i in expected]
    assert collection.narrow(expected, CLOUD) is None  # already the cloud's


def test_narrow_passes_on_an_exception_answer():
    wide = collection.widen(CLOUD)
    items = content(wide)
    exc = bytes([1, 0x83, 2])
    i = next(n for n, f in enumerate(wide) if read_of(f) == (0x0190, 0x10))
    items[i]["data"] = (exc + modbus.crc16(exc)).hex().upper()
    narrowed = {x["cmd"]: x["data"] for x in collection.narrow(items, CLOUD)}
    assert narrowed["010301950003141B"] == items[i]["data"]
    assert narrowed["0103019B0002B418"] == items[i]["data"]
    assert collection.unanswered(items) == [wide[i]]


def test_read_answer_matches_the_inverter():
    f = modbus.build_read(0x0050, 4)
    regs = modbus.parse_read_response(BANK.answer(f), 1, 3, 4)
    assert modbus.read_answer(1, 3, regs) == BANK.answer(f)
    with pytest.raises(ValueError):
        modbus.read_answer(1, 6, [1])


# ----- the guard -----

def test_guard_on_read_lists():
    wide = collection.widen(CLOUD)
    safety.check_local_message(response(wide), frozenset(CLOUD))
    with pytest.raises(safety.ReadOnlyViolation):  # 0x0140 is not in the map and not the cloud's here
        safety.check_local_message(response(wide))
    body = bytes([1, 6, 0x41, 2, 0, 1])
    with pytest.raises(safety.ReadOnlyViolation):
        safety.check_local_message(response([*wide[:3], (body + modbus.crc16(body)).hex()]), frozenset(CLOUD))
    with pytest.raises(safety.ReadOnlyViolation):  # longer than the cloud ever reads
        safety.check_local_message(response([modbus.build_read(0x0042, 0x11).hex()]), frozenset(CLOUD))
    with pytest.raises(safety.ReadOnlyViolation):
        safety.check_local_message(response([]))


# ----- the link -----

class Wire:
    """Records what the link sends to the stick and to the cloud."""

    def __init__(self) -> None:
        self.to_stick: list[dict] = []
        self.to_cloud: list[dict] = []
        self.events: list[tuple[str, str]] = []
        self.saved: dict = {}

    async def stick(self, suffix: str, payload: bytes):
        self.to_stick.append(json.loads(payload))

    async def cloud(self, suffix: str, payload: bytes):
        self.to_cloud.append(json.loads(payload))

    def lists(self) -> list[list[str]]:
        return [m["params"]["body"]["data"]["collection"] for m in self.to_stick
                if m.get("params", {}).get("funcKey") == collection.REPLY_DATA]


def make_link(mode: str = "wide", cloud_mode: str = "mirror", **kw) -> tuple[StickLink, Wire, list]:
    wire = Wire()
    link = StickLink("s", "inverter", CloudMode(cloud_mode), collection_mode=CollectionMode(mode), **kw)
    link.attach(wire.stick)
    link.upstream = wire.cloud
    link.upstream_ready = lambda: True
    link.on_event = lambda kind, msg, data: wire.events.append((kind, msg))
    link.on_collection = wire.saved.update
    words: list = []
    link.on_words = lambda w, source: words.append(w)
    return link, wire, words


async def settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def test_wide_mode_hands_the_stick_the_wide_list_and_the_cloud_its_own():
    link, wire, words = make_link()
    await link.on_cloud_downlink("rpc/request/x", stick.dumps(response(CLOUD)))
    assert wire.lists() == [collection.widen(CLOUD)]
    assert wire.saved["cloud_collection"] == CLOUD
    await link.on_uplink(stick.UP_SUFFIX, stick.dumps(upload(collection.widen(CLOUD))))
    await settle()
    sent = wire.to_cloud[-1]["params"]["content"]
    assert [i["cmd"] for i in sent] == CLOUD
    assert [bytes.fromhex(i["data"]) for i in sent] == [bytes.fromhex(i["data"]) for i in content(CLOUD)]
    assert registers.STATE_ADDR in words[-1] and registers.CHARGE_STAGE_ADDR in words[-1]
    assert link.stats["narrowed"] == 1
    assert link.collection_view()["in_use"] == "wide"
    assert len(wire.lists()) == 1  # nothing sent unasked: the stick already reads it


async def test_cloud_mode_passes_the_list_unchanged():
    link, wire, _ = make_link("cloud")
    payload = stick.dumps(response(CLOUD))
    await link.on_cloud_downlink("rpc/request/x", payload)
    assert wire.to_stick == [json.loads(payload)]
    up = upload(CLOUD)
    await link.on_uplink(stick.UP_SUFFIX, stick.dumps(up))
    await settle()
    assert wire.to_cloud[-1] == up
    assert len(wire.lists()) == 1


async def test_the_wide_list_goes_out_once_unasked():
    link, wire, _ = make_link(cloud_collection=CLOUD)
    await link.on_uplink(stick.UP_SUFFIX, stick.dumps(upload(CLOUD)))
    await settle()
    assert wire.lists() == [collection.widen(CLOUD)]
    await link.on_uplink(stick.UP_SUFFIX, stick.dumps(upload(CLOUD)))
    await settle()
    assert len(wire.lists()) == 1


async def test_nothing_unasked_outside_mirror_mode():
    link, wire, _ = make_link(cloud_mode="readonly", cloud_collection=CLOUD)
    await link.on_uplink(stick.UP_SUFFIX, stick.dumps(upload(CLOUD)))
    await settle()
    assert wire.lists() == []


async def test_rejected_wide_reads_send_wattwatch_back_to_the_cloud_list():
    link, wire, _ = make_link(cloud_collection=CLOUD)
    wide = collection.widen(CLOUD)
    bad = upload(wide)
    exc = bytes([1, 0x83, 2])
    bad["params"]["content"][9]["data"] = (exc + modbus.crc16(exc)).hex()
    for _ in range(link_mod.WIDE_STRIKES):
        await link.on_uplink(stick.UP_SUFFIX, stick.dumps(bad))
        await settle()
    assert link.collection_tripped and "did not answer" in link.collection_tripped
    assert wire.saved["collection_tripped"] == link.collection_tripped
    assert any(k == "collection" and m.startswith("back to") for k, m in wire.events)
    assert link.wanted_collection() == CLOUD
    await link.on_uplink(stick.UP_SUFFIX, stick.dumps(bad))
    await settle()
    assert wire.lists()[-1] == CLOUD  # the cloud's list goes back to the stick
    await link.on_cloud_downlink("rpc/request/y", stick.dumps(response(CLOUD)))
    assert wire.lists()[-1] == CLOUD
    link.set_collection_mode("wide")  # set again: armed again
    assert link.collection_tripped is None and link.wanted_collection() == wide


async def test_a_stick_that_drops_soon_after_taking_the_wide_list_trips_the_guard():
    link, _, _ = make_link(cloud_collection=CLOUD)
    await link.on_uplink(stick.UP_SUFFIX, stick.dumps(upload(collection.widen(CLOUD))))
    link.detach()
    assert link.collection_tripped and "went away" in link.collection_tripped


async def test_a_restart_of_wattwatch_is_not_the_stick_dropping():
    link, _, _ = make_link(cloud_collection=CLOUD)
    await link.on_uplink(stick.UP_SUFFIX, stick.dumps(upload(collection.widen(CLOUD))))
    link.shutting_down = True
    link.detach()
    assert link.collection_tripped is None


async def test_a_long_session_does_not_trip():
    link, _, _ = make_link(cloud_collection=CLOUD)
    await link.on_uplink(stick.UP_SUFFIX, stick.dumps(upload(collection.widen(CLOUD))))
    link._wide_since -= link_mod.WIDE_TRIAL + 1
    link.detach()
    assert link.collection_tripped is None
