"""The edge: the stick's connection stays open while wattwatch restarts."""

from __future__ import annotations

import asyncio
import json
import socket

from fakes import PREFIX, STICK_ID, FakeStick, RegisterBank, client_tls, make_cert, wait_for

from wattwatch import config
from wattwatch.core.app import App
from wattwatch.protocol import stick
from wattwatch.transports import mqtt as m
from wattwatch.transports.edge import Edge, EdgeSettings, at_most_once, holdable

BANK = {0x0050: 2315, 0x0080: 512, 0x0084: 80}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def start_core(tmp_path, port: int, cloud: config.Cloud | None = None) -> tuple[App, list]:
    cfg = config.Config(data_dir=str(tmp_path / "data"))
    cfg.server = config.Server(listen=f"127.0.0.1:{port}", tls=False, behind_edge=True)
    cfg.cloud = cloud or config.Cloud(mode="off")
    cfg.poll = config.Poll(interval=0.3, medium_every=0, slow_every=0, settle_seconds=0.1)
    cfg.devices = [config.Device("*", "inverter")]
    cfg.web = config.Web(enabled=False)
    app = App(cfg)
    readings: list = []
    app.bus.subscribe("reading", lambda item: readings.append(item[1]))
    await app.start()
    return app, readings


async def start_edge(tmp_path, core_port: int) -> Edge:
    edge = Edge(EdgeSettings("127.0.0.1", 0, "127.0.0.1", core_port, *make_cert(tmp_path)))
    await edge.start()
    return edge


def test_at_most_once_keeps_everything_but_the_packet_id():
    one = m.build_publish("/sys/a/b/thing/post", b'{"x":1}', qos=1, pid=7)
    flags, body = one[0] & 0x0F, one[2:]
    assert at_most_once(flags, body) == m.build_publish("/sys/a/b/thing/post", b'{"x":1}')
    zero = m.build_publish("t", b"p", retain=True)
    assert at_most_once(zero[0] & 0x0F, zero[2:]) == zero


def test_only_messages_nobody_waits_for_are_held():
    assert holdable(json.dumps({"method": stick.METHOD_UP, "params": {"content": []}}).encode())
    assert holdable(json.dumps({"method": stick.METHOD_STICK_UP, "params": {"funcKey": "x"}}).encode())
    assert not holdable(json.dumps({"method": stick.METHOD_UP, "params": {"executeId": "9"}}).encode())
    assert holdable(b"not json")


async def test_the_edge_answers_the_stick_while_wattwatch_is_away(tmp_path):
    edge = await start_edge(tmp_path, free_port())  # nothing listens there
    client = m.MqttClient("127.0.0.1", edge.port, client_id=STICK_ID, username=STICK_ID, password="pw",
                          keepalive=1, tls=client_tls())
    try:
        await client.connect()
        await client.subscribe([PREFIX + stick.REQUEST_SUFFIX + "+"], qos=1)
        await client.publish(PREFIX + stick.UP_SUFFIX, json.dumps({"method": stick.METHOD_UP, "params": {}}), qos=1)
        await asyncio.sleep(2.5)  # two keepalives: the edge answered the pings
        assert client.connected
        assert len(edge.sessions[STICK_ID].held) == 1
    finally:
        await client.close()
        await edge.close()


async def test_the_stick_stays_connected_while_wattwatch_restarts(tmp_path):
    core_port = free_port()
    edge = await start_edge(tmp_path, core_port)
    app, readings = await start_core(tmp_path, core_port)
    dev = FakeStick(edge.port, RegisterBank(BANK))
    await dev.start()
    try:
        await wait_for(lambda: readings and readings[-1].get("grid_voltage") == 231.5)
        await app.stop()
        await wait_for(lambda: edge.sessions[STICK_ID].core is None)
        dev.bank.words[0x0050] = 2290
        await dev.upload([(0x0050, 0x0E), (0x0080, 0x10)])  # taken while wattwatch is away
        await wait_for(lambda: len(edge.sessions[STICK_ID].held) == 1)
        await asyncio.sleep(0.5)
        assert dev.client.connected

        app, readings = await start_core(tmp_path, core_port)  # the update
        await wait_for(lambda: any(r["source"] == "upload" and r.get("grid_voltage") == 229.0 for r in readings))
        await wait_for(lambda: any(r["source"] == "poll" for r in readings))
        assert dev.client.connected and app.links[STICK_ID].attached
    finally:
        await dev.close()
        await app.stop()
        await edge.close()


async def test_wattwatch_dropping_the_stick_on_purpose_drops_it(tmp_path, caplog):
    core_port = free_port()
    edge = await start_edge(tmp_path, core_port)
    app, readings = await start_core(tmp_path, core_port)
    dev = FakeStick(edge.port, RegisterBank(BANK))
    await dev.start()
    try:
        await wait_for(lambda: readings)
        caplog.set_level("INFO", logger="wattwatch.transports.edge")
        assert app.server.kick(STICK_ID)
        await wait_for(lambda: not dev.client.connected)
        await wait_for(lambda: STICK_ID not in edge.sessions)
        await wait_for(lambda: not app.links[STICK_ID].attached)
        assert "disconnected after" in caplog.text and "wattwatch dropped the stick on purpose" in caplog.text
    finally:
        await dev.close()
        await app.stop()
        await edge.close()


