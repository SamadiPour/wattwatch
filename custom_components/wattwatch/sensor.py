"""Sensors: every register wattwatch reads, the decoded state, faults and alarms, and relay diagnostics."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import WattwatchConfigEntry
from .entity import ReadingEntity, WattwatchEntity, track_devices
from .wattwatch.core.app import App
from .wattwatch.core.device import DeviceRunner
from .wattwatch.protocol import registers

TEXT: tuple[tuple[str, str, bool], ...] = (
    ("inverter_state", "Inverter state", False),
    ("charge_stage", "Charge stage", False),
    ("firmware_version", "Firmware version", True),
    ("protocol_version", "Protocol version", True),
    ("inverter_clock", "Inverter clock", True),
    ("faults", "Faults", False),
    ("alarms", "Alarms", False),
    *((s.key, s.name, True) for s in registers.ENUM_SETTINGS),
)


class RegisterSensor(ReadingEntity, SensorEntity):
    def __init__(self, app: App, runner: DeviceRunner, reg: registers.Reg) -> None:
        super().__init__(app, runner, reg.key, reg.name)
        self._attr_native_unit_of_measurement = reg.unit
        self._attr_device_class = SensorDeviceClass(reg.device_class) if reg.device_class else None
        self._attr_state_class = SensorStateClass(reg.state_class) if reg.state_class else None
        if reg.diagnostic:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self) -> Any:
        return self.reading.get(self.key)


class TextSensor(ReadingEntity, SensorEntity):
    def __init__(self, app: App, runner: DeviceRunner, key: str, name: str, diagnostic: bool) -> None:
        super().__init__(app, runner, key, name)
        if diagnostic:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self) -> Any:
        value = self.reading.get(self.key)
        if isinstance(value, list):
            return (", ".join(value) or "none")[:255]
        return value


class StatusSensor(WattwatchEntity, SensorEntity):
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, app: App, runner: DeviceRunner, key: str, name: str, **attrs: Any) -> None:
        super().__init__(app, runner, key, name)
        for k, v in attrs.items():
            setattr(self, f"_attr_{k}", v)

    @property
    def native_value(self) -> Any:
        st = self.status
        if self.key == "cloud_state":
            return st["cloud"]["state"]
        return st.get(self.key)


def build(app: App, runner: DeviceRunner) -> list[SensorEntity]:
    out: list[SensorEntity] = [RegisterSensor(app, runner, reg) for reg in registers.REGISTERS
                               if not reg.relay]
    out += [TextSensor(app, runner, key, name, diag) for key, name, diag in TEXT]
    out += [
        StatusSensor(app, runner, "cloud_state", "Cloud relay state", icon="mdi:cloud-sync"),
        StatusSensor(app, runner, "reading_age", "Reading age", native_unit_of_measurement="s",
                     device_class=SensorDeviceClass.DURATION, state_class=SensorStateClass.MEASUREMENT),
        StatusSensor(app, runner, "stick_signal", "Wi-Fi signal", native_unit_of_measurement="dBm",
                     device_class=SensorDeviceClass.SIGNAL_STRENGTH, state_class=SensorStateClass.MEASUREMENT),
    ]
    return out


async def async_setup_entry(hass: HomeAssistant, entry: WattwatchConfigEntry, add: AddEntitiesCallback) -> None:
    app = entry.runtime_data
    entry.async_on_unload(track_devices(hass, app, add, lambda runner: build(app, runner)))
