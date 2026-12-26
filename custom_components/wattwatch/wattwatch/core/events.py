"""Events: what changed, worded for people, with the inverter's state at that moment.

The detector watches readings and status and publishes on the bus's `event` topic, as
(device_id, kind, message, data). `data["severity"]` is info, warning or critical; `data["at"]` holds the
main values at the moment of the event. Kinds:

  grid      the grid went away or came back (data: outage_s when it comes back)
  state     the inverter's state changed (grid mode, battery mode, fault, ...)
  charge    the charge stage changed
  fault     faults appeared or cleared (data: active)
  alarm     alarms appeared or cleared (data: active)
  settings  the inverter's settings changed, e.g. from the vendor app (data: changes, old, new)
  link      the stick (or the Bluetooth connection to it) connected or went away; a Bluetooth relay came or went, or
            lost the inverter
  cloud     the cloud relay came up or went down; also the relay's own notes (a dropped cloud message, ...)
  guard     the read-only guard blocked a message wattwatch was about to send (always critical)
  app       wattwatch started
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from ..protocol import registers
from .alerts import at

if TYPE_CHECKING:
    from .app import App

GRID_LOST_VOLTS = 90.0   # below: the grid is gone
GRID_BACK_VOLTS = 150.0  # above: it is back (the gap keeps a sagging grid from flapping)


def words(code: str | None) -> str:
    return str(code or "unknown").replace("_", " ")


def duration(seconds: float) -> str:
    if seconds < 60:
        return f"{round(seconds)} s"
    m = round(seconds / 60)
    if m < 60:
        return f"{m} min"
    return f"{m // 60} h {m % 60} min" if m % 60 else f"{m // 60} h"


def default_severity(kind: str, message: str) -> str:
    """Severity for events that do not carry one (the relay's own notes)."""
    if kind == "guard":
        return "critical"
    if kind == "cloud" and (message.startswith("dropped") or "did not answer" in message):
        return "warning"
    return "info"


def settings_of(reading: dict[str, Any]) -> dict[str, Any] | None:
    """The inverter's settings in a reading (the named ones, then every other register of the settings block
    as "0x41..": raw value), or None until the named ones have all been read."""
    s = {k: reading.get(k) for k in registers.SETTING_KEYS}
    if any(v is None for v in s.values()):
        return None
    return {**s, **(reading.get("settings_raw") or {})}


def settings_diff(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    out = []
    for k, v in new.items():
        if k not in old and k.startswith("0x"):
            continue  # a register read for the first time is not a change
        if old.get(k) != v:
            reg = registers.BY_KEY.get(k)
            name = next((s.name for s in registers.ENUM_SETTINGS if s.key == k),
                        reg.name if reg else f"Register {k}" if k.startswith("0x") else k)
            unit = f" {reg.unit}" if reg and reg.unit else ""
            out.append(f"{name.removesuffix(' (setting)')}: {old.get(k)}{unit} → {v}{unit}")
    return out


class ChangeDetector:
    def __init__(self, app: App) -> None:
        self.app = app
        self._last: dict[str, dict[str, Any]] = {}       # device -> last reading's watched values
        self._grid_off: dict[str, float | None] = {}     # device -> since when the grid is gone (None: present)
        self._stick: dict[str, bool] = {}
        self._relay: dict[str, tuple[bool, bool]] = {}   # device -> (relay online, inverter's Bluetooth linked)
        self._cloud: dict[str, bool | None] = {}

    def start(self) -> None:
        self.app.bus.subscribe("reading", self.on_reading)
        self.app.bus.subscribe("status", self.on_status)

    def _emit(self, device: str, kind: str, message: str, severity: str, **data: Any) -> None:
        self.app.bus.publish("event", (device, kind, message, {"severity": severity, **data}))

    def on_reading(self, item: tuple[str, dict[str, Any]]) -> None:
        device, r = item
        last = self._last.setdefault(device, {})
        now_at = at(r)
        self._grid(device, r, now_at)

        state = r.get("inverter_state")
        if state is not None and last.get("state") not in (None, state):
            sev = "critical" if state == "fault" else "info"
            self._emit(device, "state", f"Inverter state: {words(last['state'])} → {words(state)}", sev,
                       old=last["state"], new=state, at=now_at)
        if state is not None:
            last["state"] = state

        stage = r.get("charge_stage")
        if stage is not None and last.get("stage") not in (None, stage):
            self._emit(device, "charge", f"Charge stage: {words(last['stage'])} → {words(stage)}", "info",
                       old=last["stage"], new=stage, at=now_at)
        if stage is not None:
            last["stage"] = stage

        for kind in ("fault", "alarm"):
            if f"{kind}s" not in r:
                continue
            current = tuple(r[f"{kind}s"])
            before = last.get(kind)
            last[kind] = current
            if current == (before or ()):
                continue
            if current:
                sev = "critical" if kind == "fault" else "warning"
                self._emit(device, kind, f"Inverter {kind}: {', '.join(current)}", sev, active=list(current),
                           at=now_at)
            elif before:
                self._emit(device, kind, f"Inverter {kind}s cleared", "info", active=[], cleared=list(before),
                           at=now_at)

        settings = settings_of(r)
        if settings is not None:
            old = last.get("settings")
            last["settings"] = settings
            changes = settings_diff(old, settings) if old is not None and old != settings else []
            if changes:  # a register read for the first time is no change, so no event either
                self._emit(device, "settings", "Inverter settings changed: " + "; ".join(changes), "warning",
                           changes=changes, old=old, new=settings, at=now_at)

    def _grid(self, device: str, r: dict[str, Any], now_at: dict[str, Any]) -> None:
        v = r.get("grid_voltage")
        if v is None:
            return
        known = device in self._grid_off
        since = self._grid_off.get(device)
        if since is None and v < GRID_LOST_VOLTS:
            self._grid_off[device] = r.get("ts") or time.time()
            if known:
                self._emit(device, "grid", "Grid lost: running on battery", "warning", at=now_at)
        elif since is not None and v >= GRID_BACK_VOLTS:
            self._grid_off[device] = None
            gone = (r.get("ts") or time.time()) - since
            self._emit(device, "grid", f"Grid back after {duration(gone)}", "info", outage_s=round(gone),
                       at=now_at)
        elif not known:
            self._grid_off[device] = None if v >= GRID_LOST_VOLTS else (r.get("ts") or time.time())

    def on_status(self, item: tuple[str, dict[str, Any]]) -> None:
        device, st = item
        if st.get("relay"):
            self._relay_changed(device, st["relay"])
        connected = bool(st.get("stick_connected"))
        before = self._stick.get(device)
        self._stick[device] = connected
        if before is not None and before != connected:
            what = "Bluetooth" if st.get("transport") == "ble" else "Stick"
            if connected:
                self._emit(device, "link", f"{what} connected", "info")
            else:
                self._emit(device, "link", f"{what} disconnected", "warning")
            self._cloud[device] = None  # the relay restarts with the stick; its first state is not news
        if not connected or st.get("cloud_mode") == "off":
            self._cloud[device] = None
            return
        cloud = st.get("cloud") or {}
        up = cloud.get("state") == "connected"
        was = self._cloud.get(device)
        self._cloud[device] = up
        if was is True and not up:
            self._emit(device, "cloud", f"Cloud relay down ({cloud.get('state')}"
                                        f"{': ' + cloud['error'] if cloud.get('error') else ''})", "warning")
        elif was is False and up:
            self._emit(device, "cloud", "Cloud relay connected", "info")

    def _relay_changed(self, device: str, relay: dict[str, Any]) -> None:
        if relay.get("id") is None:  # has not posted since wattwatch started
            return
        new = bool(relay.get("online")), bool(relay.get("inverter"))
        old = self._relay.get(device)
        self._relay[device] = new
        if old is None or old == new:
            return
        if old[0] != new[0]:
            if new[0]:
                self._emit(device, "link", "Bluetooth relay back", "info")
            else:
                self._emit(device, "link", "Bluetooth relay not reporting", "warning")
        elif new[1]:
            self._emit(device, "link", "Bluetooth relay linked to the inverter", "info")
        else:
            self._emit(device, "link", "Bluetooth relay lost the inverter", "warning")
