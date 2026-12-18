"""Alerts: stick offline, cloud relay down, stale readings, inverter faults and alarms, the read-only guard
blocking something, and (readonly mode) the cloud sending something that was dropped.

Destinations: Telegram, a JSON webhook and ntfy. Each problem alerts once when it starts and once when it
clears.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import urllib.parse
import urllib.request
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..config import Alerts as AlertsConfig
    from .app import App

log = logging.getLogger(__name__)

DROPPED_EVERY = 3600.0  # at most one "cloud message dropped" alert per hour

AT_KEYS = ("inverter_state", "grid_voltage", "grid_power", "load_power", "battery_soc", "battery_voltage",
           "battery_power", "pv_total_power")


def at(reading: dict[str, Any]) -> dict[str, Any]:
    """The inverter's state at the moment of an event, for webhooks and displays."""
    return {k: reading[k] for k in AT_KEYS if reading.get(k) is not None}


def describe_state(reading: dict[str, Any]) -> str:
    """The same in words: 'grid mode · grid 231.5 V, importing 850 W · load 812 W · battery 100 % 53.4 V'."""
    r, parts = reading, []
    if r.get("inverter_state"):
        parts.append(str(r["inverter_state"]).replace("_", " "))
    if r.get("grid_voltage") is not None:
        grid = f"grid {r['grid_voltage']} V"
        if r.get("grid_power"):
            grid += f", {'importing' if r['grid_power'] > 0 else 'exporting'} {abs(r['grid_power'])} W"
        parts.append(grid)
    if r.get("load_power") is not None:
        parts.append(f"load {r['load_power']} W")
    battery = " ".join(x for x in (f"{r['battery_soc']} %" if r.get("battery_soc") is not None else "",
                                   f"{r['battery_voltage']} V" if r.get("battery_voltage") is not None else "") if x)
    if battery:
        if r.get("battery_power"):
            battery += f", {'discharging' if r['battery_power'] > 0 else 'charging'} {abs(r['battery_power'])} W"
        parts.append(f"battery {battery}")
    if r.get("pv_total_power"):
        parts.append(f"PV {r['pv_total_power']} W")
    return " · ".join(parts)


class Notifier:
    def __init__(self, cfg: AlertsConfig) -> None:
        self.cfg = cfg

    @property
    def enabled(self) -> bool:
        return bool((self.cfg.telegram_token and self.cfg.telegram_chat) or self.cfg.webhook or self.cfg.ntfy)

    def _post(self, url: str, data: bytes, content_type: str) -> None:
        req = urllib.request.Request(url, data=data, headers={"Content-Type": content_type}, method="POST")
        with urllib.request.urlopen(req, timeout=15) as r:
            r.read()

    def _send_sync(self, title: str, text: str, data: dict[str, Any]) -> None:
        c = self.cfg
        if c.telegram_token and c.telegram_chat:
            url = f"https://api.telegram.org/bot{c.telegram_token}/sendMessage"
            body = urllib.parse.urlencode({"chat_id": c.telegram_chat, "text": f"{title}\n{text}"}).encode()
            try:
                self._post(url, body, "application/x-www-form-urlencoded")
            except Exception as e:
                log.warning("Telegram alert failed: %s", type(e).__name__)
        if c.webhook:
            try:
                self._post(c.webhook, json.dumps({"title": title, "message": text, **data}).encode(),
                           "application/json")
            except Exception as e:
                log.warning("webhook alert failed: %s", type(e).__name__)
        if c.ntfy:
            try:
                req = urllib.request.Request(c.ntfy, data=text.encode(), headers={"Title": title}, method="POST")
                with urllib.request.urlopen(req, timeout=15) as r:
                    r.read()
            except Exception as e:
                log.warning("ntfy alert failed: %s", type(e).__name__)

    async def send(self, title: str, text: str, **data: Any) -> None:
        log.info("alert: %s: %s", title, text)
        if self.enabled:
            await asyncio.to_thread(self._send_sync, title, text, data)


