"""Test doubles: a register bank that answers Modbus reads, a fake WattSeek stick and a tiny MQTT broker
standing in for the vendor cloud (or for an MQTT server that wattwatch publishes to)."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import ssl
import subprocess
from pathlib import Path

from wattwatch.protocol import modbus, stick
from wattwatch.transports import mqtt as m

PRODUCT_KEY = "1_18ec3b61229"
STICK_ID = "1235856371187654656"
STICK_PASSWORD = "0123456789abcdef0123456789abcdef"
INVERTER_SN = "80250900000001"
PREFIX = f"/sys/{PRODUCT_KEY}/{STICK_ID}/"
# The read list the cloud handed a MARSRIVA stick (firmware 1.0.3.3.7) in 2026-12.
CLOUD_COLLECTION = [
    "01030000000AC5CD", "010300100002C5CE", "0103001A0002E5CC", "010300440001C41F", "010300460004A5DC",
    "0103005000044418", "010300580006441B", "010300800002C5E3", "0103008400028422", "0103008F000475E2",
    "010300960003E5E7", "0103014000018422", "010301950003141B", "0103019B0002B418", "010301B70010F5DC",
    "01030221000815BE", "010302750008546E"]


def make_cert(directory: Path) -> tuple[str, str]:
    crt, key = directory / "t.crt", directory / "t.key"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=test",
                    "-keyout", str(key), "-out", str(crt)], check=True, capture_output=True)
    return str(crt), str(key)


def client_tls() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


class RegisterBank:
    """Answers 0x03 reads from a {address: word} map; anything else gets Modbus exception 1."""

    def __init__(self, words: dict[int, int] | None = None) -> None:
        self.words = dict(words or {})
        self.writes: list[bytes] = []

    def answer(self, frame: bytes) -> bytes:
        req = modbus.parse_read_request(frame)
        if req is None:
            self.writes.append(frame)
            body = bytes([frame[0], frame[1] | 0x80, 0x01])
            return body + modbus.crc16(body)
        slave, function, start, count = req
        data = b"".join(self.words.get(start + i, 0).to_bytes(2, "big") for i in range(count))
        body = bytes([slave, function, len(data)]) + data
        return body + modbus.crc16(body)


class FakeStick:
    """Behaves like the stick: subscribes to its request topic, runs passthrough frames against the bank,
    answers with thing.event.up.post, and can send housekeeping and periodic uploads."""

    def __init__(self, port: int, bank: RegisterBank, *, tls: bool = True) -> None:
        self.bank = bank
        self.client = m.MqttClient("127.0.0.1", port, client_id=STICK_ID, username=STICK_ID,
                                   password=STICK_PASSWORD, keepalive=420, tls=client_tls() if tls else False)
        self.client.on_message = self._on_message
        self.received: list[dict] = []
        self._tasks: set[asyncio.Task] = set()

    async def start(self) -> None:
        await self.client.connect()
        await self.client.subscribe([PREFIX + stick.REQUEST_SUFFIX + "+"], qos=1)

    async def close(self) -> None:
        await self.client.close()

    async def up(self, message: dict) -> None:
        await self.client.publish(PREFIX + stick.UP_SUFFIX, json.dumps(message), qos=1)

    async def housekeeping(self, func: str, data: dict | None = None, trace: str = "t-1") -> None:
        await self.up({"method": stick.METHOD_STICK_UP, "params": {"funcKey": func, "data": data or {}},
                       "traceId": trace, "deviceId": STICK_ID, "version": "1.0.0"})

    async def upload(self, reads: list[tuple[int, int]], taken: dt.datetime | None = None) -> None:
        """A periodic upload; `taken` makes it a replayed one (the stick sends its local time, no zone)."""
        frames = [modbus.build_read(s, c) for s, c in reads]
        content = [{"cmd": f.hex().upper(), "data": self.bank.answer(f).hex()} for f in frames]
        when = (taken or dt.datetime.now()).isoformat(timespec="seconds")
        await self.up({"method": stick.METHOD_UP, "params": {"mainDeviceId": "x", "localDateTime": when,
                                                             "content": content}, "deviceId": STICK_ID})

    def _on_message(self, topic: str, payload: bytes) -> None:
        # The client runs handlers inside its read loop: answering (a QoS 1 publish that waits for PUBACK)
        # must happen in a task, or it would wait for an ack the blocked read loop can never read.
        task = asyncio.ensure_future(self._handle(payload))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _handle(self, payload: bytes) -> None:
        message = json.loads(payload)
        self.received.append(message)
        if message.get("method") == stick.METHOD_DOWN:
            params = message["params"]
            # Like the real stick: only the first 10 frames of a passthrough are answered.
            content = [{"cmd": c, "data": self.bank.answer(bytes.fromhex(c)).hex()} for c in params["cmds"][:10]]
            await self.up({"method": stick.METHOD_UP,
                           "params": {"mainDeviceId": "x", "content": content, "executeId": params["executeId"],
                                      "localDateTime": dt.datetime.now().isoformat(timespec="seconds")},
                           "traceId": message.get("traceId"), "deviceId": STICK_ID})

    def methods(self, method: str) -> list[dict]:
        return [r for r in self.received if r.get("method") == method]


class FakeBroker:
    """A minimal MQTT broker: records connects and publishes, routes publishes to matching subscribers."""

    def __init__(self, ssl_ctx: ssl.SSLContext | None = None) -> None:
        self.ssl_ctx = ssl_ctx
        self.port = 0
        self.connects: list[m.ConnectInfo] = []
        self.published: list[tuple[str, bytes, bool]] = []
        self.sessions: list[tuple[list[str], asyncio.StreamWriter]] = []
        self._server: asyncio.base_events.Server | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0, ssl=self.ssl_ctx)
        self.port = self._server.sockets[0].getsockname()[1]

    async def close(self) -> None:
        for _, w in self.sessions:
            w.close()
        if self._server:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()

    async def send(self, topic: str, payload: bytes | str) -> int:
        data = payload.encode() if isinstance(payload, str) else payload
        n = 0
        for subs, writer in list(self.sessions):
            if any(m.topic_matches(s, topic) for s in subs):
                writer.write(m.build_publish(topic, data))
                await writer.drain()
                n += 1
        return n

    def messages(self, topic_part: str = "") -> list[dict]:
        out = []
        for topic, payload, _ in self.published:
            if topic_part in topic:
                with contextlib.suppress(ValueError):
                    out.append(json.loads(payload))
        return out

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        subs: list[str] = []
        entry = (subs, writer)
        self.sessions.append(entry)
        try:
            while True:
                ptype, flags, body = await m.read_packet(reader)
                if ptype == m.CONNECT:
                    self.connects.append(m.parse_connect(body))
                    writer.write(b"\x20\x02\x00\x00")
                elif ptype == m.SUBSCRIBE:
                    pid, topics = m.parse_subscribe(body)
                    subs.extend(t for t, _ in topics)
                    writer.write(m.packet(m.SUBACK, 0, pid + bytes(min(q, 1) for _, q in topics)))
                elif ptype == m.PUBLISH:
                    topic, payload, qos, pid, retain = m.parse_publish(flags, body)
                    if qos == 1 and pid:
                        writer.write(m.packet(m.PUBACK, 0, pid))
                    self.published.append((topic, payload, retain))
                    for osubs, ow in list(self.sessions):
                        if ow is not writer and any(m.topic_matches(s, topic) for s in osubs):
                            ow.write(m.build_publish(topic, payload))
                elif ptype == m.PINGREQ:
                    writer.write(b"\xd0\x00")
                elif ptype == m.DISCONNECT:
                    break
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, OSError, m.MqttError):
            pass
        finally:
            with contextlib.suppress(ValueError):
                self.sessions.remove(entry)
            writer.close()


async def wait_for(predicate, timeout: float = 5.0, step: float = 0.02) -> None:
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not predicate():
        if loop.time() > end:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(step)
