"""Prometheus text exposition of the latest readings and health counters."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..protocol import registers

if TYPE_CHECKING:
    from ..core.app import App

_NUMERIC = {r.key: r for r in registers.REGISTERS}


def _label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def render(app: App) -> str:
    lines: list[str] = []
    seen: set[str] = set()

    def metric(name: str, help_: str, kind: str, device: str, value: float | int | bool | None) -> None:
        if value is None:
            return
        if name not in seen:
            seen.add(name)
            lines.append(f"# HELP {name} {help_}")
            lines.append(f"# TYPE {name} {kind}")
        lines.append(f'{name}{{device="{_label(device)}"}} {float(value)}')

    for runner in app.runners.values():
        dev = runner.id
        reading = runner.reading or {}
        for key, reg in _NUMERIC.items():
            unit = f" ({reg.unit})" if reg.unit else ""
            kind = "counter" if reg.state_class == "total_increasing" else "gauge"
            metric(f"wattwatch_{key}", f"{reg.name}{unit}", kind, dev, reading.get(key))
        metric("wattwatch_problem", "1 while the inverter reports a fault or alarm", "gauge", dev,
               reading.get("problem"))
        metric("wattwatch_inverter_state_code", "Inverter state machine code", "gauge", dev,
               reading.get("inverter_state_code"))
        st = app.status(runner)
        metric("wattwatch_stick_connected", "1 while the stick is connected (over Wi-Fi or Bluetooth)", "gauge", dev,
               st["stick_connected"])
        metric("wattwatch_cloud_connected", "1 while the cloud relay is connected", "gauge", dev,
               (st["cloud"] or {}).get("state") == "connected" if st["transport"] == "wifi" else None)
        metric("wattwatch_reading_age_seconds", "Seconds since the last reading", "gauge", dev, st["reading_age"])
        if (relay := st["relay"]) is not None:
            metric("wattwatch_relay_online", "1 while the Bluetooth relay reports", "gauge", dev, relay["online"])
            metric("wattwatch_relay_inverter_linked", "1 while the relay is linked to the inverter's Bluetooth",
                   "gauge", dev, relay["inverter"])
            for key, what in (("ble_rssi", "Bluetooth signal of the inverter at the relay (dBm)"),
                              ("wifi_rssi", "Wi-Fi signal at the relay (dBm)"),
                              ("queued", "Readings waiting in the relay's flash")):
                metric(f"wattwatch_relay_{key}", what, "gauge", dev, relay.get(key))
            for key, what in (("readings", "Readings received from the relay"),
                              ("late", "Readings the relay had to hold before it could deliver them"),
                              ("lost", "Readings the relay dropped because its queue was full"),
                              ("missed", "Register reads the inverter did not answer")):
                metric(f"wattwatch_relay_{key}_total", what, "counter", dev, relay.get(key))
        metric("wattwatch_stick_signal_dbm", "Wi-Fi signal the stick reports, or its Bluetooth signal",
               "gauge", dev, st["stick_signal"])
        for key in ("polls_ok", "polls_failed", "to_cloud", "from_cloud", "dropped", "kept_local", "local_replies"):
            metric(f"wattwatch_{key}_total", key.replace("_", " "), "counter", dev, st.get(key))
    return "\n".join(lines) + "\n"
