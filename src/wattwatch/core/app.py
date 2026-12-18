"""The daemon: config -> stick server, one DeviceRunner per stick, sinks, web API and alerts."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

from .. import __version__
from ..config import Config, split_listen
from ..transports.link import CloudMode, StickLink
from ..transports.server import CloudSettings, ServerSettings, StickServer
from .alerts import AlertEngine
from .bus import Bus
from .device import DeviceRunner
from .state import StateStore

log = logging.getLogger(__name__)

STATUS_EVERY = 30.0


class App:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.bus = Bus()
        self.state = StateStore(cfg.data_dir)
        self.links: dict[str, StickLink] = {}  # stick id -> link
        self.runners: dict[str, DeviceRunner] = {}  # device id -> runner
        host, port = split_listen(cfg.server.listen, 8883)
        self.server = StickServer(
            ServerSettings(host, port, cfg.server.certfile or None, cfg.server.keyfile or None, cfg.server.tls,
                           list(cfg.server.allow_from)),
            self._resolve_link,
            cloud=CloudSettings(cfg.cloud.host, cfg.cloud.port, cfg.cloud.resolver or None, cfg.cloud.verify_tls),
            on_relay=lambda stick_id, _state: self._relay_changed(stick_id))
        self.alerts = AlertEngine(self, cfg.alerts)
        self.sinks: list[Any] = []
        self.web: Any = None
        self._tasks: list[asyncio.Task] = []
        self._stopping = False

    # ----- devices -----

    def _resolve_link(self, stick_id: str, peer: str) -> StickLink | None:
        if stick_id in self.links:
            return self.links[stick_id]
        dev = self.cfg.device_for(stick_id)
        if dev is None:
            return None
        device_id = dev.name or stick_id
        saved = self.state.stick(stick_id)
        mode = saved.get("cloud_mode") or self.cfg.cloud.mode
        if mode != self.cfg.cloud.mode:
            log.info("%s: cloud mode %s (set at runtime; config says %s)", device_id, mode, self.cfg.cloud.mode)
        link = StickLink(stick_id, device_id, CloudMode(mode), inverter_id=saved.get("inverter_id"),
                         upload_buffer=self.cfg.cloud.buffer_uploads)
        link.on_inverter_id = lambda i: self.state.update(stick_id, inverter_id=i)
        link.on_event = lambda kind, msg, data: self.bus.publish("event", (device_id, kind, msg, data))
        runner = DeviceRunner(self, link, device_id, self.cfg.poll)
        self.links[stick_id] = link
        self.runners[device_id] = runner
        runner.start()
        log.info("device %s = stick %s", device_id, stick_id)
        return link

    def set_cloud_mode(self, device_id: str, mode: str) -> None:
        runner = self.runners[device_id]
        mode = CloudMode(mode)
        override = None if mode == CloudMode(self.cfg.cloud.mode) else str(mode)
        self.state.update(runner.link.stick_id, cloud_mode=override)
        runner.link.set_cloud_mode(mode)
        self.status_changed(runner)

    def _relay_changed(self, stick_id: str) -> None:
        link = self.links.get(stick_id)
        if link and link.name in self.runners:
            self.status_changed(self.runners[link.name])

    def status(self, runner: DeviceRunner) -> dict[str, Any]:
        link = runner.link
        relay = self.server.relay_state(link.stick_id)
        cloud = ({"state": "off"} if link.cloud_mode == CloudMode.OFF
                 else relay or {"state": "waiting for the stick", "error": None})
        st = link.stick_status
        age = runner.reading_age
        return {
            "device": runner.id, "version": __version__,
            "stick_connected": link.attached, "stick_online": link.online,
            "inverter_sn": link.inverter_sn, "cloud_mode": str(link.cloud_mode),
            "cloud": {k: cloud.get(k) for k in ("state", "error", "host")},
            "reading_age": None if age is None else round(age, 1),
            "last_source": (runner.reading or {}).get("source"),
            "polls_ok": runner.polls_ok, "polls_failed": runner.polls_failed,
            "stick_signal": st.get("signalStrength"), "stick_upload_minutes": st.get("dataUploadCycle"),
            **{k: v for k, v in link.stats.items()},
        }

    def status_changed(self, runner: DeviceRunner) -> None:
        if self._stopping:
            return
        with contextlib.suppress(RuntimeError):  # no running loop (tests)
            self.bus.publish("status", (runner.id, self.status(runner)))

    async def _status_loop(self) -> None:
        while True:
            await asyncio.sleep(STATUS_EVERY)
            for runner in list(self.runners.values()):
                self.status_changed(runner)

    # ----- lifecycle -----

    async def start(self) -> None:
        if self.cfg.mqtt.enabled:
            from ..sinks.mqtt import MqttSink
            self.sinks.append(MqttSink(self, self.cfg.mqtt))
        for sink in self.sinks:
            await sink.start()
        if self.cfg.web.enabled:
            from ..web.server import WebServer
            host, port = split_listen(self.cfg.web.listen, 8080)
            self.web = WebServer(self, host, port, self.cfg.web.token)
            await self.web.start()
        self.alerts.start()
        await self.server.start()
        self._tasks.append(asyncio.create_task(self._status_loop(), name="status"))
        log.info("wattwatch %s running (cloud mode %s)", __version__, self.cfg.cloud.mode)

    async def stop(self) -> None:
        self._stopping = True
        for t in self._tasks:
            t.cancel()
        await self.server.close()
        for runner in self.runners.values():
            await runner.stop()
        if self.web:
            await self.web.stop()
        for sink in self.sinks:
            await sink.stop()

    async def run_forever(self) -> None:
        await self.start()
        try:
            await asyncio.Event().wait()
        finally:
            await self.stop()
