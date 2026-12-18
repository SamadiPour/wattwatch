"""Binary sensors: inverter problem (any fault or alarm), stick connected, cloud relay connected."""

from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import WattwatchConfigEntry
from .entity import ReadingEntity, WattwatchEntity, track_devices
from .wattwatch.core.app import App
from .wattwatch.core.device import DeviceRunner


class ProblemSensor(ReadingEntity, BinarySensorEntity):
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, app: App, runner: DeviceRunner) -> None:
        super().__init__(app, runner, "problem", "Problem")

    @property
    def is_on(self) -> bool | None:
        return self.reading.get("problem")


class ConnectivitySensor(WattwatchEntity, BinarySensorEntity):
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def is_on(self) -> bool:
        st = self.status
        if self.key == "cloud_connected":
            return st["cloud"]["state"] == "connected"
        return bool(st["stick_connected"])


def build(app: App, runner: DeviceRunner) -> list[BinarySensorEntity]:
    return [ProblemSensor(app, runner),
            ConnectivitySensor(app, runner, "stick_connected", "Wi-Fi stick connected"),
            ConnectivitySensor(app, runner, "cloud_connected", "Cloud relay connected")]


async def async_setup_entry(hass: HomeAssistant, entry: WattwatchConfigEntry, add: AddEntitiesCallback) -> None:
    app = entry.runtime_data
    entry.async_on_unload(track_devices(hass, app, add, lambda runner: build(app, runner)))
