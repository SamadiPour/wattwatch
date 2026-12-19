"""Cloud relay: keeps the WattSeek cloud (and so the vendor app) working while wattwatch reads locally.

For one connected stick the relay opens its own MQTT connection to the vendor's broker, logging in
exactly as the stick did (same client id, credentials and session flags, held in memory only, never
logged or stored). Unlike the stick, it checks the broker's TLS certificate. It subscribes to the
stick's request topic there; the StickLink decides what passes in each direction.

Adapted from packwatch's CloudRelay (SamadiPour/packwatch, MIT).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import ssl
from collections.abc import Callable

from ..protocol import stick
from .dns import resolve
from .link import CloudMode, StickLink
from .mqtt import ConnectInfo, MqttClient, MqttError

log = logging.getLogger(__name__)

DEFAULT_HOST = "iot-broker-eur.ifpserver.com"  # EU region
DEFAULT_PORT = 8883
PUBLISH_TIMEOUT = 10.0
# The cloud's path can stop carrying packets without closing the connection (seen 2026-12-19: the inverter
# went offline in the app for ~20 min while the relay still looked connected). Ping it this often and drop the
# connection after this long without anything from it, so the relay reconnects within about two minutes.
PING_INTERVAL = 30.0
DEAD_AFTER = 75.0


class CloudRelay:
    def __init__(self, link: StickLink, connect: ConnectInfo, prefix: str, *, host: str = DEFAULT_HOST,
                 port: int = DEFAULT_PORT, resolver: str | None = None, verify_tls: bool = True,
                 local_endpoints: set[tuple[str, int]] | None = None, retry_seconds: float = 30.0) -> None:
        self.link, self.connect_info, self.prefix = link, connect, prefix
        self.host, self.port, self.resolver, self.verify_tls = host, port, resolver, verify_tls
        self.local_endpoints = local_endpoints or set()  # our own server: never relay to it
        self.retry_seconds = retry_seconds
        self.client: MqttClient | None = None
        self._state = "stopped"
        self.error: str | None = None
        self.on_change: Callable[[dict], None] | None = None
        self._task: asyncio.Task | None = None
        self._jobs: set[asyncio.Task] = set()

    @property
    def state(self) -> str:
        return self._state

    @state.setter
    def state(self, value: str) -> None:
        if value != self._state:
            self._state = value
            if self.on_change:
                with contextlib.suppress(Exception):
                    self.on_change(self.describe())

    @property
    def connected(self) -> bool:
        return bool(self.client and self.client.connected)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name=f"cloud-relay-{self.link.name}")
            self.link.upstream = self.forward
            self.link.upstream_ready = lambda: self.connected

    async def stop(self) -> None:
        if self.link.upstream == self.forward:  # a newer session's relay may own the link by now
            self.link.upstream = None
            self.link.upstream_ready = lambda: False
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
        if self.client:
            await self.client.close()
        self.client = None
        self.state = "stopped"

    async def forward(self, suffix: str, payload: bytes) -> None:
        if not self.client or not self.client.connected:
            raise MqttError("cloud not connected")
        await self.client.publish(self.prefix + suffix, payload, qos=1, timeout=PUBLISH_TIMEOUT)

    def _on_message(self, topic: str, payload: bytes) -> None:
        if not topic.startswith(self.prefix):
            return
        job = asyncio.create_task(self.link.on_cloud_downlink(topic[len(self.prefix):], payload))
        self._jobs.add(job)
        job.add_done_callback(self._jobs.discard)

    def _tls(self) -> ssl.SSLContext:
        ctx = ssl.create_default_context()
        if not self.verify_tls:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        return ctx

    async def _run(self) -> None:
        while self.link.cloud_mode != CloudMode.OFF:
            try:
                self.state = "resolving"
                addresses = await resolve(self.host, self.resolver)
                addresses = [a for a in addresses if (a, self.port) not in self.local_endpoints]
                if not addresses:
                    raise MqttError(f"{self.host} resolves only to this machine (local DNS override?). "
                                    "Scope the override to the stick, or set cloud.resolver, e.g. 1.1.1.1")
                self.state = "connecting"
                self.client = MqttClient.from_connect(addresses[0], self.port, self.connect_info,
                                                      tls=self._tls(), server_hostname=self.host,
                                                      ping_interval=PING_INTERVAL, dead_after=DEAD_AFTER)
                self.client.on_message = self._on_message
                self.link.cloud_session_started()
                await self.client.connect()
                await self.client.subscribe([self.prefix + stick.REQUEST_SUFFIX + "+"], qos=1)
                self.error = None
                self.state = "connected"
                log.info("%s: cloud relay connected to %s (%s)", self.link.name, self.host, self.link.cloud_mode)
                await self.link.flush_buffer()
                assert self.client.closed is not None
                await self.client.closed
                self.state = "disconnected"
                self.error = self.client.close_reason
                log.warning("%s: cloud relay disconnected (%s)", self.link.name, self.client.close_reason or "closed")
            except asyncio.CancelledError:
                raise
            except (MqttError, OSError, ssl.SSLError, TimeoutError) as e:
                self.error = str(e)
                self.state = "error"
                log.warning("%s: cloud relay: %s", self.link.name, e)
            if self.client:
                await self.client.close()
            await asyncio.sleep(self.retry_seconds)

    def describe(self) -> dict:
        return {"stick_id": self.link.stick_id, "mode": str(self.link.cloud_mode), "state": self.state,
                "error": self.error, "host": self.host}
