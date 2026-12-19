"""wattwatch edge: keeps the stick's connection open while wattwatch restarts.

The stick holds one MQTT connection for days. When that connection drops, its firmware can get stuck
(it then only opens and closes HTTPS connections to the vendor, every few seconds, until the inverter is
switched off and on). Every wattwatch update or restart dropped it, because wattwatch was the server the
stick talked to.

The edge is a small process in front of wattwatch that rarely needs changing. It takes the stick's TLS
connection and runs the MQTT session itself (CONNACK, SUBACK, PUBACK, PINGRESP), and passes the stick's
messages to wattwatch over a plain connection that may come and go: wattwatch sees the stick's own CONNECT
and SUBSCRIBEs, replayed every time it comes back. While wattwatch is away the stick notices nothing; its
pings are answered and its uploads are held (up to HOLD) and handed over when wattwatch is back. Answers to
requests are not held: whoever asked has gone.

wattwatch closing a session on purpose (`behind_edge = true` makes it send DISCONNECT first) drops the stick
too; wattwatch going away (a restart, a crash) does not.

The edge knows nothing about the inverter. It only passes on what wattwatch and the stick send each other
and never makes a message of its own, so wattwatch's read-only guard stays the one place that decides what
reaches the stick. The stick's login stays in memory, as in wattwatch, and is never logged.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import ssl
import time
from collections import deque
from dataclasses import dataclass, field

from ..protocol import stick
from . import mqtt as m
from .server import peer_allowed

log = logging.getLogger(__name__)

HOLD = 200  # stick messages kept while wattwatch is away
RETRY = 1.0  # seconds between attempts to reach wattwatch
REFUSED_RETRY = 30.0  # after wattwatch refused the stick
CONNACK_OK = b"\x20\x02\x00\x00"
PINGRESP = b"\xd0\x00"
DISCONNECT = b"\xe0\x00"
_ERRORS = (asyncio.IncompleteReadError, ConnectionError, TimeoutError, m.MqttError, OSError, ssl.SSLError)


@dataclass(slots=True)
class EdgeSettings:
    host: str = "0.0.0.0"
    port: int = 8883
    core_host: str = "127.0.0.1"
    core_port: int = 1883
    certfile: str | None = None
    keyfile: str | None = None
    tls: bool = True
    allow_from: list[str] = field(default_factory=list)


def at_most_once(flags: int, body: bytes) -> bytes:
    """A PUBLISH re-sent as QoS 0, byte for byte otherwise: the edge has acknowledged it already."""
    qos = (flags >> 1) & 3
    if not qos:
        return m.packet(m.PUBLISH, flags, body)
    k = 2 + int.from_bytes(body[0:2], "big")
    return m.packet(m.PUBLISH, flags & 0x09, body[:k] + body[k + 2:])  # keep DUP and RETAIN, drop the id


def holdable(payload: bytes) -> bool:
    """Worth handing over later: an upload or the stick's housekeeping, not an answer to a request."""
    message = stick.parse(payload)
    return not (message and (message.get("params") or {}).get("executeId") is not None)


