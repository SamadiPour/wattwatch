"""End to end over real TLS: a fake stick connects to wattwatch's server, wattwatch relays to a fake cloud
broker, polls, decodes and publishes."""

from __future__ import annotations

import asyncio
import json
import ssl
import time
import urllib.request

import pytest
from fakes import (
    CLOUD_COLLECTION,
    INVERTER_SN,
    PREFIX,
    PRODUCT_KEY,
    STICK_ID,
    STICK_PASSWORD,
    FakeBroker,
    FakeStick,
    RegisterBank,
    make_cert,
    wait_for,
)

from wattwatch import config
from wattwatch.core.app import App
from wattwatch.protocol import collection, modbus, stick
from wattwatch.transports import link as link_mod

BANK = {0x0042: 3, 0x0046: 0, 0x0047: 0, 0x0048: 0, 0x0049: 0, 0x0050: 2315, 0x0053: (-850) & 0xFFFF,
        0x005B: 812, 0x0084: 100, 0x4103: 1, 0x414B: 20}


@pytest.fixture
def certs(tmp_path):
    return make_cert(tmp_path)


def server_ctx(certs) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(*certs)
    return ctx


def make_cfg(tmp_path, certs, mode: str, cloud_port: int, **poll) -> config.Config:
    cfg = config.Config(data_dir=str(tmp_path / "data"))
    cfg.server = config.Server(listen="127.0.0.1:0", tls=True, certfile=certs[0], keyfile=certs[1])
    cfg.cloud = config.Cloud(mode=mode, host="127.0.0.1", port=cloud_port, verify_tls=False)
    cfg.poll = config.Poll(interval=poll.get("interval", 0.3), medium_every=0, slow_every=0, settle_seconds=0.1)
    cfg.devices = [config.Device("*", "inverter")]
    cfg.web = config.Web(enabled=False)
    return cfg


async def start(cfg: config.Config) -> tuple[App, list]:
    app = App(cfg)
    readings: list = []
    app.bus.subscribe("reading", readings.append)
    await app.start()
    return app, readings


