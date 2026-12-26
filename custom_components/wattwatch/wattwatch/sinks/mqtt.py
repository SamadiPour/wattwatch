"""MQTT publisher with Home Assistant device discovery.

Topics (base = mqtt.base_topic, default "wattwatch"):
  <base>/status                    online / offline (retained, last will)
  <base>/<device>/state            JSON reading, every key present (null = no data yet)
  <base>/<device>/status           JSON health: stick, cloud relay, reading age, counters
  <base>/<device>/availability     online while the stick is connected and readings are fresh
  <base>/<device>/event            JSON events (not retained)
  <base>/<device>/cloud_mode/set   only with mqtt.cloud_mode_control = true: off / readonly / mirror

Home Assistant gets one device discovery message per device at <discovery_prefix>/device/wattwatch_<device>/config,
sent again whenever Home Assistant announces itself on <discovery_prefix>/status. Every entity is a sensor or
binary sensor; nothing here can change the inverter. The optional cloud mode select only changes wattwatch.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from typing import TYPE_CHECKING, Any

from .. import __version__
from ..protocol import registers
from ..transports.link import CloudMode
from ..transports.mqtt import MqttClient, MqttError

if TYPE_CHECKING:
    from ..config import Mqtt
    from ..core.app import App

log = logging.getLogger(__name__)

URL = "https://github.com/ahbanavi/wattwatch"

# key, name, icon, diagnostic
TEXT_SENSORS: tuple[tuple[str, str, str, bool], ...] = (
    ("inverter_state", "Inverter state", "mdi:state-machine", False),
    ("charge_stage", "Charge stage", "mdi:battery-charging", False),
    ("faults", "Faults", "mdi:alert-octagon", False),
    ("alarms", "Alarms", "mdi:alert", False),
    ("inverter_state_code", "Inverter state code", "mdi:numeric", True),
    ("firmware_version", "Firmware version", "mdi:chip", True),
    ("protocol_version", "Protocol version", "mdi:file-document-outline", True),
    ("inverter_serial", "Serial number", "mdi:identifier", True),
    ("inverter_clock", "Inverter clock", "mdi:clock-outline", True),
    ("fault_code", "Fault code", "mdi:numeric", True),
    ("alarm_code", "Alarm code", "mdi:numeric", True),
    *((s.key, s.name, "mdi:cog", True) for s in registers.ENUM_SETTINGS),
)
STATE_KEYS = ("ts", "source", *(r.key for r in registers.REGISTERS), *(k for k, *_ in TEXT_SENSORS), "problem")


def slug(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", text).strip("_").lower() or "inverter"


def state_payload(reading: dict[str, Any]) -> dict[str, Any]:
    out = {k: reading.get(k) for k in STATE_KEYS}
    for k in ("faults", "alarms"):
        if isinstance(out[k], list):
            out[k] = ", ".join(out[k]) or "none"
    return out


class MqttSink:
    def __init__(self, app: App, cfg: Mqtt) -> None:
        self.app, self.cfg = app, cfg
        self.client: MqttClient | None = None
        self.state = "stopped"
        self.error: str | None = None
        self.published = 0
        self.enabled = True  # switched at runtime (API, dashboard); off: nothing is published
        self._task: asyncio.Task | None = None
        self._announced: set[str] = set()

    @property
    def base(self) -> str:
        return self.cfg.base_topic.rstrip("/")

    def describe(self) -> dict[str, Any]:
        return {"type": "mqtt", "state": self.state, "error": self.error, "published": self.published,
                "broker": f"{self.cfg.host}:{self.cfg.port}"}

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="mqtt-sink")
        self.app.bus.subscribe("reading", self._on_reading)
        self.app.bus.subscribe("status", self._on_status)
        self.app.bus.subscribe("event", self._on_event)

    async def stop(self) -> None:
        if self.client and self.client.connected:
            with contextlib.suppress(Exception):
                await self.client.publish(f"{self.base}/status", "offline", retain=True)
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
        if self.client:
            await self.client.close()

    async def _run(self) -> None:
        while True:
            try:
                self.state = "connecting"
                self.client = MqttClient(self.cfg.host, self.cfg.port, client_id=self.cfg.client_id,
                                         username=self.cfg.username or None, password=self.cfg.password or None,
                                         tls=self.cfg.tls, will=(f"{self.base}/status", b"offline", True))
                self.client.on_message = self._on_message
                await self.client.connect()
                topics = [f"{self.cfg.discovery_prefix}/status"]
                if self.cfg.cloud_mode_control:
                    topics.append(f"{self.base}/+/cloud_mode/set")
                await self.client.subscribe(topics)
                await self.client.publish(f"{self.base}/status", "online", retain=True)
                self.state, self.error = "connected", None
                self._announced.clear()
                for runner in list(self.app.runners.values()):
                    await self._announce(runner.id)
                    if runner.reading:
                        await self._publish_state(runner.id, runner.reading)
                    await self._publish_status(runner.id, self.app.status(runner))
                assert self.client.closed is not None
                await self.client.closed
                self.state = "disconnected"
            except asyncio.CancelledError:
                raise
            except (MqttError, OSError) as e:
                self.state, self.error = "error", str(e)
                log.warning("MQTT: %s", e)
            if self.client:
                await self.client.close()
            await asyncio.sleep(15)

    async def _pub(self, topic: str, payload: dict[str, Any] | str, retain: bool | None = None) -> None:
        if not self.enabled:
            return
        if not self.client or not self.client.connected:
            return
        data = payload if isinstance(payload, str) else json.dumps(payload, separators=(",", ":"))
        try:
            await self.client.publish(topic, data, retain=self.cfg.retain if retain is None else retain)
            self.published += 1
        except (MqttError, OSError) as e:
            log.debug("MQTT publish failed: %s", e)

    async def _on_message(self, topic: str, payload: bytes) -> None:
        text = payload.decode(errors="replace").strip()
        if topic == f"{self.cfg.discovery_prefix}/status" and text == "online":
            self._announced.clear()
            for runner in list(self.app.runners.values()):
                await self._announce(runner.id)
            return
        if self.cfg.cloud_mode_control and topic.startswith(f"{self.base}/") and topic.endswith("/cloud_mode/set"):
            device = topic[len(self.base) + 1:-len("/cloud_mode/set")]
            runner = next((r for r in self.app.runners.values() if slug(r.id) == device), None)
            if runner is None:
                return
            try:
                self.app.set_cloud_mode(runner.id, text)
            except ValueError:
                log.warning("MQTT: ignoring cloud mode %r for %s", text, runner.id)

    async def _on_reading(self, item: tuple[str, dict[str, Any]]) -> None:
        device, reading = item
        if device not in self._announced:
            await self._announce(device)
        await self._publish_state(device, reading)

    async def _publish_state(self, device: str, reading: dict[str, Any]) -> None:
        await self._pub(f"{self.base}/{slug(device)}/state", state_payload(reading))

    async def _on_status(self, item: tuple[str, dict[str, Any]]) -> None:
        device, status = item
        if device not in self._announced:
            await self._announce(device)
        await self._publish_status(device, status)

    async def _publish_status(self, device: str, status: dict[str, Any]) -> None:
        d = slug(device)
        await self._pub(f"{self.base}/{d}/status", status)
        age = status.get("reading_age")
        runner = self.app.runners.get(device)
        interval = runner.poll.interval if runner else self.app.cfg.poll.interval
        fresh = age is not None and age <= max(3 * interval, 900)
        await self._pub(f"{self.base}/{d}/availability",
                        "online" if status.get("connected") and fresh else "offline")

    async def _on_event(self, item: tuple[str, str, str, dict[str, Any]]) -> None:
        device, kind, message, data = item
        await self._pub(f"{self.base}/{slug(device)}/event", {"kind": kind, "message": message, **data},
                        retain=False)

    def discovery(self, device: str) -> dict[str, Any]:
        d = slug(device)
        uid = f"wattwatch_{d}"
        state_t, status_t = f"{self.base}/{d}/state", f"{self.base}/{d}/status"
        live = [{"topic": f"{self.base}/status"}, {"topic": f"{self.base}/{d}/availability"}]
        daemon = [{"topic": f"{self.base}/status"}]
        cmps: dict[str, dict[str, Any]] = {}
        runner = self.app.runners.get(device)
        ble = bool(runner) and runner.link.transport == "ble"

        def add(key: str, platform: str, name: str, topic: str, template: str, avail: list[dict[str, str]],
                **extra: Any) -> None:
            cmps[key] = {"p": platform, "unique_id": f"{uid}_{key}", "name": name,
                         "default_entity_id": f"{platform}.{d}_{key}", "state_topic": topic,
                         "value_template": template, "availability": avail, "availability_mode": "all",
                         **{k: v for k, v in extra.items() if v is not None}}

        for reg in registers.REGISTERS:
            if reg.relay and not (self.app.relay and device == self.app.cfg.relay_device):
                continue
            add(reg.key, "sensor", reg.name, state_t, f"{{{{ value_json.{reg.key} }}}}", live,
                unit_of_measurement=reg.unit, device_class=reg.device_class, state_class=reg.state_class,
                entity_category="diagnostic" if reg.diagnostic else None)
        for key, name, icon, diagnostic in TEXT_SENSORS:
            add(key, "sensor", name, state_t, f"{{{{ value_json.{key} }}}}", live, icon=icon,
                entity_category="diagnostic" if diagnostic else None)
        add("problem", "binary_sensor", "Problem", state_t,
            "{{ 'ON' if value_json.problem else 'OFF' }}", live, device_class="problem")
        add("stick_connected", "binary_sensor", "Bluetooth connected" if ble else "Wi-Fi stick connected", status_t,
            "{{ 'ON' if value_json.stick_connected else 'OFF' }}", daemon, device_class="connectivity",
            entity_category="diagnostic")
        if not ble:
            add("cloud_connected", "binary_sensor", "Cloud relay connected", status_t,
                "{{ 'ON' if value_json.cloud.state == 'connected' else 'OFF' }}", daemon, device_class="connectivity",
                entity_category="diagnostic")
            add("cloud_state", "sensor", "Cloud relay state", status_t, "{{ value_json.cloud.state }}", daemon,
                icon="mdi:cloud-sync", entity_category="diagnostic")
        add("reading_age", "sensor", "Reading age", status_t, "{{ value_json.reading_age }}", daemon,
            unit_of_measurement="s", device_class="duration", state_class="measurement",
            entity_category="diagnostic")
        add("stick_signal", "sensor", "Bluetooth signal" if ble else "Wi-Fi signal", status_t,
            "{{ value_json.stick_signal }}", daemon,
            unit_of_measurement="dBm", device_class="signal_strength", state_class="measurement",
            entity_category="diagnostic")
        if ble:
            pass  # no cloud relay
        elif self.cfg.cloud_mode_control:
            add("cloud_mode", "select", "Cloud relay mode", status_t, "{{ value_json.cloud_mode }}", daemon,
                command_topic=f"{self.base}/{d}/cloud_mode/set", options=[str(m) for m in CloudMode],
                icon="mdi:cloud-lock", entity_category="config")
        else:
            add("cloud_mode", "sensor", "Cloud relay mode", status_t, "{{ value_json.cloud_mode }}", daemon,
                icon="mdi:cloud-lock", entity_category="diagnostic")

        sn = self.app.status(runner)["inverter_sn"] if runner else None
        name = f"WattSeek inverter {device[-4:]}" if device.isdigit() else device.replace("_", " ").capitalize()
        dev: dict[str, Any] = {"ids": [uid], "name": name,
                               "mf": "WattSeek (JSD Solar family)", "mdl": "Hybrid inverter", "sw": __version__}
        if sn:
            dev["sn"] = sn
        return {"dev": dev, "o": {"name": "wattwatch", "sw": __version__, "url": URL}, "cmps": cmps}

    async def _announce(self, device: str) -> None:
        if not self.cfg.discovery or not self.client or not self.client.connected:
            return
        self._announced.add(device)
        await self._pub(f"{self.cfg.discovery_prefix}/device/wattwatch_{slug(device)}/config",
                        self.discovery(device), retain=True)