async def test_a_stick_that_goes_away_goes_away_in_wattwatch_too(tmp_path, caplog):
    core_port = free_port()
    edge = await start_edge(tmp_path, core_port)
    app, readings = await start_core(tmp_path, core_port)
    dev = FakeStick(edge.port, RegisterBank(BANK))
    await dev.start()
    try:
        await wait_for(lambda: readings)
        caplog.set_level("INFO", logger="wattwatch.transports.edge")
        await dev.close()
        await wait_for(lambda: not app.links[STICK_ID].attached)
        assert not edge.sessions
        await wait_for(lambda: "disconnected after" in caplog.text)
        assert "the stick sent DISCONNECT" in caplog.text or "the stick closed the connection" in caplog.text
    finally:
        await app.stop()
        await edge.close()


async def test_a_restart_registers_the_inverter_with_the_cloud_again(tmp_path, monkeypatch):
    """Behind the edge a restarted wattwatch opens a new cloud session the stick never registered in, and the
    cloud would list the inverter offline. wattwatch repeats the stick's last registration (saved in its
    state) and keeps the cloud's answer to itself."""
    import ssl as ssl_mod

    from fakes import INVERTER_SN, FakeBroker

    from wattwatch.transports import link as link_mod

    monkeypatch.setattr(link_mod, "REGISTER_AGAIN_AFTER", 0.5)
    crt, key = make_cert(tmp_path)
    ctx = ssl_mod.SSLContext(ssl_mod.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(crt, key)
    cloud = FakeBroker(ctx)
    await cloud.start()

    mirror = config.Cloud(mode="mirror", host="127.0.0.1", port=cloud.port, verify_tls=False)
    core_port = free_port()
    edge = await start_edge(tmp_path, core_port)
    app, _ = await start_core(tmp_path, core_port, mirror)
    dev = FakeStick(edge.port, RegisterBank(BANK))
    await dev.start()

    def registrations() -> list[dict]:
        return [msg for msg in cloud.messages("thing/post")
                if (msg.get("params") or {}).get("funcKey") == stick.FUNC_REGISTER]

    async def answer_all() -> None:
        for msg in registrations():
            if msg["traceId"] not in answered:
                answered.add(msg["traceId"])
                _, reply = stick.stick_down(msg["traceId"], stick.REPLY_REGISTER,
                                            {"data": {"deviceId": "4444444444444444444"}})
                await cloud.send(PREFIX + "rpc/request/" + msg["traceId"][:8], json.dumps(reply))

    answered: set[str] = set()
    try:
        await dev.housekeeping(stick.FUNC_REGISTER, {"identifier": INVERTER_SN}, trace="tr-first")
        await wait_for(lambda: len(registrations()) == 1)
        await answer_all()
        await wait_for(lambda: dev.methods(stick.METHOD_STICK_DOWN))
        await asyncio.sleep(1.0)
        assert len(registrations()) == 1  # the stick registered in this session: nothing repeated

        await app.stop()
        app, _ = await start_core(tmp_path, core_port, mirror)  # new cloud session, the stick stays connected
        await wait_for(lambda: len(registrations()) == 2, timeout=8)
        again = registrations()[-1]
        assert again["traceId"] != "tr-first" and again["params"]["data"]["identifier"] == INVERTER_SN
        await answer_all()
        await asyncio.sleep(0.5)
        assert len(dev.methods(stick.METHOD_STICK_DOWN)) == 1  # the cloud's answer did not reach the stick
        assert app.links[STICK_ID].stats["registrations_repeated"] == 1
        assert dev.client.connected

        # state.json from before 0.4.1 has no registration: it comes from the stored raw messages instead
        await app.stop()
        state_file = tmp_path / "data" / "state.json"
        state = json.loads(state_file.read_text())
        del state["sticks"][STICK_ID]["register"]
        state_file.write_text(json.dumps(state))
        app, _ = await start_core(tmp_path, core_port, mirror)
        await wait_for(lambda: len(registrations()) == 3, timeout=8)
        assert registrations()[-1]["params"]["data"]["identifier"] == INVERTER_SN
    finally:
        await dev.close()
        await app.stop()
        await edge.close()
        await cloud.close()


async def test_the_stick_gets_its_acks_after_a_broker_like_delay(tmp_path):
    """The stick's publishes are acknowledged after ~100 ms, as the vendor's broker answers, not within 1-3 ms."""
    import time as _time

    from wattwatch.transports import mqtt as mq
    core_port = free_port()
    edge = await start_edge(tmp_path, core_port)
    app, _ = await start_core(tmp_path, core_port)
    dev = FakeStick(edge.port, RegisterBank(BANK))
    await dev.start()
    try:
        t = _time.monotonic()
        await dev.up({"method": stick.METHOD_UP, "params": {"content": []}})  # QoS 1: returns on the PUBACK
        took = _time.monotonic() - t
        assert mq.STICK_ACK_DELAY * 0.8 <= took < 2
    finally:
        await dev.close()
        await app.stop()
        await edge.close()