async def test_mirror_relays_cloud_and_keeps_our_reads_local(tmp_path, certs):
    cloud = FakeBroker(server_ctx(certs))
    await cloud.start()
    app, readings = await start(make_cfg(tmp_path, certs, "mirror", cloud.port))
    bank = RegisterBank(BANK)
    dev = FakeStick(app.server.port, bank)
    await dev.start()
    try:
        # The relay logs in to the cloud exactly as the stick did.
        await wait_for(lambda: cloud.connects and any(PREFIX in s for subs, _ in cloud.sessions for s in subs))
        c = cloud.connects[0]
        assert (c.client_id, c.username, c.password) == (STICK_ID, STICK_ID.encode(), STICK_PASSWORD.encode())

        # Housekeeping goes to the cloud; the cloud's answer goes back to the stick.
        await dev.housekeeping(stick.FUNC_REGISTER, {"identifier": INVERTER_SN}, trace="tr-1")
        await wait_for(lambda: cloud.messages("thing/post"))
        _, reply = stick.stick_down("tr-1", stick.REPLY_REGISTER,
                                    {"msg": "Success", "code": "000200", "data": {"deviceId": "1111111111111111111"}})
        await cloud.send(PREFIX + "rpc/request/abc", json.dumps(reply))
        await wait_for(lambda: dev.methods(stick.METHOD_STICK_DOWN))
        link = app.links[STICK_ID]
        assert link.inverter_id == "1111111111111111111" and link.inverter_sn == INVERTER_SN
        assert app.state.stick(STICK_ID)["inverter_id"] == "1111111111111111111"

        # wattwatch's own reads: only 0x03 frames, answered, decoded, never at the cloud.
        await wait_for(lambda: any(r[1]["source"] == "poll" for r in readings))
        polls = dev.methods(stick.METHOD_DOWN)
        assert polls and all(bytes.fromhex(c)[1] == 0x03 for p in polls for c in p["params"]["cmds"])
        reading = next(r[1] for r in readings if r[1]["source"] == "poll")
        assert reading["grid_voltage"] == 231.5 and reading["grid_power"] == 850 and reading["battery_soc"] == 100
        # Every tier at once is more than the stick answers in one passthrough (10 frames): split, nothing lost,
        # also a span read as one block, which has no smaller blocks to fall back to.
        assert all(len(p["params"]["cmds"]) <= 10 for p in polls)
        assert reading["operating_mode"] == "UPS" and reading["settings_raw"]["0x414B"] == 20
        ours = {p["params"]["executeId"] for p in polls}
        at_cloud = [m for m in cloud.messages("thing/post") if m.get("method") == stick.METHOD_UP]
        assert not any((m["params"].get("executeId") in ours) for m in at_cloud)
        assert link.stats["kept_local"] >= 1

        # The stick's periodic upload reaches the cloud and is decoded locally too.
        await dev.upload([(0x0050, 0x0E)])
        await wait_for(lambda: any("executeId" not in m["params"] for m in cloud.messages("thing/post")
                                   if m.get("method") == stick.METHOD_UP))
        await wait_for(lambda: any(r[1]["source"] == "upload" for r in readings))

        # The cloud's own read (the app's Refresh) reaches the stick, and its answer goes back up.
        _, refresh = stick.passthrough([modbus.build_read(0x0080, 0x0C)], "2222222222222220004")
        await cloud.send(PREFIX + "rpc/request/r1", json.dumps(refresh))
        await wait_for(lambda: any(m["params"].get("executeId") == "2222222222222220004"
                                   for m in cloud.messages("thing/post") if m.get("method") == stick.METHOD_UP))
        await wait_for(lambda: any(r[1]["source"] == "cloud" for r in readings))

        # mirror: a cloud write passes unchanged (the owner trusts the vendor app).
        write = bytes([1, 0x10, 0x41, 0x02, 0x00, 0x01, 0x02, 0x00, 0x01])
        _, w = stick.passthrough([write + modbus.crc16(write)], "2222222222222220005")
        await cloud.send(PREFIX + "rpc/request/w1", json.dumps(w))
        await wait_for(lambda: bank.writes)
    finally:
        await dev.close()
        await app.stop()
        await cloud.close()


async def test_readonly_drops_cloud_writes_and_firmware(tmp_path, certs):
    cloud = FakeBroker(server_ctx(certs))
    await cloud.start()
    app, _ = await start(make_cfg(tmp_path, certs, "readonly", cloud.port, interval=0))
    events: list = []
    app.bus.subscribe("event", events.append)
    bank = RegisterBank(BANK)
    dev = FakeStick(app.server.port, bank)
    await dev.start()
    try:
        await wait_for(lambda: any(PREFIX in s for subs, _ in cloud.sessions for s in subs))
        write = bytes([1, 0x06, 0x41, 0x02, 0x00, 0x01])
        _, w = stick.passthrough([write + modbus.crc16(write)], "2222222222222220006")
        await cloud.send(PREFIX + "rpc/request/w2", json.dumps(w))
        _, r = stick.passthrough([modbus.build_read(0x0050, 2)], "2222222222222220007")
        await cloud.send(PREFIX + "rpc/request/r2", json.dumps(r))
        await wait_for(lambda: dev.methods(stick.METHOD_DOWN))
        await asyncio.sleep(0.2)
        assert [m["params"]["executeId"] for m in dev.methods(stick.METHOD_DOWN)] == ["2222222222222220007"]
        assert bank.writes == []
        assert app.links[STICK_ID].stats["dropped"] == 1
        assert any(e[1] == "cloud" and "dropped" in e[2] for e in events)

        # A firmware offer is replaced by a local "no update".
        _, ota = stick.stick_down("tr-ota", stick.REPLY_OTA, {"data": {"hasUpdate": True, "url": "http://x"}})
        await cloud.send(PREFIX + "rpc/request/o1", json.dumps(ota))
        await wait_for(lambda: dev.methods(stick.METHOD_STICK_DOWN))
        got = dev.methods(stick.METHOD_STICK_DOWN)[0]["params"]
        assert got["funcKey"] == stick.REPLY_OTA and got["body"]["data"]["hasUpdate"] is False
    finally:
        await dev.close()
        await app.stop()
        await cloud.close()


