"""Bluetooth: the frames, the link (against a fake stick, no adapter or bleak needed) and the daemon on top of it."""

from __future__ import annotations

import asyncio
import sys

import pytest
from fakes import BLE_ADDRESS, FakeBle, RegisterBank, ble_answer, wait_for

from wattwatch import config
from wattwatch.cli.main import main
from wattwatch.core import app as app_module
from wattwatch.core.app import App
from wattwatch.protocol import aes, ble, modbus, registers
from wattwatch.sinks import prometheus
from wattwatch.sinks.mqtt import MqttSink
from wattwatch.transports import ble as transport
from wattwatch.transports.ble import BleLink
from wattwatch.transports.link import LinkError

WORDS = {0x0042: 3, 0x0046: 0, 0x0047: 0, 0x0048: 0, 0x0049: 0, 0x0050: 2310, 0x0053: 0xFF00, 0x005B: 720,
         0x0080: 533, 0x0081: 0xFFF6, 0x0084: 98, 0x0154: 4303, 0x0331: 420,
         **{i: int.from_bytes(b"80250900000001"[2 * i:2 * i + 2], "big") for i in range(7)}}


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    for name, value in {"UNLOCK_WAIT": 0.0, "ANSWER_TIMEOUT": 0.15, "LATE_ANSWER": 0.1, "RETRY_MIN": 0.02,
                        "RETRY_MAX": 0.02, "RECONNECT_WAIT": 0.5}.items():
        monkeypatch.setattr(transport, name, value)


# ----- frames -----

def test_aes_matches_the_published_vectors():
    key = bytes(range(16))  # FIPS-197, appendix C.1
    block = bytes.fromhex("00112233445566778899aabbccddeeff")
    assert aes.cbc_encrypt(block, key, bytes(16)).hex() == "69c4e0d86a7b0430d8cdb78070b4c55a"
    key = bytes.fromhex("2b7e151628aed2a6abf7158809cf4f3c")  # SP 800-38A, F.2.1 and F.2.2
    plain = bytes.fromhex("6bc1bee22e409f96e93d7e117393172aae2d8a571e03ac9c9eb76fac45af8e51"
                          "30c81c46a35ce411e5fbc1191a0a52eff69f2445df4f9b17ad2b417be66c3710")
    cipher = bytes.fromhex("7649abac8119b246cee98e9b12e9197d5086cb9b507219ee95db113a917678b2"
                           "73bed6b8e3c1743b7116e69e222295163ff1caa1681fac09120eca307586e1a7")
    assert aes.cbc_encrypt(plain, key, key_iv := bytes(range(16))) == cipher
    assert aes.cbc_decrypt(cipher, key, key_iv) == plain


def test_a_read_travels_without_its_first_two_bytes():
    rtu = modbus.build_read(0x0050, 4)
    frame = ble.wrap_read(rtu)
    assert ble.open_frame(frame) == (ble.TUNNEL, b"000000000\x69\x55\x43\x6c\x6c" + rtu[2:])
    assert ble.unwrap_read(frame) == rtu
    with pytest.raises(ValueError):
        ble.wrap_read(b"\x01\x04" + rtu[2:])


def test_answers():
    for count in range(1, 93):  # 15 registers: the content declared is longer than what the stick encrypts
        assert ble.parse_answer(ble_answer(list(range(count)))) == list(range(count))
    wrong = b"SXDICTEST\x61\x55\x5e\x6c\x6c\x04\x00\x01\x00\x02\x00\x00"  # the inverter's own CRC does not match
    assert ble.parse_answer(ble._frame(ble.TUNNEL, wrong)) is None
    good = ble_answer([1, 2, 3])
    assert ble.parse_answer(good[:20] + bytes([good[20] ^ 1]) + good[21:]) is None  # damaged
    assert ble.parse_answer(ble.UNLOCK) is None


def test_frames_are_put_back_together():
    a, b = ble_answer([1] * 92), ble_answer([2])
    buf, out = ble.FrameBuffer(), []
    for i in range(0, len(a + b), 20):
        out += buf.feed((a + b)[i:i + 20])
    assert out == [a, b]
    # What a real stick sends first once notifications are on; then in step again.
    assert buf.feed(bytes(range(15))) == [] and buf.feed(b) == [b]


# ----- link -----

async def open_link(fake: FakeBle) -> BleLink:
    link = BleLink(BLE_ADDRESS, "inv", opener=fake.opener)
    link.start()
    await wait_for(lambda: link.online)
    return link


async def test_reads_and_disconnects():
    fake = FakeBle(RegisterBank(WORDS))
    link = await open_link(fake)
    out = await link.read_spans([(0x0050, 4), (0x0042, 0x5C)])
    assert out[(0x0050, 4)] == [2310, 0, 0, 0xFF00] and len(out[(0x0042, 0x5C)]) == 0x5C
    assert fake.sent[0] == ble.UNLOCK and link.stick_status == {"signalStrength": -71}
    await link.close()
    assert not fake.is_connected and fake.closed == 1