def _duration(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{seconds // 60} min {seconds % 60} s"
    return f"{seconds // 3600} h {seconds % 3600 // 60} min"


class EdgeSession:
    def __init__(self, edge: Edge, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.edge, self.reader, self.writer = edge, reader, writer
        self.peer = str((writer.get_extra_info("peername") or ("?", 0))[0])
        self.connect: bytes | None = None  # the stick's CONNECT, login included: memory only
        self.client_id = ""
        self.keepalive = 0
        self.subscribes: list[bytes] = []
        self.held: deque[bytes] = deque(maxlen=HOLD)
        self.core: asyncio.StreamWriter | None = None
        self.core_task: asyncio.Task | None = None
        self.away_since: float | None = None
        self.closing = False
        self.connected_at = time.monotonic()
        self.last_packet = self.connected_at
        self.packets = 0
        self.reason: str | None = None  # set by whoever on this side closes the stick's connection
        self._stick_lock = asyncio.Lock()
        self._core_lock = asyncio.Lock()

    async def to_stick(self, data: bytes) -> None:
        async with self._stick_lock:
            self.writer.write(data)
            await self.writer.drain()

    def _write_stick(self, data: bytes) -> None:
        """A delayed acknowledgement to the stick (see mqtt.STICK_ACK_DELAY); written without the lock, as a
        write is one piece on the stream."""
        if not self.closing and not self.writer.is_closing():
            self.writer.write(data)

    async def to_core(self, data: bytes, *, hold: bool = False) -> None:
        async with self._core_lock:
            if self.core is not None:
                try:
                    self.core.write(data)
                    await self.core.drain()
                    return
                except (ConnectionError, OSError):
                    self.core.close()
                    self.core = None
            if hold:
                self.held.append(data)

    async def run(self) -> None:
        """Serve the stick until its connection ends, and log why it ended: which side closed it matters
        when the stick's firmware hangs right after (docs/stick.md)."""
        reason = "closed"
        timeout = 0.0
        try:
            while True:
                timeout = (self.keepalive or 300) * 1.5 + 10
                ptype, flags, body = await asyncio.wait_for(m.read_packet(self.reader), timeout)
                self.last_packet = time.monotonic()
                self.packets += 1
                if not await self._from_stick(ptype, flags, body):
                    reason = "the stick sent DISCONNECT"
                    break
        except asyncio.IncompleteReadError as e:
            reason = "the stick closed the connection" + (f" in the middle of a packet ({len(e.partial)} bytes)"
                                                          if e.partial else "")
        except TimeoutError:
            reason = f"nothing from the stick for {timeout:.0f} s (its keepalive)"
        except ConnectionResetError:
            reason = "the stick reset the connection"
        except ssl.SSLError as e:
            reason = f"TLS error: {e}"
        except m.MqttError as e:
            reason = f"MQTT error: {e}"
        except (ConnectionError, OSError) as e:
            reason = f"network error: {e!r}"
        finally:
            await self.close(reason)

    async def _from_stick(self, ptype: int, flags: int, body: bytes) -> bool:
        if ptype == m.CONNECT:
            if self.connect is not None:
                raise m.MqttError("second CONNECT")
            info = m.parse_connect(body)
            self.connect = m.packet(m.CONNECT, flags, body)
            self.client_id, self.keepalive = info.client_id, info.keepalive
            old = self.edge.sessions.get(self.client_id)
            if old is not None:
                old.reason = f"replaced by a new connection from {self.peer}"
                old.writer.close()
            self.edge.sessions[self.client_id] = self
            await self.to_stick(CONNACK_OK)
            log.info("stick %s connected from %s", self.client_id, self.peer)
            self.core_task = asyncio.create_task(self._core_loop(), name=f"edge-core-{self.client_id}")
            return True
        if self.connect is None:
            raise ConnectionError("packet before CONNECT")
        if ptype == m.PUBLISH:
            topic_len = int.from_bytes(body[0:2], "big")
            qos = (flags >> 1) & 3
            if qos:
                pid = body[2 + topic_len:4 + topic_len]
                ack = m.packet(m.PUBACK if qos == 1 else m.PUBREC, 0, pid)
                asyncio.get_running_loop().call_later(m.STICK_ACK_DELAY, self._write_stick, ack)
            payload = body[2 + topic_len + (2 if qos else 0):]
            await self.to_core(at_most_once(flags, body), hold=holdable(payload))
        elif ptype == m.SUBSCRIBE:
            pid, topics = m.parse_subscribe(body)
            await self.to_stick(m.packet(m.SUBACK, 0, pid + bytes(min(q, 1) for _, q in topics)))
            raw = m.packet(ptype, flags, body)
            self.subscribes.append(raw)
            await self.to_core(raw)
        elif ptype == m.UNSUBSCRIBE:
            await self.to_stick(m.packet(m.UNSUBACK, 0, body[0:2]))
        elif ptype == m.PUBREL:
            await self.to_stick(m.packet(m.PUBCOMP, 0, body[0:2]))
        elif ptype == m.PINGREQ:
            await self.to_stick(PINGRESP)
            await self.to_core(m.packet(ptype, flags, body))  # wattwatch's own keepalive; its answer is dropped
        elif ptype == m.DISCONNECT:
            return False
        else:  # acknowledgements of wattwatch's own QoS 1 messages
            await self.to_core(m.packet(ptype, flags, body))
        return True

    async def _core_loop(self) -> None:
        settings = self.edge.settings
        while not self.closing:
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(settings.core_host, settings.core_port), 10)
            except (OSError, TimeoutError):
                await asyncio.sleep(RETRY)
                continue
            try:
                writer.write(self.connect or b"")
                await writer.drain()
                ptype, _, body = await asyncio.wait_for(m.read_packet(reader), 15)
                if ptype != m.CONNACK or body[1:2] != b"\x00":
                    log.warning("wattwatch refused stick %s (%s); trying again in %.0f s", self.client_id,
                                body[1:2].hex() or "no answer", REFUSED_RETRY)
                    writer.close()
                    await asyncio.sleep(REFUSED_RETRY)
                    continue
                async with self._core_lock:
                    for raw in self.subscribes:
                        writer.write(raw)
                    held = len(self.held)
                    while self.held:
                        writer.write(self.held.popleft())
                    await writer.drain()
                    self.core = writer
                if self.away_since is not None:
                    log.info("wattwatch is back after %.0f s; handed over %d held message(s)",
                             time.monotonic() - self.away_since, held)
                self.away_since = None
                if await self._from_core(reader):
                    self.reason = "wattwatch dropped the stick on purpose (DISCONNECT)"
                    self.writer.close()
                    return
            except _ERRORS:
                pass
            finally:
                async with self._core_lock:
                    if self.core is writer:
                        self.core = None
                writer.close()
            if not self.closing and self.away_since is None:
                self.away_since = time.monotonic()
                log.info("wattwatch went away; holding stick %s", self.client_id)
            await asyncio.sleep(RETRY)

    async def _from_core(self, reader: asyncio.StreamReader) -> bool:
        """Pass wattwatch's messages to the stick until it goes. True: it dropped the stick on purpose."""
        while True:
            ptype, flags, body = await m.read_packet(reader)
            if ptype == m.DISCONNECT:
                log.info("wattwatch dropped stick %s", self.client_id)
                return True
            if ptype in (m.PUBLISH, m.PUBREL):
                await self.to_stick(m.packet(ptype, flags, body))
            # CONNACK, SUBACK, UNSUBACK, PINGRESP, PUBACK, PUBREC, PUBCOMP: the edge has answered the stick

    async def close(self, reason: str = "closed") -> None:
        if self.closing:
            return
        self.closing = True
        reason = self.reason or reason
        if self.core_task and self.core_task is not asyncio.current_task():
            self.core_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.core_task
        if self.core is not None:
            self.core.close()  # wattwatch then sees the stick go
            self.core = None
        now = time.monotonic()
        if self.client_id and self.edge.sessions.get(self.client_id) is self:
            del self.edge.sessions[self.client_id]
        if self.client_id:
            log.info("stick %s disconnected after %s: %s (last packet %.0f s before, %d packets)", self.client_id,
                     _duration(now - self.connected_at), reason, now - self.last_packet, self.packets)
        self.connect = None  # drop the login
        self.writer.close()


class Edge:
    def __init__(self, settings: EdgeSettings) -> None:
        self.settings = settings
        self.port = settings.port
        self.sessions: dict[str, EdgeSession] = {}
        self._server: asyncio.base_events.Server | None = None

    def ssl_context(self) -> ssl.SSLContext | None:
        if not self.settings.tls:
            return None
        if not self.settings.certfile or not self.settings.keyfile:
            raise ValueError("TLS needs a certificate and key (see `wattwatch cert`)")
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(self.settings.certfile, self.settings.keyfile)
        return ctx

    async def start(self) -> None:
        s = self.settings
        self._server = await asyncio.start_server(self._accept, s.host, s.port, ssl=self.ssl_context())
        if self.port == 0:
            self.port = self._server.sockets[0].getsockname()[1]
        log.info("edge on %s:%s (%s), wattwatch at %s:%s", s.host, self.port, "TLS" if s.tls else "plain",
                 s.core_host, s.core_port)

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = (writer.get_extra_info("peername") or ("?", 0))[0]
        if not peer_allowed(str(peer), self.settings.allow_from):
            log.info("connection from %s refused (--allow-from)", peer)
            writer.close()
            return
        await EdgeSession(self, reader, writer).run()

    async def close(self) -> None:
        if self._server:
            self._server.close()
        for s in list(self.sessions.values()):
            await s.close("the edge is stopping")
        if self._server:
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