async def test_off_is_local_only(tmp_path, certs):
    cloud = FakeBroker(server_ctx(certs))
    await cloud.start()
    app, readings = await start(make_cfg(tmp_path, certs, "off", cloud.port))
    dev = FakeStick(app.server.port, RegisterBank(BANK))
    await dev.start()
    try:
        await dev.housekeeping(stick.FUNC_REGISTER, {"identifier": INVERTER_SN}, trace="tr-2")
        await dev.housekeeping(stick.FUNC_TIME_SYNC, trace="tr-3")
        await wait_for(lambda: len(dev.methods(stick.METHOD_STICK_DOWN)) == 2)
        replies = {m["params"]["funcKey"]: m for m in dev.methods(stick.METHOD_STICK_DOWN)}
        local_id = replies[stick.REPLY_REGISTER]["params"]["body"]["data"]["deviceId"]
        assert len(local_id) == 19 and app.state.stick(STICK_ID)["inverter_id"] == local_id
        assert replies[stick.REPLY_TIME_SYNC]["traceId"] == "tr-3"
        await wait_for(lambda: any(r[1]["source"] == "poll" for r in readings))
        await dev.upload([(0x0050, 2)])
        await asyncio.sleep(0.2)
        assert cloud.connects == [] and cloud.published == []
    finally:
        await dev.close()
        await app.stop()
        await cloud.close()


async def test_cloud_unreachable_falls_back_to_local_answers(tmp_path, certs, monkeypatch):
    monkeypatch.setattr(link_mod, "HOUSEKEEPING_FALLBACK", 0.2)
    monkeypatch.setattr(link_mod, "CLOUD_WAIT", 0.3)
    cfg = make_cfg(tmp_path, certs, "mirror", 1)  # nothing listens on port 1
    app, readings = await start(cfg)
    app.state.update(STICK_ID, inverter_id="1111111111111111111")
    dev = FakeStick(app.server.port, RegisterBank(BANK))
    await dev.start()
    try:
        await dev.housekeeping(stick.FUNC_REGISTER, {"identifier": INVERTER_SN}, trace="tr-4")
        await wait_for(lambda: dev.methods(stick.METHOD_STICK_DOWN))
        body = dev.methods(stick.METHOD_STICK_DOWN)[0]["params"]["body"]
        assert body["data"]["deviceId"] == "1111111111111111111"  # the cloud's id, cached
        await wait_for(lambda: any(r[1]["source"] == "poll" for r in readings))
        await dev.upload([(0x0050, 2)])
        await wait_for(lambda: app.links[STICK_ID].describe()["buffered_uploads"] == 1)
    finally:
        await dev.close()
        await app.stop()


