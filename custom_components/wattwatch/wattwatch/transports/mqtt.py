"""From SamadiPour/packwatch (MIT, https://github.com/SamadiPour/packwatch), unchanged unless noted.

Minimal MQTT 3.1.1, both sides, standard library only.

Enough for: the embedded server the Wi-Fi module connects to, the upstream link to the vendor
cloud (cloud relay), the client for an existing broker, and the MQTT publisher (Home Assistant).
QoS 0 and 1; no persistence. Credentials are never logged.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import ssl
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

log = logging.getLogger(__name__)

CONNECT, CONNACK, PUBLISH, PUBACK, PUBREC, PUBREL, PUBCOMP = 1, 2, 3, 4, 5, 6, 7
SUBSCRIBE, SUBACK, UNSUBSCRIBE, UNSUBACK, PINGREQ, PINGRESP, DISCONNECT = 8, 9, 10, 11, 12, 13, 14
MAX_PACKET = 256 * 1024
# How long the stick waits for the acknowledgement of what it publishes, as the vendor's broker answers (~100 ms
# from the EU). The stick handles a request start to finish inside its MQTT loop and acknowledges the request only
# after its answer is acknowledged; an acknowledgement within 1-3 ms on the LAN went with the loop getting stuck in
# that handler (2026-12-19). Used by the stick server and the edge for the stick's own publishes.
STICK_ACK_DELAY = 0.1


class MqttError(Exception):
    pass


def encode_length(n: int) -> bytes:
    out = b""
    while True:
        d, n = n % 128, n // 128
        out += bytes([d | (0x80 if n else 0)])
        if not n:
            return out


def packet(ptype: int, flags: int, body: bytes) -> bytes:
    return bytes([(ptype << 4) | flags]) + encode_length(len(body)) + body


def mstr(s: str | bytes) -> bytes:
    b = s.encode() if isinstance(s, str) else s
    return len(b).to_bytes(2, "big") + b


async def read_packet(reader: asyncio.StreamReader) -> tuple[int, int, bytes]:
    h = await reader.readexactly(1)
    mult, n = 1, 0
    for _ in range(4):
        b = (await reader.readexactly(1))[0]
        n += (b & 0x7F) * mult
        if not b & 0x80:
            break
        mult *= 128
    else:
        raise MqttError("malformed remaining length")
    if n > MAX_PACKET:
        raise MqttError(f"packet too large: {n} bytes")
    body = await reader.readexactly(n) if n else b""
    return h[0] >> 4, h[0] & 0x0F, body


@dataclass(slots=True)
class ConnectInfo:
    protocol_level: int
    client_id: str
    keepalive: int
    clean_session: bool
    username: bytes | None
    password: bytes | None
    will_topic: str | None = None
    will_payload: bytes | None = None
    will_qos: int = 0
    will_retain: bool = False

    def __repr__(self) -> str:  # never show credentials
        return (f"ConnectInfo(client_id={self.client_id!r}, level={self.protocol_level}, "
                f"keepalive={self.keepalive}, username={'set' if self.username else 'none'}, "
                f"password={'set' if self.password else 'none'})")


def parse_connect(body: bytes) -> ConnectInfo:
    i = 2 + int.from_bytes(body[0:2], "big")
    level, flags = body[i], body[i + 1]
    keepalive = int.from_bytes(body[i + 2:i + 4], "big")
    k = i + 4

    def take() -> bytes:
        nonlocal k
        n = int.from_bytes(body[k:k + 2], "big")
        v = body[k + 2:k + 2 + n]
        k += 2 + n
        return v

    client_id = take().decode(errors="replace")
    info = ConnectInfo(level, client_id, keepalive, bool(flags & 0x02), None, None)
    if flags & 0x04:
        info.will_topic = take().decode(errors="replace")
        info.will_payload = take()
        info.will_qos = (flags >> 3) & 3
        info.will_retain = bool(flags & 0x20)
    if flags & 0x80:
        info.username = take()
    if flags & 0x40:
        info.password = take()
    return info


def build_connect(info: ConnectInfo) -> bytes:
    flags = 0x02 if info.clean_session else 0
    payload = mstr(info.client_id)
    if info.will_topic is not None:
        flags |= 0x04 | (info.will_qos << 3) | (0x20 if info.will_retain else 0)
        payload += mstr(info.will_topic) + mstr(info.will_payload or b"")
    if info.username is not None:
        flags |= 0x80
        payload += mstr(info.username)
    if info.password is not None:
        flags |= 0x40
        payload += mstr(info.password)
    body = mstr("MQTT") + bytes([info.protocol_level or 4, flags]) + info.keepalive.to_bytes(2, "big") + payload
    return packet(CONNECT, 0, body)


def parse_publish(flags: int, body: bytes) -> tuple[str, bytes, int, bytes | None, bool]:
    """(topic, payload, qos, packet id, retain)"""
    qos = (flags >> 1) & 3
    tl = int.from_bytes(body[0:2], "big")
    topic = body[2:2 + tl].decode(errors="replace")
    k = 2 + tl
    pid = None
    if qos:
        pid = body[k:k + 2]
        k += 2
    return topic, body[k:], qos, pid, bool(flags & 1)


def build_publish(topic: str, payload: bytes, qos: int = 0, retain: bool = False, pid: int = 0) -> bytes:
    body = mstr(topic) + (pid.to_bytes(2, "big") if qos else b"") + payload
    return packet(PUBLISH, (qos << 1) | (1 if retain else 0), body)


def parse_subscribe(body: bytes) -> tuple[bytes, list[tuple[str, int]]]:
    pid, k, topics = body[0:2], 2, []
    while k < len(body):
        tl = int.from_bytes(body[k:k + 2], "big")
        topics.append((body[k + 2:k + 2 + tl].decode(errors="replace"), body[k + 2 + tl] & 3))
        k += 3 + tl
    return pid, topics


def topic_matches(pattern: str, topic: str) -> bool:
    p, t = pattern.split("/"), topic.split("/")
    for i, part in enumerate(p):
        if part == "#":
            return True
        if i >= len(t) or (part != "+" and part != t[i]):
            return False
    return len(p) == len(t)


MessageHandler = Callable[[str, bytes], Awaitable[None] | None]


class MqttClient:
    """Small asyncio MQTT client. `await connect()`, then `publish`/`subscribe`; messages go to
    `on_message(topic, payload)`. `closed` resolves when the connection ends."""

    def __init__(self, host: str, port: int = 1883, *, client_id: str, username: bytes | str | None = None,
                 password: bytes | str | None = None, keepalive: int = 60, tls: bool | ssl.SSLContext = False,
                 will: tuple[str, bytes, bool] | None = None, connect_timeout: float = 10.0,
                 server_hostname: str | None = None, ping_interval: float | None = None,
                 dead_after: float | None = None) -> None:
        self.host, self.port = host, port
        self.info = ConnectInfo(
            4, client_id, keepalive, True,
            username.encode() if isinstance(username, str) else username,
            password.encode() if isinstance(password, str) else password,
        )
        if will:
            self.info.will_topic, self.info.will_payload, self.info.will_retain = will[0], will[1], will[2]
            self.info.will_qos = 0
        self.tls = tls
        self.server_hostname = server_hostname
        self.connect_timeout = connect_timeout
        self.on_message: MessageHandler | None = None
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._tasks: list[asyncio.Task] = []
        self._pid = 0
        self._acks: dict[bytes, asyncio.Future[bytes]] = {}
        self.closed: asyncio.Future[None] | None = None
        # Liveness (not from packwatch): ping this often instead of every 2/3 of the keepalive, and with
        # dead_after set, close the connection when nothing has come back for that long. A path that silently
        # drops packets otherwise looks connected until the kernel's TCP retries run out (15-30 min).
        self.ping_interval = ping_interval
        self.dead_after = dead_after
        self.close_reason: str | None = None
        self._last_rx = 0.0

    @classmethod
    def from_connect(cls, host: str, port: int, info: ConnectInfo, **kw) -> MqttClient:
        """A client that logs in exactly as another client did (cloud relay)."""
        c = cls(host, port, client_id=info.client_id, keepalive=info.keepalive or 60, **kw)
        c.info = ConnectInfo(info.protocol_level or 4, info.client_id, info.keepalive or 60, info.clean_session,
                             info.username, info.password, info.will_topic, info.will_payload, info.will_qos,
                             info.will_retain)
        return c

    @property
    def connected(self) -> bool:
        if self._writer is None or self._writer.is_closing() or self.closed is None:
            return False
        return not self.closed.done()

    async def connect(self) -> None:
        ctx = None
        if self.tls:
            ctx = self.tls if isinstance(self.tls, ssl.SSLContext) else ssl.create_default_context()
        try:
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port, ssl=ctx,
                                        server_hostname=(self.server_hostname or self.host) if ctx else None),
                self.connect_timeout)
            self._writer.write(build_connect(self.info))
            await self._writer.drain()
            ptype, _, body = await asyncio.wait_for(read_packet(self._reader), self.connect_timeout)
        except (OSError, TimeoutError, asyncio.IncompleteReadError) as e:
            await self.close()
            raise MqttError(f"cannot connect to {self.host}:{self.port}: {e}") from e
        if ptype != CONNACK or len(body) < 2 or body[1] != 0:
            await self.close()
            code = body[1] if len(body) > 1 else -1
            raise MqttError(f"broker refused the connection (code {code})")
        self.closed = asyncio.get_running_loop().create_future()
        self.close_reason = None
        self._last_rx = asyncio.get_running_loop().time()
        self._tasks = [asyncio.create_task(self._read_loop()), asyncio.create_task(self._ping_loop())]

    def _next_pid(self) -> int:
        self._pid = self._pid % 65535 + 1
        return self._pid

    def _ack(self, data: bytes) -> None:
        """An acknowledgement from inside the read loop: written without waiting for the buffer to drain, so the
        read loop never stops reading because of its own reply (both peers doing that can stall each other)."""
        if self._writer and not self._writer.is_closing():
            self._writer.write(data)

    async def _send(self, data: bytes) -> None:
        if not self._writer or self._writer.is_closing():
            raise MqttError("not connected")
        self._writer.write(data)
        await self._writer.drain()

    async def publish(self, topic: str, payload: bytes | str, qos: int = 0, retain: bool = False,
                      timeout: float = 10.0) -> None:
        data = payload.encode() if isinstance(payload, str) else payload
        if qos == 0:
            await self._send(build_publish(topic, data, 0, retain))
            return
        pid = self._next_pid()
        fut: asyncio.Future[bytes] = asyncio.get_running_loop().create_future()
        self._acks[pid.to_bytes(2, "big")] = fut
        await self._send(build_publish(topic, data, 1, retain, pid))
        try:
            await asyncio.wait_for(fut, timeout)
        finally:
            self._acks.pop(pid.to_bytes(2, "big"), None)

    async def subscribe(self, topics: list[str], qos: int = 0, timeout: float = 10.0) -> None:
        pid = self._next_pid()
        body = pid.to_bytes(2, "big") + b"".join(mstr(t) + bytes([qos]) for t in topics)
        fut: asyncio.Future[bytes] = asyncio.get_running_loop().create_future()
        self._acks[pid.to_bytes(2, "big")] = fut
        await self._send(packet(SUBSCRIBE, 2, body))
        try:
            await asyncio.wait_for(fut, timeout)
        finally:
            self._acks.pop(pid.to_bytes(2, "big"), None)

    async def _read_loop(self) -> None:
        assert self._reader
        try:
            while True:
                ptype, flags, body = await read_packet(self._reader)
                self._last_rx = asyncio.get_running_loop().time()
                if ptype == PUBLISH:
                    topic, payload, qos, pid, _ = parse_publish(flags, body)
                    if qos == 1 and pid:
                        self._ack(packet(PUBACK, 0, pid))
                    elif qos == 2 and pid:
                        self._ack(packet(PUBREC, 0, pid))
                    if self.on_message:
                        try:
                            r = self.on_message(topic, payload)
                            if asyncio.iscoroutine(r):
                                await r
                        except Exception:
                            log.exception("MQTT message handler failed")
                elif ptype in (PUBACK, SUBACK, UNSUBACK):
                    fut = self._acks.get(body[0:2])
                    if fut and not fut.done():
                        fut.set_result(body)
                elif ptype == PUBREL:
                    self._ack(packet(PUBCOMP, 0, body[0:2]))
        except asyncio.IncompleteReadError:
            self.close_reason = self.close_reason or "closed by the server"
        except ConnectionResetError:
            self.close_reason = self.close_reason or "reset"
        except (OSError, MqttError) as e:
            self.close_reason = self.close_reason or f"error: {e}"
        except asyncio.CancelledError:
            pass
        finally:
            if self.closed and not self.closed.done():
                self.closed.set_result(None)
            if self._writer:
                self._writer.close()

    async def _ping_loop(self) -> None:
        interval = self.ping_interval or max(5, (self.info.keepalive or 60) * 2 // 3)
        loop = asyncio.get_running_loop()
        try:
            while True:
                await asyncio.sleep(interval)
                silent = loop.time() - self._last_rx
                if self.dead_after and silent > self.dead_after:
                    self.close_reason = f"no answer for {silent:.0f} s"
                    if self._writer:
                        self._writer.close()
                    return
                await self._send(b"\xc0\x00")
        except (MqttError, OSError, asyncio.CancelledError):
            pass

    async def close(self) -> None:
        if self._writer and not self._writer.is_closing():
            with contextlib.suppress(Exception):
                self._writer.write(b"\xe0\x00")
                await self._writer.drain()
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        self._tasks = []
        if self._writer:
            self._writer.close()
            with contextlib.suppress(Exception):
                await self._writer.wait_closed()
        self._writer = None
        if self.closed and not self.closed.done():
            self.closed.set_result(None)