class AlertEngine:
    def __init__(self, app: App, cfg: AlertsConfig) -> None:
        self.app, self.cfg = app, cfg
        self.notifier = Notifier(cfg)
        self._since: dict[tuple[str, str], float] = {}
        self._alerted: set[tuple[str, str]] = set()
        self._last_dropped: dict[str, float] = {}
        self._problems: dict[tuple[str, str], tuple[str, ...]] = {}

    def start(self) -> None:
        self.app.bus.subscribe("status", self._on_status)
        self.app.bus.subscribe("event", self._on_event)
        self.app.bus.subscribe("reading", self._on_reading)

    def _wanted(self, kind: str) -> bool:
        return kind in self.cfg.on

    async def _condition(self, device: str, kind: str, bad: bool, minutes: float, start: str, end: str) -> None:
        key, now = (device, kind), time.monotonic()
        if bad:
            since = self._since.setdefault(key, now)
            if key not in self._alerted and now - since >= minutes * 60:
                self._alerted.add(key)
                await self.notifier.send(f"wattwatch {device}", start, kind=kind, state="problem")
        else:
            self._since.pop(key, None)
            if key in self._alerted:
                self._alerted.discard(key)
                await self.notifier.send(f"wattwatch {device}", end, kind=kind, state="ok")

    async def _on_status(self, item: tuple[str, dict[str, Any]]) -> None:
        device, st = item
        if self._wanted("stick"):
            await self._condition(device, "stick", not st.get("stick_connected"), self.cfg.stick_offline_minutes,
                                  "the inverter's Wi-Fi stick is not connected to wattwatch",
                                  "the inverter's Wi-Fi stick is connected again")
        if self._wanted("cloud"):
            cloud = st.get("cloud") or {}
            bad = st.get("cloud_mode") != "off" and cloud.get("state") != "connected"
            await self._condition(device, "cloud", bad, self.cfg.cloud_down_minutes,
                                  f"the cloud relay is down ({cloud.get('state')}: {cloud.get('error') or '-'})",
                                  "the cloud relay is connected again")
        if self._wanted("stale"):
            # A reading older than two minutes counts as missing; alert once that has lasted stale_minutes
            # (so a stick that just connected and has not answered yet is not a problem).
            age = st.get("reading_age")
            bad = bool(st.get("stick_connected")) and (age is None or age > 120)
            await self._condition(device, "stale", bad, self.cfg.stale_minutes,
                                  "no fresh reading from the inverter although its stick is connected",
                                  "readings are fresh again")

    async def _on_event(self, item: tuple[str, str, str, dict[str, Any]]) -> None:
        device, kind, message, _data = item
        if kind == "guard" and self._wanted("guard"):
            await self.notifier.send(f"wattwatch {device}", f"read-only guard: {message}", kind=kind)
        elif kind == "cloud" and message.startswith("dropped") and self._wanted("cloud_dropped"):
            now = time.monotonic()
            if now - self._last_dropped.get(device, -DROPPED_EVERY) >= DROPPED_EVERY:
                self._last_dropped[device] = now
                await self.notifier.send(f"wattwatch {device}", message, kind="cloud_dropped")

    async def _on_reading(self, item: tuple[str, dict[str, Any]]) -> None:
        device, reading = item
        for kind in ("fault", "alarm"):
            if not self._wanted(kind) or f"{kind}s" not in reading:
                continue
            current = tuple(reading[f"{kind}s"])
            key = (device, kind)
            before = self._problems.get(key)
            self._problems[key] = current
            if current == (before or ()):
                continue
            if current:
                title = f"Inverter {kind}: {', '.join(current)}"
            elif before:
                title = f"Inverter {kind}s cleared"
            else:
                continue
            state = describe_state(reading)
            self.app.bus.publish("event", (device, kind, title, {"active": list(current), "at": at(reading)}))
            await self.notifier.send(f"wattwatch {device}", f"{title}\n{state}" if state else title,
                                     kind=kind, active=list(current), at=at(reading))