async def test_mqtt_discovery_and_web(tmp_path, certs):
    out = FakeBroker()
    await out.start()
    cfg = make_cfg(tmp_path, certs, "off", 1)
    cfg.mqtt = config.Mqtt(enabled=True, host="127.0.0.1", port=out.port)
    cfg.web = config.Web(enabled=True, listen="127.0.0.1:0", token="s3cret")
    app, _ = await start(cfg)
    dev = FakeStick(app.server.port, RegisterBank(BANK))
    await dev.start()
    try:
        await wait_for(lambda: out.messages("homeassistant/device/wattwatch_inverter/config"))
        disc = out.messages("homeassistant/device/wattwatch_inverter/config")[-1]
        assert disc["cmps"]["grid_voltage"]["unit_of_measurement"] == "V"
        assert disc["cmps"]["grid_voltage"]["default_entity_id"] == "sensor.inverter_grid_voltage"
        assert {c["p"] for c in disc["cmps"].values()} <= {"sensor", "binary_sensor"}
        await wait_for(lambda: out.messages("wattwatch/inverter/state"))
        state = out.messages("wattwatch/inverter/state")[-1]
        assert state["grid_voltage"] == 231.5 and "pv1_voltage" in state and state["faults"] == "none"

        base = f"http://127.0.0.1:{app.web.port}"

        def get(path):
            with urllib.request.urlopen(base + path, timeout=5) as r:
                return r.status, r.read().decode()

        def put(path, body, token):
            req = urllib.request.Request(base + path, data=body.encode(), method="PUT",
                                         headers={"Authorization": f"Bearer {token}"})
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    return r.status
            except urllib.error.HTTPError as e:
                return e.code

        status, text = await asyncio.to_thread(get, "/metrics")
        assert status == 200 and 'wattwatch_grid_voltage{device="inverter"} 231.5' in text
        status, text = await asyncio.to_thread(get, "/api/v1/devices/inverter")
        assert json.loads(text)["reading"]["battery_soc"] == 100
        assert await asyncio.to_thread(put, "/api/v1/devices/inverter/cloud", '{"mode":"readonly"}', "nope") == 401
        assert await asyncio.to_thread(put, "/api/v1/devices/inverter/cloud", '{"mode":"bogus"}', "s3cret") == 400
        assert await asyncio.to_thread(put, "/api/v1/devices/inverter/cloud", '{"mode":"readonly"}', "s3cret") == 200
        assert app.links[STICK_ID].cloud_mode == "readonly"
        assert app.state.stick(STICK_ID)["cloud_mode"] == "readonly"
    finally:
        await dev.close()
        await app.stop()
        await out.close()


def test_product_key_constant_is_used():
    assert PRODUCT_KEY in PREFIX


async def test_reconnect_keeps_the_new_relay(tmp_path, certs):
    """A stick that reconnects (new session) keeps a working cloud link after the old session is cleaned up."""
    cloud = FakeBroker(server_ctx(certs))
    await cloud.start()
    app, _ = await start(make_cfg(tmp_path, certs, "mirror", cloud.port, interval=0))
    first = FakeStick(app.server.port, RegisterBank(BANK))
    await first.start()
    second = FakeStick(app.server.port, RegisterBank(BANK))
    try:
        await wait_for(lambda: app.links[STICK_ID].upstream_ready())
        await second.start()  # same client id: the server drops the first session
        await wait_for(lambda: len(cloud.connects) >= 2)
        await wait_for(lambda: app.links[STICK_ID].upstream_ready())
        await asyncio.sleep(0.3)
        assert app.links[STICK_ID].upstream_ready()
        await second.upload([(0x0050, 2)])
        await wait_for(lambda: any(m.get("method") == stick.METHOD_UP for m in cloud.messages("thing/post")))
    finally:
        await first.close()
        await second.close()
        await app.stop()
        await cloud.close()


async def test_registration_before_the_relay_is_up_goes_to_the_cloud(tmp_path, certs):
    """The stick registers the moment it connects, before the relay has logged in: wattwatch must wait for
    the relay and pass the request on, not answer it with an id of its own."""
    cloud = FakeBroker(server_ctx(certs))
    await cloud.start()
    app, _ = await start(make_cfg(tmp_path, certs, "mirror", cloud.port, interval=0))
    dev = FakeStick(app.server.port, RegisterBank(BANK))
    await dev.start()
    try:
        await dev.housekeeping(stick.FUNC_REGISTER, {"identifier": INVERTER_SN}, trace="tr-early")
        await wait_for(lambda: any(m.get("traceId") == "tr-early" for m in cloud.messages("thing/post")))
        _, reply = stick.stick_down("tr-early", stick.REPLY_REGISTER, {"data": {"deviceId": "4444444444444444444"}})
        await cloud.send(PREFIX + "rpc/request/e1", json.dumps(reply))
        await wait_for(lambda: dev.methods(stick.METHOD_STICK_DOWN))
        await asyncio.sleep(0.3)
        got = [m["params"]["body"]["data"]["deviceId"] for m in dev.methods(stick.METHOD_STICK_DOWN)]
        assert got == ["4444444444444444444"]
        assert app.links[STICK_ID].stats["local_replies"] == 0
    finally:
        await dev.close()
        await app.stop()
        await cloud.close()