async def test_a_late_answer_is_not_taken_for_the_next_one():
    fake = FakeBle(RegisterBank({0x0150: 1, 0x0275: 2}))
    link = await open_link(fake)
    fake.delay = 0.2  # after the timeout, while the next read (as long as this one) waits its turn
    reads = asyncio.ensure_future(link.read_spans([(0x0150, 8), (0x0275, 8)]))
    await wait_for(lambda: len(fake.reads) == 1)
    await asyncio.sleep(0.05)
    fake.delay = 0.0
    out = await reads
    assert out == {(0x0150, 8): None, (0x0275, 8): [2] + [0] * 7}
    assert link.stats["request_errors"] == 1 and fake.opened == 1
    await link.close()


async def test_silence_makes_a_new_connection_that_nobody_notices():
    fake, seen = FakeBle(RegisterBank(WORDS)), []
    link = await open_link(fake)
    link.on_attach = seen.append
    fake.silent = 2  # the second miss in a row ends the connection; its read is repeated on the next one
    out = await link.read_spans([(0x0320, 2), (0x0150, 8), (0x0050, 4)])
    assert out[(0x0320, 2)] is None and out[(0x0150, 8)][4] == 4303 and out[(0x0050, 4)][0] == 2310
    assert fake.opened == 2 and link.attached and seen == []
    await link.close()


async def test_reads_go_on_after_a_lost_connection():
    fake = FakeBle(RegisterBank(WORDS))
    link = await open_link(fake)
    fake.delay = 0.05
    reads = asyncio.ensure_future(link.read_spans([(0x0050, 4), (0x0150, 8), (0x0320, 2)]))
    await wait_for(lambda: len(fake.reads) == 2)
    fake.lose()
    out = await reads
    assert all(out.values()) and fake.reads == [(0x0050, 4), (0x0150, 8), (0x0150, 8), (0x0320, 2)]
    fake.drop_on = (0x0150, 8)  # a read that ends every connection is left out in the end
    out = await link.read_spans([(0x0150, 8), (0x0050, 4)])
    assert out[(0x0150, 8)] is None and out[(0x0050, 4)][0] == 2310
    await link.close()


async def test_without_a_connection_what_was_read_is_kept():
    fake = FakeBle(RegisterBank(WORDS))
    link = await open_link(fake)
    fake.delay = 0.05
    reads = asyncio.ensure_future(link.read_spans([(0x0050, 4), (0x0150, 8), (0x0320, 2)]))
    await wait_for(lambda: len(fake.reads) == 2)
    fake.unreachable = True
    fake.lose()
    out = await reads
    assert out[(0x0050, 4)][0] == 2310 and out[(0x0150, 8)] is None and out[(0x0320, 2)] is None
    await link.close()


async def test_down_only_after_the_grace_period(monkeypatch):
    monkeypatch.setattr(transport, "GRACE", 0.3)
    fake, seen = FakeBle(RegisterBank(WORDS)), []
    link = await open_link(fake)
    link.on_attach = seen.append
    fake.unreachable = True
    fake.lose()
    await asyncio.sleep(0.1)
    assert link.attached and not link.online
    await wait_for(lambda: seen == [False])
    assert link.error == f"{BLE_ADDRESS} not seen"
    with pytest.raises(LinkError, match="not seen"):
        await link.read_spans([(0x0050, 4)])
    fake.unreachable = False
    await wait_for(lambda: seen == [False, True])
    assert link.error is None
    await link.close()


async def test_a_failed_connection_says_why():
    async def opener(target, on_lost):
        raise TimeoutError  # bleak's own timeout has no text

    link = BleLink(BLE_ADDRESS, opener=opener)
    link.start()
    await wait_for(lambda: link.error)
    assert link.error == "cannot connect over Bluetooth: timed out"
    await link.close()


async def test_a_blocked_frame_is_reported_and_not_sent():
    fake, events = FakeBle(RegisterBank(WORDS)), []
    link = await open_link(fake)
    link.on_event = lambda kind, message, data: events.append(kind)
    before = len(fake.sent)
    with pytest.raises(ValueError):
        await link.read_spans([(0x1000, 2)])  # outside the register map
    assert events == ["guard"] and len(fake.sent) == before
    await link.close()


# ----- the daemon -----

def make_config(tmp_path, **device) -> config.Config:
    return config.from_dict({
        "data_dir": str(tmp_path), "web": {"enabled": False}, "poll": {"interval": 0},
        "devices": [{"transport": "ble", "address": BLE_ADDRESS, "name": "inverter", "interval": 0.05, **device}]})


