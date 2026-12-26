"""The Bluetooth relay's side of wattwatch: posts over HTTP, stored once, at the right time, and only then answered."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import struct
import time

import pytest
from fakes import BLE_ADDRESS, STICK_ID, FakeBle, FakeStick, RegisterBank, wait_for
from test_web import call

from wattwatch import config
from wattwatch.core import app as app_module
from wattwatch.core.app import App
from wattwatch.protocol import registers
from wattwatch.sinks.mqtt import MqttSink
from wattwatch.transports import ble as ble_transport
from wattwatch.transports import relay
from wattwatch.transports.ble import BleLink

TOKEN = "relay-token"
WORDS = {0x0042: 3, 0x0050: 2305, 0x0053: (-640) & 0xFFFF, 0x0080: 540, 0x0084: 98, 0x008B: 240}


def words(**change) -> dict[int, int]:
    return WORDS | {int(k[1:], 16): v for k, v in change.items()}


def blocks(values: dict[int, int], spans=registers.RELAY_PLAN["live"]) -> list:
    return [[start, "".join(f"{values.get(start + i, 0):04X}" for i in range(count))] for start, count in spans]


def reading(seq: int, age: float = 1.0, values: dict[int, int] | None = None, **kw) -> dict:
    return {"seq": seq, "age": age, "blocks": blocks(values or WORDS, **kw)}


def message(*readings: dict, plan: str | None = None, **info) -> dict:
    return {"v": 1, "relay": {"id": "20500d000001", "fw": "1.0.0", "ble": True, "ble_rssi": -61, "queued": 0, **info},
            "plan": plan, "readings": list(readings)}


def make_cfg(tmp_path, **relay_kw) -> config.Config:
    cfg = config.Config(data_dir=str(tmp_path))
    cfg.server = config.Server(listen="127.0.0.1:0", tls=False)
    cfg.web = config.Web(enabled=True, listen="127.0.0.1:0", token="web-token")
    cfg.poll = config.Poll(interval=0)
    cfg.relay = config.Relay(enabled=True, token=TOKEN, **relay_kw)
    return cfg


@pytest.fixture
async def app(tmp_path):
    a = App(make_cfg(tmp_path))
    await a.start()
    yield a
    await a.stop()


async def post(app, msg, token=TOKEN):
    status, _, body = await asyncio.to_thread(call, app, "/api/v1/relay", "POST", json.dumps(msg), token)
    return status, json.loads(body)


async def test_only_with_the_relays_own_token(app):
    assert (await post(app, message(), None))[0] == 401
    assert (await post(app, message(), "web-token"))[0] == 401
    assert (await post(app, message()))[0] == 200


async def test_the_answer_hands_out_the_read_plan_once(app):
    _, answer = await post(app, message())
    assert answer["interval"] == 30 and answer["seq"] == 0
    assert [0x0042, 0x5C, 1] in answer["reads"] and [0x4100, 0x44, 10] in answer["reads"]
    assert [0x0000, 0x0A, 120] in answer["reads"]
    _, answer = await post(app, message(plan=answer["plan"]))
    assert "reads" not in answer


async def test_a_reading_is_in_the_database_before_the_answer(app):
    status, answer = await post(app, message(reading(5)))
    assert status == 200 and answer["seq"] == 5
    with sqlite3.connect(app.db.path) as db:  # another connection: sees committed rows only
        assert db.execute("SELECT source, grid_voltage, grid_power, battery_soc FROM samples").fetchall() \
            == [("relay", 230.5, 640.0, 98.0)]
    runner = app.runners["inverter"]
    assert runner.reading["inverter_state"] == "grid_mode" and runner.reading_age < 3
    st = app.status(runner)
    assert st["connected"] and not st["stick_connected"] and st["relay"]["inverter"]
    status, _, _ = await asyncio.to_thread(call, app, "/healthz")
    assert status == 200


async def test_a_repeated_post_is_stored_once_also_after_a_restart(app, tmp_path):
    batch = message(reading(7, 40), reading(8, 10))
    await post(app, batch)
    assert (await post(app, batch))[1]["seq"] == 8
    await app.stop()
    again = App(make_cfg(tmp_path))
    await again.start()
    try:
        _, answer = await post(again, message(reading(8, 20), reading(9)))
        assert answer["seq"] == 9 and again.relay.describe()["repeated"] == 1
        rows = await again.db.query("SELECT COUNT(*) AS n FROM samples")
        assert rows[0]["n"] == 3
    finally:
        await again.stop()


async def test_held_readings_are_history(app):
    """After an outage the backlog comes first: stored at its own times, never shown as the current state."""
    seen: list = []
    app.bus.subscribe("reading", lambda item: seen.append(item[1]))
    await post(app, message(reading(1, 600, words(x0050=0, x0042=5)), reading(2, 300, words(x0050=0, x0042=5)),
                            reading(3, 2)))
    assert [r["inverter_state"] for r in seen] == ["grid_mode"]
    rows = await app.db.query("SELECT ts, inverter_state FROM samples ORDER BY ts")
    assert [r["inverter_state"] for r in rows] == ["battery_mode", "battery_mode", "grid_mode"]
    assert time.time() - rows[0]["ts"] == pytest.approx(600, abs=3)
    assert app._rollup_from["inverter"] == rows[0]["ts"]  # their hours are summarised again
    assert app.relay.describe()["late"] == 2


async def test_bad_posts_are_refused_and_store_nothing(app):
    good = reading(1)
    for bad in (message() | {"v": 2}, message() | {"relay": {}}, message() | {"readings": {}},
                message(good | {"age": -1}), message(good | {"blocks": [[0x42, "0"]]}),
                message(good | {"blocks": [[0xFFFF, "00000000"]]}), message(reading(2), good),
                message(good | {"seq": None}), message(*[reading(i, spans=((0x0050, 4),)) for i in range(1, 66)])):
        assert (await post(app, bad))[0] == 400
    assert await app.db.query("SELECT * FROM samples") == []


async def test_the_stick_and_the_relay_feed_one_inverter(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg.devices = [config.Device("*", "house")]
    app = App(cfg)
    await app.start()
    stick = FakeStick(app.server.port, RegisterBank({0x0050: 2290}), tls=False)
    try:
        await post(app, message(reading(1)))
        assert list(app.runners) == ["house"] and app.runners["house"].link.stick_id == ""
        await stick.start()
        await wait_for(lambda: app.runners["house"].link.attached)
        assert app.runners["house"].reading["battery_soc"] == 98  # the relay's values are still there
        await stick.upload([(0x0050, 4)])
        await wait_for(lambda: app.runners["house"].reading["source"] == "upload")
        await post(app, message(reading(2)))
        assert app.runners["house"].reading["source"] == "relay" and list(app.links) == [STICK_ID]
    finally:
        await stick.close()
        await app.stop()


async def test_next_to_an_inverter_wattwatch_reads_over_bluetooth_itself(tmp_path, monkeypatch):
    monkeypatch.setattr(ble_transport, "UNLOCK_WAIT", 0.0)
    near = FakeBle(RegisterBank(words(x0050=2200)))
    monkeypatch.setattr(app_module, "BleLink", type("Link", (BleLink,), {
        "__init__": lambda self, address, name: BleLink.__init__(self, address, name, opener=near.opener)}))
    cfg = make_cfg(tmp_path)
    cfg.devices = [config.Device(name="near", transport="ble", address=BLE_ADDRESS),
                   config.Device("*", "far")]
    app = App(cfg)
    await app.start()
    try:
        await post(app, message(reading(1)))
        await wait_for(lambda: app.runners["near"].reading is not None)
        near_st, far_st = (app.status(app.runners[d]) for d in ("near", "far"))
        assert near_st["relay"] is None and near_st["connected"] and near_st["transport"] == "ble"
        assert far_st["relay"]["inverter"] and far_st["connected"] and not far_st["stick_connected"]
        assert app.runners["near"].reading["grid_voltage"] == 220.0
        assert app.runners["far"].reading["grid_voltage"] == 230.5
        assert (await asyncio.to_thread(call, app, "/healthz"))[0] == 200
        sink = MqttSink(app, config.Mqtt())
        assert "inverter_energy_today" in sink.discovery("far")["cmps"]
        assert "inverter_energy_today" not in sink.discovery("near")["cmps"]  # only the relay reads it
    finally:
        await app.stop()


async def test_link_events(app):
    events: list = []
    app.bus.subscribe("event", lambda item: events.append(item[2]))
    await post(app, message(reading(1)))
    await post(app, message(ble=False, ble_rssi=None))
    await post(app, message(reading(2)))
    st = app.relay.relays["20500d000001"]
    st.seen -= 1000
    app.status_changed(app.runners["inverter"])
    assert not app.status(app.runners["inverter"])["connected"]
    await post(app, message(reading(3)))
    assert events == ["Bluetooth relay lost the inverter", "Bluetooth relay linked to the inverter",
                      "Bluetooth relay not reporting", "Bluetooth relay back"]


def image(version: str, project: str = relay.FIRMWARE_PROJECT) -> bytes:
    head = b"\xe9" + bytes(31)
    return head + struct.pack("<I4x8x32s32s", 0xABCD5432, version.encode(), project.encode()) + bytes(1000)


async def test_firmware_is_offered_to_relays_on_another_version(tmp_path):
    path = tmp_path / "relay.bin"
    path.write_bytes(image("1.1.0"))
    app = App(make_cfg(tmp_path, firmware=str(path)))
    await app.start()
    try:
        assert (await post(app, message()))[1]["firmware"] == "1.1.0"
        assert "firmware" not in (await post(app, message(fw="1.1.0")))[1]
        status, _, body = await asyncio.to_thread(call, app, "/api/v1/relay/firmware", "GET", None, TOKEN)
        assert status == 200 and body == path.read_bytes()
        status, headers, body = await asyncio.to_thread(call, app, "/api/v1/relay/firmware", "GET", None, TOKEN,
                                                        {"Accept-Encoding": "gzip"})  # as a reverse proxy asks
        assert headers["Content-Length"] == str(len(path.read_bytes())) and "Content-Encoding" not in headers
        assert (await asyncio.to_thread(call, app, "/api/v1/relay/firmware"))[0] == 401
        app.relay._firmware = None
        path.write_bytes(image("9.9.9", "something-else"))
        assert "firmware" not in (await post(app, message()))[1]
    finally:
        await app.stop()


async def test_without_a_relay_there_is_no_endpoint(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg.relay = config.Relay()
    app = App(cfg)
    await app.start()
    try:
        assert (await post(app, message()))[0] == 404
    finally:
        await app.stop()


def test_config():
    cfg = config.from_dict({"relay": {"enabled": True, "token": "t"}, "devices": [{"stick_id": "*", "name": "home"}]})
    assert cfg.relay_device == "home"
    ble = {"transport": "ble", "address": BLE_ADDRESS, "name": "near"}
    cfg = config.from_dict({"relay": {"enabled": True, "token": "t"}, "devices": [ble, {"name": "far"}]})
    assert cfg.relay_device == "far"
    with pytest.raises(ValueError, match="one Bluetooth connection"):
        config.from_dict({"relay": {"enabled": True, "token": "t", "device": "near"}, "devices": [ble]})
    for bad in ({"enabled": True}, {"enabled": True, "token": "t", "interval": 1}):
        with pytest.raises(ValueError, match="relay"):
            config.from_dict({"relay": bad})
    with pytest.raises(ValueError, match="web"):
        config.from_dict({"relay": {"enabled": True, "token": "t"}, "web": {"enabled": False}})


def test_the_plan_covers_every_register():
    read = {a for spans in registers.RELAY_PLAN.values() for s, c in spans for a in range(s, s + c)}
    assert [s for r in registers.REGISTERS if r.relay for s in registers.TIERS.values()
            for (start, count), _ in s if start <= r.address < start + count] == []  # rightly marked relay-only
    named = {r.address + i for r in registers.REGISTERS for i in range(r.words)}
    named |= set(range(registers.SERIAL_WORDS)) | {registers.PROTOCOL_ADDR, registers.FIRMWARE_ADDR}
    named |= {s.address for s in registers.ENUM_SETTINGS} | {registers.STATE_ADDR, registers.CHARGE_STAGE_ADDR}
    assert named <= read


def test_the_relay_accepts_the_plan_at_the_shortest_interval():
    """The firmware refuses plans with more reads than seconds between readings, or more than 24 (plan_valid)."""
    plan = relay.read_plan(15, 15)
    assert len(plan) <= min(15, 24) and all(1 <= count <= 125 for _, count, _ in plan)