async def test_no_invented_inverter_id_in_cloud_modes(tmp_path, certs, monkeypatch):
    """Cloud unreachable and no cached id: the registration stays unanswered (the stick asks again), while
    time sync is still answered locally."""
    monkeypatch.setattr(link_mod, "HOUSEKEEPING_FALLBACK", 0.2)
    monkeypatch.setattr(link_mod, "CLOUD_WAIT", 0.3)
    app, _ = await start(make_cfg(tmp_path, certs, "mirror", 1, interval=0))
    dev = FakeStick(app.server.port, RegisterBank(BANK))
    await dev.start()
    try:
        await dev.housekeeping(stick.FUNC_REGISTER, {"identifier": INVERTER_SN}, trace="tr-r")
        await dev.housekeeping(stick.FUNC_TIME_SYNC, trace="tr-t")
        await wait_for(lambda: dev.methods(stick.METHOD_STICK_DOWN))
        await asyncio.sleep(0.6)
        funcs = [m["params"]["funcKey"] for m in dev.methods(stick.METHOD_STICK_DOWN)]
        assert funcs == [stick.REPLY_TIME_SYNC]
        assert "inverter_id" not in app.state.stick(STICK_ID)
    finally:
        await dev.close()
        await app.stop()


async def test_replayed_uploads_become_history_not_the_current_state(tmp_path, certs):
    """After a disconnect the stick replays buffered uploads with their own time: they are stored where they
    belong in history and never overwrite the current reading."""
    import datetime as dt

    app, readings = await start(make_cfg(tmp_path, certs, "off", 1))
    bank = RegisterBank(BANK)
    dev = FakeStick(app.server.port, bank)
    await dev.start()
    try:
        await wait_for(lambda: readings and app.links[STICK_ID].clock_offset is not None)
        runner = app.runners["inverter"]
        bank.words[0x0050] = 2000  # what the inverter showed an hour ago: 200.0 V
        await dev.upload([(0x0050, 0x0E)], taken=dt.datetime.now() - dt.timedelta(hours=1))
        await wait_for(lambda: app.links[STICK_ID].stats["replayed"] == 1)
        assert runner.reading["grid_voltage"] == 231.5  # the current state is untouched
        await app.db.flush()
        rows = await app.db.query("SELECT ts, source, grid_voltage FROM samples WHERE source='replay'")
        assert len(rows) == 1 and rows[0]["grid_voltage"] == 200.0
        assert abs(rows[0]["ts"] - (time.time() - 3600)) < 30
        frames = await app.db.raw("inverter", kinds=["replay"])
        assert frames and frames[0]["message"]["method"] == stick.METHOD_UP
        bank.words[0x0050] = 2330
        await dev.upload([(0x0050, 0x0E)])  # a live one
        await wait_for(lambda: runner.reading["grid_voltage"] == 233.0 and runner.reading["source"] == "upload")
    finally:
        await dev.close()
        await app.stop()


async def test_readings_of_an_inverter_switching_off_are_dropped(tmp_path, certs):
    """While the inverter shuts down it answers zeros everywhere (grid, battery and PV at 0 V, SOC 0): such a
    reading is neither the current state nor history, live or replayed."""
    import datetime as dt

    app, readings = await start(make_cfg(tmp_path, certs, "off", 1, interval=30))
    bank = RegisterBank({**BANK, 0x0080: 512})
    dev = FakeStick(app.server.port, bank)
    await dev.start()
    try:
        await wait_for(lambda: readings and app.links[STICK_ID].clock_offset is not None)
        runner = app.runners["inverter"]
        good = dict(runner.reading)
        zeros = RegisterBank({0x0050: 0, 0x0080: 0, 0x0084: 0})
        dev.bank = zeros
        await dev.upload([(0x0050, 0x0E), (0x0080, 0x10)])
        await dev.upload([(0x0050, 0x0E), (0x0080, 0x10)], taken=dt.datetime.now() - dt.timedelta(minutes=20))
        await wait_for(lambda: runner.readings_dropped == 2)
        assert runner.reading == good and len(readings) == 1
        assert app.status(runner)["readings_dropped"] == 2
        await app.db.flush()
        rows = await app.db.query("SELECT source FROM samples")
        assert [r["source"] for r in rows] == ["poll"]
    finally:
        await dev.close()
        await app.stop()


