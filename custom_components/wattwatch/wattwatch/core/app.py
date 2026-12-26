"""The daemon: config -> stick server and Bluetooth links, one DeviceRunner per inverter, storage, sinks, web API and
alerts."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from typing import Any

from .. import __version__
from ..config import Config, Device, split_listen
from ..protocol import stick
from ..transports.ble import BleLink
from ..transports.link import CloudMode, StickLink
from ..transports.relay import RelayReceiver
from ..transports.server import CloudSettings, ServerSettings, StickServer
from .alerts import AlertEngine
from .bus import Bus
from .device import DeviceRunner
from .events import ChangeDetector, default_severity, settings_of
from .state import StateStore

log = logging.getLogger(__name__)

STATUS_EVERY = 30.0
ROLLUP_EVERY = 120.0
PRUNE_EVERY = 86400.0
APP_DEVICE = "wattwatch"  # device id of wattwatch's own events


class App:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.started = time.time()
        self.bus = Bus()
        self.state = StateStore(cfg.data_dir)
        self.links: dict[str, StickLink | BleLink] = {}  # stick id or Bluetooth address -> link
        self.runners: dict[str, DeviceRunner] = {}  # device id -> runner
        self.stored: dict[str, dict[str, Any]] = {}  # device id -> devices row (inverters seen before)
        host, port = split_listen(cfg.server.listen, 8883)
        self.server = StickServer(
            ServerSettings(host, port, cfg.server.certfile or None, cfg.server.keyfile or None, cfg.server.tls,
                           list(cfg.server.allow_from), cfg.server.behind_edge),
            self._resolve_link,
            cloud=CloudSettings(cfg.cloud.host, cfg.cloud.port, cfg.cloud.resolver or None, cfg.cloud.verify_tls),
            on_relay=lambda stick_id, _state: self._relay_changed(stick_id))
        self.detector = ChangeDetector(self)
        self.alerts = AlertEngine(self, cfg.alerts)
        self.db: Any = None
        if cfg.storage.enabled:
            from ..storage import Database
            self.db = Database(cfg.db_path)
        self.sinks: dict[str, Any] = {}  # name -> sink (mqtt, influxdb)
        self.web: Any = None
        self.relay = RelayReceiver(self, cfg.relay) if cfg.relay.enabled else None
        self._tasks: list[asyncio.Task] = []
        self._stopping = False
        self._last_stored: dict[str, float] = {}
        self._last_settings: dict[str, dict[str, Any]] = {}
        self._known_sn: dict[str, str] = {}
        self._rollup_from: dict[str, float] = {}  # device -> oldest reading a replay added

    # ----- devices -----

    def _resolve_link(self, stick_id: str, peer: str) -> StickLink | None:
        if stick_id in self.links:
            return self.links[stick_id]
        dev = self.cfg.device_for(stick_id)
        if dev is None:
            return None
        return self._add_stick(dev, dev.name or stick_id, stick_id)

    def relay_runner(self) -> DeviceRunner:
        """The inverter a Bluetooth relay reads: the stick's, or one of its own if no stick ever connected."""
        device_id = self.cfg.relay_device
        if device_id not in self.runners:
            dev = next((d for d in self.cfg.devices if d.name == device_id), Device(name=device_id))
            stick_id = (self.stored.get(device_id) or {}).get("stick_id") or ""
            # Not a stick's id (digits): the address of an inverter wattwatch used to read over Bluetooth itself.
            self._add_stick(dev, device_id, stick_id if stick_id.isdigit() else "")
        return self.runners[device_id]

    def _add_stick(self, dev: Device, device_id: str, stick_id: str) -> StickLink:
        saved = self.state.stick(stick_id)
        mode = saved.get("cloud_mode") or self.cfg.cloud.mode
        if mode != self.cfg.cloud.mode:
            log.info("%s: cloud mode %s (set at runtime; config says %s)", device_id, mode, self.cfg.cloud.mode)
        link = StickLink(stick_id, device_id, CloudMode(mode), inverter_id=saved.get("inverter_id"),
                         upload_buffer=self.cfg.cloud.buffer_uploads)
        link.on_inverter_id = lambda i: self.state.update(stick_id, inverter_id=i)
        link.saved_register = saved.get("register")
        link.on_register = lambda r: self.state.update(stick_id, register=r)
        s = self.cfg.storage
        if self.db and s.raw_retention_days > 0:
            link.on_traffic = lambda direction, topic, payload, kind: (
                (kind != "own" or s.raw_own)
                and self.db.add_raw(device_id, time.time(), direction, kind, topic, payload))
        self._add(link, device_id, dev)
        log.info("device %s = stick %s", device_id, stick_id or "none (Bluetooth relay only)")
        if self.db and stick_id and not link.saved_register:
            self._spawn(self._register_from_raw(link, device_id, stick_id))
        return link

    def _add_bluetooth(self, dev: Device) -> None:
        link = BleLink(dev.address, dev.name)
        self._add(link, link.name, dev)
        log.info("device %s = Bluetooth %s", link.name, dev.address)
        link.start()

    def _add(self, link: StickLink | BleLink, device_id: str, dev: Device) -> None:
        link.on_event = lambda kind, msg, data: self.bus.publish(
            "event", (device_id, kind, msg, {"severity": default_severity(kind, msg), **data}))
        runner = DeviceRunner(self, link, device_id, self.cfg.poll_for(dev))
        before = self.runners.get(device_id)
        if before and not before.link.stick_id:  # known from a relay only until now
            runner.take_over(before)
            self._spawn(before.stop())
        if link.stick_id:
            self.links[link.stick_id] = link
        self.runners[device_id] = runner
        runner.start()
        if self.db:
            self._spawn(self.db.upsert_device(device_id, device_id, link.stick_id))
            self.stored.setdefault(device_id, {"id": device_id, "name": device_id, "first_seen": time.time()})
            self.stored[device_id]["stick_id"] = link.stick_id

    async def _register_from_raw(self, link: StickLink, device_id: str, stick_id: str) -> None:
        """No registration in state.json (it is kept there since 0.4.1): take the stick's latest one from the
        stored raw messages, so a new cloud session can repeat it (StickLink.cloud_session_started)."""
        rows = await self.db.raw(device_id, kinds=["stick:" + stick.FUNC_REGISTER], limit=1)
        message = rows[0].get("message") if rows else None
        if link.saved_register or not isinstance(message, dict):
            return
        link.saved_register = {k: v for k, v in message.items() if k not in ("traceId", "localDateTime")}
        self.state.update(stick_id, register=link.saved_register)

    def device_ids(self) -> list[str]:
        """Connected inverters first, then ones only in the database."""
        return [*self.runners, *(d for d in self.stored if d not in self.runners)]

    def set_cloud_mode(self, device_id: str, mode: str) -> None:
        runner = self.runners[device_id]
        if not isinstance(runner.link, StickLink):
            raise ValueError("there is no cloud relay over Bluetooth")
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
        relay_st = self._relay_status(runner.id)
        relay = self.server.relay_state(link.stick_id)
        cloud = ({"state": "off"} if link.cloud_mode == CloudMode.OFF
                 else relay or {"state": "waiting for the stick", "error": None})
        st = link.stick_status
        age = runner.reading_age
        return {
            "device": runner.id, "version": __version__, "transport": link.transport,
            "connected": link.attached or bool(relay_st and relay_st["online"]),
            "stick_connected": link.attached, "stick_online": link.online, "stick_known": bool(link.stick_id),
            "link_error": link.error, "relay": relay_st,
            "inverter_sn": link.inverter_sn or (runner.reading or {}).get("inverter_serial"),
            "cloud_mode": str(link.cloud_mode),
            "cloud": {k: cloud.get(k) for k in ("state", "error", "host")},
            "reading_age": None if age is None else round(age, 1),
            "last_source": (runner.reading or {}).get("source"),
            "polls_ok": runner.polls_ok, "polls_failed": runner.polls_failed,
            "readings_dropped": runner.readings_dropped,
            "stick_signal": st.get("signalStrength"), "stick_upload_minutes": st.get("dataUploadCycle"),
            "stick_clock_offset": None if link.clock_offset is None else round(link.clock_offset, 1),
            **{k: v for k, v in link.stats.items()},
        }

    def _relay_status(self, device_id: str) -> dict[str, Any] | None:
        """The Bluetooth relay's state, for the inverter it reads (None: no relay set up for this one)."""
        return self.relay.describe() if self.relay and device_id == self.cfg.relay_device else None

    def _offline_status(self, device_id: str) -> dict[str, Any]:
        row = self.stored.get(device_id, {})
        saved = self.state.stick(row.get("stick_id") or "")
        return {"device": device_id, "version": __version__, "connected": False, "stick_connected": False,
                "stick_online": False, "stick_known": bool(row.get("stick_id")),
                "relay": self._relay_status(device_id),
                "inverter_sn": row.get("inverter_sn"), "cloud_mode": saved.get("cloud_mode") or self.cfg.cloud.mode,
                "cloud": {"state": "waiting for the stick", "error": None, "host": None}, "reading_age": None,
                "last_source": None, "polls_ok": 0, "polls_failed": 0, "stick_signal": None,
                "stick_upload_minutes": None}

    def device_view(self, device_id: str) -> dict[str, Any]:
        runner = self.runners.get(device_id)
        row = self.stored.get(device_id) or {}
        poll = runner.poll if runner else self.cfg.poll
        status = self.status(runner) if runner else self._offline_status(device_id)
        if not status.get("inverter_sn"):
            status["inverter_sn"] = row.get("inverter_sn")
        return {
            "id": device_id, "name": device_id, "status": status,
            "reading": runner.reading if runner else None,
            "stick_id": runner.link.stick_id if runner else row.get("stick_id"),
            "connected": status["connected"],
            "last_ok": runner.last_reading if runner else None,
            "poll": {"interval": poll.interval, "medium_every": poll.medium_every, "slow_every": poll.slow_every},
            "cloud_config_mode": self.cfg.cloud.mode,
            "first_seen": row.get("first_seen"),
        }

    def overview(self) -> dict[str, Any]:
        a, s = self.cfg.alerts, self.cfg.storage
        return {
            "version": __version__, "started": self.started,
            "devices": [self.device_view(d) for d in self.device_ids()],
            "server": {"enabled": self.cfg.uses_sticks, "listen": self.cfg.server.listen, "tls": self.cfg.server.tls,
                       "allow_from": list(self.cfg.server.allow_from),
                       "sticks": sorted(sid for sid, link in self.links.items()
                                        if link.attached and link.transport == "wifi")},
            "cloud": {"mode": self.cfg.cloud.mode, "host": self.cfg.cloud.host},
            "relay": {"enabled": bool(self.relay), "device": self.cfg.relay_device if self.relay else None,
                      "interval": self.cfg.relay.interval, "settings_every": self.cfg.relay.settings_every},
            "poll": {"interval": self.cfg.poll.interval, "medium_every": self.cfg.poll.medium_every,
                     "slow_every": self.cfg.poll.slow_every},
            "storage": {"enabled": bool(self.db), "file": os.path.basename(self.cfg.db_path) if self.db else None,
                        "sample_interval": s.sample_interval, "retention_days": s.retention_days,
                        "event_retention_days": s.event_retention_days, "raw_retention_days": s.raw_retention_days},
            "sinks": {name: {"enabled": x.enabled, **x.describe()} for name, x in self.sinks.items()},
            "rules": self.alerts.describe(),
            "alerts": {"telegram": bool(a.telegram_token and a.telegram_chat), "webhook": bool(a.webhook),
                       "ntfy": bool(a.ntfy), "on": list(a.on), "stick_offline_minutes": a.stick_offline_minutes,
                       "cloud_down_minutes": a.cloud_down_minutes, "stale_minutes": a.stale_minutes,
                       "relay_offline_minutes": a.relay_offline_minutes},
            "web": {"auth": self.cfg.web.auth, "token_set": bool(self.cfg.web.token)},
        }

    async def set_sink_enabled(self, name: str, enabled: bool) -> None:
        """Switch an output on or off without a restart; remembered across restarts (with storage)."""
        sink = self.sinks.get(name)
        if sink is None:
            raise ValueError(f"no output named {name!r}")
        sink.enabled = enabled
        if self.db:
            await self.db.set_kv(f"sink:{name}", enabled)
            await self.db.add_event(APP_DEVICE, time.time(), "app", "info",
                                    f"{name} output {'switched on' if enabled else 'switched off'}")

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
            # Inverters seen before whose stick has not connected since this start: their status says so, so
            # the stick-offline alert fires for them too (a restart must not hide a stick that is gone).
            for device in [d for d in self.stored if d not in self.runners]:
                if not self._stopping:
                    self.bus.publish("status", (device, self._offline_status(device)))

    # ----- recording -----

    def _spawn(self, coro: Any) -> None:
        try:
            t = asyncio.get_running_loop().create_task(coro)
        except RuntimeError:  # no running loop
            coro.close()
            return
        self._tasks.append(t)
        t.add_done_callback(lambda x: self._tasks.remove(x) if x in self._tasks else None)

    def _record(self, item: tuple[str, dict[str, Any]]) -> None:
        device, reading = item
        ts = reading.get("ts") or time.time()
        interval = self.cfg.storage.sample_interval
        if not interval or ts - self._last_stored.get(device, 0) >= interval:
            self._last_stored[device] = ts
            self.db.add_sample(device, reading)
        settings = settings_of(reading)
        if settings is not None and settings != self._last_settings.get(device):
            self._last_settings[device] = settings
            self._spawn(self.db.add_config(device, "settings", settings, ts))

    def _store_backfill(self, item: tuple[str, dict[str, Any]]) -> None:
        """A reading the stick took while it could not report (replayed after a disconnect)."""
        device, reading = item
        self.db.add_sample(device, reading)
        self._rollup_from[device] = min(self._rollup_from.get(device, reading["ts"]), reading["ts"])

    def _store_event(self, item: tuple[str, str, str, dict[str, Any]]) -> None:
        device, kind, message, data = item
        data = dict(data)
        severity = data.pop("severity", None) or default_severity(kind, message)
        log.log(logging.WARNING if severity != "info" else logging.INFO, "%s %s: %s", device, kind, message)
        self._spawn(self.db.add_event(device, time.time(), kind, severity, message, data))

    def _store_status(self, item: tuple[str, dict[str, Any]]) -> None:
        device, st = item
        sn = st.get("inverter_sn")
        if sn and self._known_sn.get(device) != sn:
            self._known_sn[device] = sn
            runner = self.runners.get(device)
            self._spawn(self.db.upsert_device(device, device, runner.link.stick_id if runner else "", sn))
            self.stored.setdefault(device, {"id": device, "name": device})["inverter_sn"] = sn

    async def _maintenance(self) -> None:
        from ..storage.rollup import catch_up, rollup
        try:
            n = await catch_up(self.db)
            if n:
                log.info("rolled up %d hour(s) of readings", n)
        except Exception:
            log.exception("rollup catch-up failed")
        last_prune = 0.0
        while True:
            await asyncio.sleep(ROLLUP_EVERY)
            try:
                for device in list(self.runners):
                    since = self._rollup_from.pop(device, None)
                    await rollup(self.db, device, min(since, time.time() - 7200) if since else None)
                s = self.cfg.storage
                if time.time() - last_prune > PRUNE_EVERY and (s.retention_days or s.event_retention_days
                                                               or s.raw_retention_days):
                    last_prune = time.time()
                    pruned = await self.db.prune(s.retention_days, s.event_retention_days, s.raw_retention_days)
                    if any(pruned.values()):
                        log.info("pruned %s", pruned)
            except Exception:
                log.exception("storage maintenance failed")

    # ----- lifecycle -----

    async def start(self) -> None:
        if self.db:
            try:
                await self.db.open()
            except Exception:
                # History is a nice-to-have; the relay keeps the vendor app working and must start regardless.
                log.exception("cannot open the database %s; running without storage", self.cfg.db_path)
                self.db = None
        if self.db:
            self.stored = {d["id"]: d for d in await self.db.devices()}
            self.bus.subscribe("reading", self._record)
            self.bus.subscribe("event", self._store_event)
            self.bus.subscribe("backfill", self._store_backfill)
            self.bus.subscribe("status", self._store_status)
            await self.db.add_event(APP_DEVICE, time.time(), "app", "info", f"wattwatch {__version__} started")
            self._tasks.append(asyncio.create_task(self._maintenance(), name="storage"))
        self.detector.start()
        if self.cfg.mqtt.enabled:
            from ..sinks.mqtt import MqttSink
            self.sinks["mqtt"] = MqttSink(self, self.cfg.mqtt)
        if self.cfg.influxdb.enabled:
            from ..sinks.influx import InfluxSink
            self.sinks["influxdb"] = InfluxSink(self, self.cfg.influxdb)
        for name, sink in self.sinks.items():
            if self.db:
                sink.enabled = await self.db.get_kv(f"sink:{name}", True)
            await sink.start()
        if self.cfg.web.enabled:
            from ..web.server import WebServer
            host, port = split_listen(self.cfg.web.listen, 8080)
            self.web = WebServer(self, host, port)
            await self.web.start()
        self.alerts.start()
        if self.cfg.uses_sticks:
            await self.server.start()
        for dev in self.cfg.bluetooth:
            self._add_bluetooth(dev)
        self._tasks.append(asyncio.create_task(self._status_loop(), name="status"))
        log.info("wattwatch %s running (%s)", __version__,
                 f"cloud mode {self.cfg.cloud.mode}" if self.cfg.uses_sticks else "Bluetooth only")

    async def stop(self) -> None:
        self._stopping = True
        for t in list(self._tasks):
            t.cancel()
        for t in list(self._tasks):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        await self.server.close()
        for runner in self.runners.values():
            await runner.stop()
            if isinstance(runner.link, BleLink):
                await runner.link.close()
        if self.web:
            await self.web.stop()
        for sink in self.sinks.values():
            await sink.stop()
        if self.db and self.db.is_open:
            await self.db.close()

    async def run_forever(self) -> None:
        await self.start()
        try:
            await asyncio.Event().wait()
        finally:
            await self.stop()
