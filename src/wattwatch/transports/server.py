"""Built-in MQTT server for WattSeek Wi-Fi sticks.

Point the stick's MQTT connection (normally TLS to the vendor's broker on port 8883) at this server with
a local DNS override or a router redirect. The stick does not check the server's certificate, so any
self-signed certificate works.

This is not a general broker: it only talks to sticks, so nothing else on the network can send commands
to an inverter through it. The stick's login is learned from its CONNECT packet and kept in memory only,
for the cloud relay; it is never logged or written anywhere.

Adapted from packwatch's ModuleServer (SamadiPour/packwatch, MIT).
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import ssl
from collections.abc import Callable
from dataclasses import dataclass, field

from ..protocol import stick
from . import mqtt as m
from .cloud import DEFAULT_HOST, DEFAULT_PORT, CloudRelay
from .link import CloudMode, StickLink

log = logging.getLogger(__name__)


@dataclass(slots=True)
class CloudSettings:
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    resolver: str | None = None
    verify_tls: bool = True


@dataclass(slots=True)
class ServerSettings:
    host: str = "0.0.0.0"
    port: int = 8883
    certfile: str | None = None
    keyfile: str | None = None
    tls: bool = True
    allow_from: list[str] = field(default_factory=list)  # empty = anyone; else IPs or CIDRs
    behind_edge: bool = False  # the stick comes through `wattwatch edge` (transports/edge.py)


LinkResolver = Callable[[str, str], StickLink | None]  # (stick id, peer address) -> link
TrafficHook = Callable[[str, str, str, bytes], None]  # (direction, stick id, topic, payload)


def peer_allowed(peer: str, allow_from: list[str]) -> bool:
    if not allow_from:
        return True
    try:
        addr = ipaddress.ip_address(peer)
    except ValueError:
        return False
    if addr.version == 6 and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    for entry in allow_from:
        with contextlib.suppress(ValueError):
            if addr in ipaddress.ip_network(entry, strict=False):
                return True
    return False


class StickSession:
    def __init__(self, server: StickServer, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.server, self.reader, self.writer = server, reader, writer
        peer = writer.get_extra_info("peername") or ("?", 0)
        sock = writer.get_extra_info("sockname") or ("", 0)
        self.peer, self.local = str(peer[0]), str(sock[0])
        self.connect: m.ConnectInfo | None = None
        self.link: StickLink | None = None
        self.prefix: str | None = None
        self.relay: CloudRelay | None = None
        self._send_lock = asyncio.Lock()
        self._pid = 0
        self._acks: dict[int, asyncio.Future[None]] = {}  # packet id -> resolved by the stick's PUBACK

    @property
    def client_id(self) -> str:
        return self.connect.client_id if self.connect else ""

    async def send(self, data: bytes) -> None:
        async with self._send_lock:
            self.writer.write(data)
            await self.writer.drain()

    def _ack(self, data: bytes) -> None:
        """A reply from inside the read loop, written without waiting for the buffer to drain: the read loop
        must keep reading (the stick's own acks to our QoS 1 messages arrive on it)."""
        if not self.writer.is_closing():
            self.writer.write(data)

    async def publish(self, suffix: str, payload: bytes) -> asyncio.Future[None]:
        """Send with QoS 1, as the vendor's broker sends everything to the stick. The future resolves when
        the stick acknowledges the message: for a request, only once it is done with it (it answers, waits
        for our acknowledgement of the answer, then acknowledges the request)."""
        if not self.prefix:
            raise ConnectionError("the stick's topics are not known yet")
        topic = self.prefix + suffix
        self.server.traffic("down", self.client_id, topic, payload)
        self._pid = self._pid % 65535 + 1
        if (old := self._acks.pop(self._pid, None)) is not None:
            old.cancel()  # 65535 messages ago and never acknowledged
        ack: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._acks[self._pid] = ack
        await self.send(m.build_publish(topic, payload, qos=1, pid=self._pid))
        return ack

    def _learn_prefix(self, topic: str) -> None:
        if self.prefix is None and (st := stick.split_topic(topic)):
            self.prefix = st[0]
            self.update_relay()

    def update_relay(self) -> None:
        if not self.link or not self.connect or not self.prefix:
            return
        want = self.link.cloud_mode != CloudMode.OFF
        if want and self.relay is None:
            c = self.server.cloud
            self.relay = CloudRelay(self.link, self.connect, self.prefix, host=c.host, port=c.port,
                                    resolver=c.resolver, verify_tls=c.verify_tls,
                                    local_endpoints={(self.local, self.server.port),
                                                     (self.server.host, self.server.port)})
            self.relay.on_change = self.server.relay_changed
            self.relay.start()
        elif not want and self.relay is not None:
            relay, self.relay = self.relay, None
            self.server.background(relay.stop())

    async def run(self) -> None:
        try:
            while True:
                ptype, flags, body = await asyncio.wait_for(m.read_packet(self.reader), self._timeout())
                await self._handle(ptype, flags, body)
                if ptype == m.DISCONNECT:
                    break
        except (asyncio.IncompleteReadError, ConnectionError, TimeoutError, m.MqttError, OSError, ssl.SSLError):
            pass
        finally:
            await self._cleanup()

    def _timeout(self) -> float:
        keep = self.connect.keepalive if self.connect and self.connect.keepalive else 300
        return keep * 1.5 + 10

    async def _handle(self, ptype: int, flags: int, body: bytes) -> None:
        if ptype == m.CONNECT:
            self.connect = m.parse_connect(body)
            link = self.server.resolve_link(self.connect.client_id, self.peer)
            if link is None:
                log.info("stick %s from %s refused (not configured)", self.connect.client_id, self.peer)
                await self.send(b"\x20\x02\x00\x02")  # identifier rejected
                raise ConnectionError("refused")
            old = self.server.sessions.get(self.connect.client_id)
            if old is not None and old is not self:
                old.writer.close()
            self.server.sessions[self.connect.client_id] = self
            self.link = link
            link.attach(self.publish)
            link.on_cloud_mode = lambda _mode: self._mode_changed()
            await self.send(b"\x20\x02\x00\x00")  # accepted, no stored session: the stick subscribes again
            log.info("stick %s connected from %s", self.connect.client_id, self.peer)
        elif self.connect is None:
            raise ConnectionError("packet before CONNECT")
        elif ptype == m.SUBSCRIBE:
            pid, topics = m.parse_subscribe(body)
            for topic, _ in topics:
                self._learn_prefix(topic)
            await self.send(m.packet(m.SUBACK, 0, pid + bytes(min(q, 1) for _, q in topics)))
        elif ptype == m.PUBLISH:
            topic, payload, qos, packet_id, _ = m.parse_publish(flags, body)
            if qos and packet_id:  # acknowledged after m.STICK_ACK_DELAY, as the vendor's broker does
                ack = m.packet(m.PUBACK if qos == 1 else m.PUBREC, 0, packet_id)
                asyncio.get_running_loop().call_later(m.STICK_ACK_DELAY, self._ack, ack)
            self.server.traffic("up", self.client_id, topic, payload)
            self._learn_prefix(topic)
            st = stick.split_topic(topic)
            if self.link and st:
                await self.link.on_uplink(st[1], payload)
        elif ptype == m.PUBREL:
            self._ack(m.packet(m.PUBCOMP, 0, body[0:2]))
        elif ptype == m.UNSUBSCRIBE:
            self._ack(m.packet(m.UNSUBACK, 0, body[0:2]))
        elif ptype == m.PUBACK:  # the stick acknowledging what wattwatch sent it
            ack = self._acks.pop(int.from_bytes(body[0:2], "big"), None)
            if ack is not None and not ack.done():
                ack.set_result(None)
        elif ptype in (m.PUBREC, m.PUBCOMP):
            pass
        elif ptype == m.PINGREQ:
            self._ack(b"\xd0\x00")

    def drop(self) -> None:
        """Close the stick's connection on purpose. Behind the edge, say so first (DISCONNECT): a plain close
        is what a restart looks like, and the edge would keep holding the stick."""
        if self.server.settings.behind_edge:
            with contextlib.suppress(Exception):
                self.writer.write(b"\xe0\x00")
        self.writer.close()

    def _mode_changed(self) -> None:
        """Start or stop the cloud relay. When that changes whether the cloud is involved at all, make the
        stick reconnect, so its next registration goes through the path that now applies."""
        had = self.relay is not None
        self.update_relay()
        if had != (self.relay is not None):
            self.drop()

    async def _cleanup(self) -> None:
        for ack in self._acks.values():
            ack.cancel()
        self._acks.clear()
        if self.relay:
            await self.relay.stop()
            self.relay = None
        if self.connect and self.server.sessions.get(self.connect.client_id) is self:
            del self.server.sessions[self.connect.client_id]
            if self.link:
                self.link.detach()
                log.info("stick %s disconnected", self.connect.client_id)
        self.connect = None  # drop the credentials
        self.writer.close()


class StickServer:
    def __init__(self, settings: ServerSettings, resolve_link: LinkResolver, *,
                 cloud: CloudSettings | None = None, on_traffic: TrafficHook | None = None,
                 on_relay: Callable[[str, dict], None] | None = None) -> None:
        self.settings = settings
        self.host, self.port = settings.host, settings.port
        self.resolve_link = resolve_link
        self.cloud = cloud or CloudSettings()
        self.on_traffic = on_traffic
        self.on_relay = on_relay
        self.sessions: dict[str, StickSession] = {}
        self._jobs: set[asyncio.Task] = set()
        self._server: asyncio.base_events.Server | None = None

    def background(self, coro) -> None:
        t = asyncio.get_running_loop().create_task(coro)
        self._jobs.add(t)
        t.add_done_callback(self._jobs.discard)

    def traffic(self, direction: str, client_id: str, topic: str, payload: bytes) -> None:
        if self.on_traffic:
            with contextlib.suppress(Exception):
                self.on_traffic(direction, client_id, topic, payload)

    def relay_changed(self, state: dict) -> None:
        if self.on_relay:
            with contextlib.suppress(Exception):
                self.on_relay(state.get("stick_id", ""), state)

    def ssl_context(self) -> ssl.SSLContext | None:
        if not self.settings.tls:
            return None
        if not self.settings.certfile or not self.settings.keyfile:
            raise ValueError("TLS needs server.certfile and server.keyfile (see `wattwatch cert`)")
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(self.settings.certfile, self.settings.keyfile)
        return ctx

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._accept, self.host, self.port, ssl=self.ssl_context())
        if self.port == 0:
            self.port = self._server.sockets[0].getsockname()[1]
        log.info("stick server on %s:%s (%s)", self.host, self.port, "TLS" if self.settings.tls else "plain")

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = (writer.get_extra_info("peername") or ("?", 0))[0]
        if not peer_allowed(str(peer), self.settings.allow_from):
            log.info("connection from %s refused (server.allow_from)", peer)
            writer.close()
            return
        await StickSession(self, reader, writer).run()

    def relay_state(self, client_id: str) -> dict | None:
        s = self.sessions.get(client_id)
        return s.relay.describe() if s and s.relay else None

    def kick(self, client_id: str) -> bool:
        s = self.sessions.get(client_id)
        if s is None:
            return False
        s.drop()
        return True

    async def close(self) -> None:
        if self._server:
            self._server.close()
        for s in list(self.sessions.values()):
            s.writer.close()
        if self._server:
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