async def test_own_reads_reuse_one_request_topic(tmp_path, certs):
    """wattwatch's own reads all go to one fixed rpc/request topic (a fresh one per read went with the stick
    freezing after about 50); each keeps its own executeId, so answers still match."""
    app, readings = await start(make_cfg(tmp_path, certs, "off", 1, interval=0.2))
    dev = FakeStick(app.server.port, RegisterBank(BANK))
    topics: list[str] = []
    seen = dev.client.on_message
    dev.client.on_message = lambda topic, payload: (topics.append(topic), seen(topic, payload))[1]
    await dev.start()
    try:
        await wait_for(lambda: len(readings) >= 3)
        own = [t for t in topics if t.startswith(PREFIX + stick.REQUEST_SUFFIX)]
        assert len(own) >= 3 and len(set(own)) == 1
        assert own[0].endswith(stick.own_request_id(STICK_ID))
        ids = [m["params"]["executeId"] for m in dev.methods(stick.METHOD_DOWN)]
        assert len(ids) == len(set(ids))
    finally:
        await dev.close()
        await app.stop()


async def test_a_request_waits_until_the_stick_is_done_with_the_last_one(tmp_path, certs, monkeypatch):
    """Like the vendor's broker: the next request reaches the stick only after the stick acknowledged the last
    one (it does that once it is done with it), and REQUEST_GAP after that."""
    monkeypatch.setattr(link_mod, "REQUEST_GAP", 0.3)
    cfg = make_cfg(tmp_path, certs, "off", 1, interval=0.2)
    cfg.poll = config.Poll(interval=0.2, medium_every=0, slow_every=0, settle_seconds=0.1)  # 3 requests a poll
    app, readings = await start(cfg)
    dev = FakeStick(app.server.port, RegisterBank(BANK))
    loop = asyncio.get_running_loop()
    arrived: list[float] = []
    acked: list[float] = []
    real_ack, real_on = dev.client._ack, dev.client.on_message

    def late_ack(data: bytes) -> None:  # the stick acknowledges a request only after its answer
        def send() -> None:
            acked.append(loop.time())
            real_ack(data)
        loop.call_later(0.2, send)

    def on_message(topic: str, payload: bytes):
        if stick.REQUEST_SUFFIX in topic:
            arrived.append(loop.time())
        return real_on(topic, payload)

    dev.client._ack, dev.client.on_message = late_ack, on_message
    await dev.start()
    try:
        await wait_for(lambda: len(arrived) >= 4 and readings, timeout=10)
        gaps = [nxt - ack for ack, nxt in zip(acked, arrived[1:], strict=False)]
        assert gaps and min(gaps) >= 0.3 * 0.9, gaps
    finally:
        await dev.close()
        await app.stop()


async def test_the_stick_gets_cloud_sized_reads_with_qos_1(tmp_path, certs, monkeypatch):
    """Every Modbus read sent to the stick is at most 16 registers, and every message to it is QoS 1, as the vendor
    cloud sends them."""
    from wattwatch.transports import mqtt as mq
    qos_seen: list[tuple[str, int]] = []
    real = mq.parse_publish

    def spy(flags, body):
        topic, payload, qos, pid, retain = real(flags, body)
        qos_seen.append((topic, qos))
        return topic, payload, qos, pid, retain

    monkeypatch.setattr(mq, "parse_publish", spy)
    cfg = make_cfg(tmp_path, certs, "off", 1, interval=0.2)
    cfg.poll = config.Poll(interval=0.2, medium_every=0, slow_every=0, settle_seconds=0.1)  # every tier, every poll
    app, readings = await start(cfg)
    dev = FakeStick(app.server.port, RegisterBank(BANK))
    await dev.start()
    try:
        await wait_for(lambda: len(readings) >= 2)
        counts = [int(c[8:12], 16) for msg in dev.methods(stick.METHOD_DOWN) for c in msg["params"]["cmds"]]
        assert counts and max(counts) <= 16
        to_stick = [q for t, q in qos_seen if stick.REQUEST_SUFFIX in t]
        assert to_stick and set(to_stick) == {1}
        assert readings[-1][1]["grid_voltage"] == 231.5  # the split reads still decode
    finally:
        await dev.close()
        await app.stop()