async def test_a_link_that_keeps_breaking_still_reads_everything(tmp_path, monkeypatch):
    """Every connection carries 9 reads (the 8 blocks of the live values and one more), then ends for a while."""
    monkeypatch.setattr(transport, "RECONNECT_WAIT", 0.1)
    fake = FakeBle(RegisterBank(WORDS))
    fake.gone_after = 9
    cfg = make_config(tmp_path)
    cfg.storage.enabled = False
    app = App(cfg)
    link = BleLink(BLE_ADDRESS, "inverter", opener=fake.opener)
    app._add(link, "inverter", app.cfg.devices[0])
    runner = app.runners["inverter"]
    link.start()
    slower = {b for t in ("medium", "slow") for _, members in registers.TIERS[t] for b in members}
    try:
        for _ in range(len(slower)):
            await wait_for(lambda: fake.unreachable)
            await asyncio.sleep(0.12)  # past RECONNECT_WAIT: the poll gives up
            fake.gone_after, fake.unreachable = len(fake.reads) + 9, False
            if "settings_raw" in (runner.reading or {}):
                break
        done = [b for b in fake.reads if b in slower]
        assert set(done) == slower
        assert len(done) <= len(slower) + fake.opened  # only the block a connection broke on is read again
        assert runner.reading["inverter_temperature"] == 42.0
    finally:
        await runner.stop()
        await link.close()


async def test_daemon_reads_over_bluetooth(tmp_path, monkeypatch):
    fake = FakeBle(RegisterBank(WORDS))
    monkeypatch.setattr(app_module, "BleLink", type("Link", (BleLink,), {
        "__init__": lambda self, address, name: BleLink.__init__(self, address, name, opener=fake.opener)}))
    app = App(make_config(tmp_path))
    readings, events = [], []
    app.bus.subscribe("reading", lambda item: readings.append(item[1]))
    app.bus.subscribe("event", lambda item: events.append(item[2]))
    await app.start()
    try:
        assert app.server._server is None  # nothing listens for sticks
        await wait_for(lambda: len(readings) >= 3)
        r = readings[2]
        assert (r["source"], r["inverter_state"], r["grid_voltage"], r["load_power"], r["battery_soc"],
                r["bus_voltage"], r["inverter_temperature"]) == ("poll", "grid_mode", 231.0, 720, 98, 430.3, 42.0)
        assert max(count for _, count in fake.reads) <= 16
        assert "bus_voltage" not in readings[0]  # live values come out before the slower groups are read
        view = app.device_view("inverter")
        assert view["stick_id"] == BLE_ADDRESS and view["poll"]["interval"] == 0.05
        st = view["status"]
        assert (st["transport"], st["stick_connected"], st["inverter_sn"], st["stick_signal"], st["cloud_mode"]) == (
            "ble", True, "80250900000001", -71, "off")
        with pytest.raises(ValueError):
            app.set_cloud_mode("inverter", "mirror")
        cmps = MqttSink(app, app.cfg.mqtt).discovery("inverter")["cmps"]
        assert cmps["stick_connected"]["name"] == "Bluetooth connected" and not any("cloud" in k for k in cmps)
        text = prometheus.render(app)
        assert 'wattwatch_stick_connected{device="inverter"} 1.0' in text and "wattwatch_cloud_connected" not in text
    finally:
        await app.stop()
    assert not fake.is_connected
    assert all(f == ble.UNLOCK or ble.unwrap_read(f) for f in fake.sent)


def test_config():
    ble_device = {"transport": "ble", "address": BLE_ADDRESS}
    cfg = config.from_dict({"poll": {"interval": 0}, "devices": [{"stick_id": "*", "name": "inverter"},
                                                                 {**ble_device, "name": "inverter-ble"}]})
    stick, blue = cfg.devices
    assert cfg.uses_sticks and cfg.bluetooth == [blue] and cfg.device_for("123") is stick
    assert cfg.poll_for(stick).interval == 0 and cfg.poll_for(blue).interval == 30  # no uploads to wait for
    only = config.from_dict({"devices": [{**ble_device, "interval": 10}]})
    assert not only.uses_sticks and only.device_for("123") is None and only.poll_for(only.devices[0]).interval == 10
    for bad in ([{"transport": "ble"}], [{"transport": "usb"}], [{"address": BLE_ADDRESS}],
                [{**ble_device, "interval": 0}], [{"name": "a"}, {**ble_device, "name": "a"}]):
        with pytest.raises(ValueError):
            config.from_dict({"devices": bad})


def test_scan_without_bleak_says_what_to_install(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "bleak", None)
    assert main(["scan"]) == 2
    assert "pip install bleak" in capsys.readouterr().err
