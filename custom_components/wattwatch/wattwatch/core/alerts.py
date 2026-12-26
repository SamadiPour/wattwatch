"""Alerts: stick offline, cloud relay down, stale readings, inverter faults and alarms, the read-only guard
blocking something, (readonly mode) the cloud sending something that was dropped, and rules: expressions
over the reading that fire after holding for a while (built-in ones plus [[alerts.rules]]; the rule engine
and expression language come from packwatch, SamadiPour/packwatch, MIT).

Destinations: Telegram, a JSON webhook and ntfy. Each problem alerts once when it starts and once when it
clears; a rule can also repeat while it holds.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ..config import Rule as RuleConfig
from .expr import Expression

if TYPE_CHECKING:
    from ..config import Alerts as AlertsConfig
    from .app import App

log = logging.getLogger(__name__)

# Built-in rules (alerts.builtin_rules); [[alerts.rules]] add to them.
BUILTIN: tuple[RuleConfig, ...] = (
    RuleConfig("Battery low", "battery_soc < 20", "2m", "warning", "1h"),
    RuleConfig("Battery almost empty", "battery_soc < 10", "1m", "critical", "30m"),
    RuleConfig("Inverter overloaded", "load_percentage > 90", "1m", "warning", "1h"),
    RuleConfig("Inverter hot", "inverter_temperature > 75", "2m", "warning", "1h"),
)


def parse_duration(text: str | float | int) -> float:
    if isinstance(text, int | float):
        return float(text)
    total = 0.0
    for num, unit in re.findall(r"(\d+(?:\.\d+)?)\s*([smhd]?)", text.strip()):
        total += float(num) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
    return total


@dataclass
class RuleState:
    since: float | None = None
    active: bool = False
    last_sent: float = 0.0


@dataclass
class Rule:
    cfg: RuleConfig
    expr: Expression
    for_s: float
    repeat_s: float
    state: dict[str, RuleState] = field(default_factory=dict)


def rule_details(rule: Rule, reading: dict[str, Any]) -> str:
    """What made a rule fire, in words: the values it looked at."""
    parts = []
    for name in sorted(rule.expr.names):
        v = reading.get(name)
        if isinstance(v, list):
            if v:
                parts.append(", ".join(map(str, v)))
        elif v is not None:
            parts.append(f"{name} {v:g}" if isinstance(v, float) else f"{name} {v}")
    return "; ".join(parts) or rule.cfg.when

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
        configs = [*(BUILTIN if cfg.builtin_rules else ()), *(r for r in cfg.rules if r.enabled)]
        self.rules = [Rule(r, Expression(r.when), parse_duration(r.for_), parse_duration(r.repeat)) for r in configs]

    def start(self) -> None:
        self.app.bus.subscribe("status", self._on_status)
        self.app.bus.subscribe("event", self._on_event)
        self.app.bus.subscribe("reading", self._on_reading)

    def describe(self) -> list[dict[str, Any]]:
        return [{"name": r.cfg.name, "when": r.cfg.when, "for": r.cfg.for_, "repeat": r.cfg.repeat,
                 "severity": r.cfg.severity, "builtin": r.cfg in BUILTIN,
                 "active": [d for d, s in r.state.items() if s.active]} for r in self.rules]

    async def _on_reading(self, item: tuple[str, dict[str, Any]]) -> None:
        device, reading = item
        now = reading["ts"] if reading.get("ts") is not None else time.time()
        for r in self.rules:
            if r.cfg.devices and device not in r.cfg.devices:
                continue
            st = r.state.setdefault(device, RuleState())
            try:
                true = r.expr.evaluate(reading.get)
            except Exception:
                log.exception("rule %s failed", r.cfg.name)
                continue
            state = None
            if true:
                st.since = now if st.since is None else st.since
                if not st.active and now - st.since >= r.for_s:
                    st.active, st.last_sent, state = True, now, "firing"
                elif st.active and r.repeat_s and now - st.last_sent >= r.repeat_s:
                    st.last_sent, state = now, "repeat"
            else:
                st.since = None
                if st.active:
                    st.active, state = False, "resolved"
            if state is None:
                continue
            what = rule_details(r, reading)
            message = (f"{r.cfg.name}: resolved" if state == "resolved"
                       else f"{r.cfg.name}{' (still)' if state == 'repeat' else ''}: {what}")
            severity = "info" if state == "resolved" else r.cfg.severity
            self.app.bus.publish("event", (device, "alert", message, {"severity": severity, "rule": r.cfg.name,
                                                                     "state": state, "at": at(reading)}))
            if self._wanted("rules"):
                await self.notifier.send(f"wattwatch {device}", message, kind="rule", rule=r.cfg.name, state=state,
                                         at=at(reading))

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
        if self._wanted("stick") and st.get("stick_known", True):
            down, up = ("the inverter's Wi-Fi stick is not connected to wattwatch",
                        "the inverter's Wi-Fi stick is connected again")
            if st.get("transport") == "ble":
                down = "no Bluetooth connection to the inverter" + (f" ({st['link_error']})" if st.get("link_error")
                                                                    else "")
                up = "Bluetooth is connected to the inverter again"
            await self._condition(device, "stick", not st.get("stick_connected"), self.cfg.stick_offline_minutes,
                                  down, up)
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
            bad = bool(st.get("connected")) and (age is None or age > 120)
            await self._condition(device, "stale", bad, self.cfg.stale_minutes,
                                  "no fresh reading from the inverter although it is connected",
                                  "readings are fresh again")
        if self._wanted("relay") and (relay := st.get("relay")):
            what = "has lost the inverter's Bluetooth" if relay.get("online") else "is not reporting"
            await self._condition(device, "relay", not relay.get("inverter"), self.cfg.relay_offline_minutes,
                                  f"the Bluetooth relay {what}", "the Bluetooth relay is reading the inverter again")

    async def _on_event(self, item: tuple[str, str, str, dict[str, Any]]) -> None:
        device, kind, message, data = item
        if kind in ("fault", "alarm") and self._wanted(kind):
            # From the change detector (core/events.py): once when faults or alarms appear or change, once when
            # they clear, with the inverter's state at that moment.
            state = describe_state(data.get("at") or {})
            await self.notifier.send(f"wattwatch {device}", f"{message}\n{state}" if state else message,
                                     kind=kind, active=data.get("active", []), at=data.get("at", {}))
        elif kind == "guard" and self._wanted("guard"):
            await self.notifier.send(f"wattwatch {device}", f"read-only guard: {message}", kind=kind)
        elif kind == "cloud" and message.startswith("dropped") and self._wanted("cloud_dropped"):
            now = time.monotonic()
            if now - self._last_dropped.get(device, -DROPPED_EVERY) >= DROPPED_EVERY:
                self._last_dropped[device] = now
                await self.notifier.send(f"wattwatch {device}", message, kind="cloud_dropped")