async def test_wide_read_list_end_to_end(tmp_path, certs):
    """cloud.collection = "wide": the cloud's list comes from the stored raw messages, the connected stick gets
    the wide list unasked, its uploads reach the cloud as answers to the cloud's own list, and when the stick
    asks at connect it gets the wide list in place of the cloud's."""
    cloud = FakeBroker(server_ctx(certs))
    await cloud.start()
    cfg = make_cfg(tmp_path, certs, "mirror", cloud.port, interval=0)
    cfg.cloud.collection = "wide"
    app, readings = await start(cfg)
    _, earlier = stick.stick_down("old", collection.REPLY_DATA, {"data": {"collection": CLOUD_COLLECTION}})
    app.db.add_raw("inverter", time.time() - 60, "cloud", collection.REPLY_DATA, "rpc/request/old",
                   stick.dumps(earlier))
    await app.db.flush()
    dev = FakeStick(app.server.port, RegisterBank({a: (a * 7 + 3) & 0xFFFF for a in range(0x0340)}))
    await dev.start()

    def lists() -> list[list[str]]:
        return [m["params"]["body"]["data"]["collection"] for m in dev.methods(stick.METHOD_STICK_DOWN)
                if m["params"].get("funcKey") == collection.REPLY_DATA]

    def reads(frames: list[str]) -> list[tuple[int, int]]:
        return [modbus.parse_read_request(bytes.fromhex(f))[2:] for f in frames]

    try:
        await wait_for(lambda: STICK_ID in app.links and app.links[STICK_ID].cloud_collection == CLOUD_COLLECTION)
        assert app.state.stick(STICK_ID)["cloud_collection"] == CLOUD_COLLECTION
        wide = collection.widen(CLOUD_COLLECTION)

        await dev.upload(reads(CLOUD_COLLECTION))
        await wait_for(lambda: lists() == [wide])

        await dev.upload(reads(wide))
        await wait_for(lambda: app.links[STICK_ID].stats["narrowed"] == 1)
        def uploads() -> list[dict]:
            return [m for m in cloud.messages("thing/post")
                    if m.get("method") == stick.METHOD_UP and "executeId" not in m["params"]]

        await wait_for(lambda: len(uploads()) == 2)
        assert all([i["cmd"] for i in u["params"]["content"]] == CLOUD_COLLECTION for u in uploads())
        first, second = (u["params"]["content"] for u in uploads())
        assert [bytes.fromhex(i["data"]) for i in second] == [bytes.fromhex(i["data"]) for i in first]
        await wait_for(lambda: any("inverter_state" in r[1] and "charge_stage" in r[1] for r in readings))
        assert app.links[STICK_ID].collection_view()["in_use"] == "wide"

        await dev.housekeeping(collection.FUNC_DATA, {"productCode": "X"}, trace="c-1")
        await wait_for(lambda: any(m.get("params", {}).get("funcKey") == collection.FUNC_DATA
                                   for m in cloud.messages("thing/post")))
        _, resp = stick.stick_down("c-1", collection.REPLY_DATA, {"data": {"collection": CLOUD_COLLECTION}})
        await cloud.send(PREFIX + "rpc/request/c1", json.dumps(resp))
        await wait_for(lambda: len(lists()) == 2)
        assert lists()[-1] == wide
    finally:
        await dev.close()
        await app.stop()
        await cloud.close()
