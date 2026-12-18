"""Base entity: one Home Assistant device per inverter (per Wi-Fi stick); push updates from wattwatch's bus."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .wattwatch import __version__
from .wattwatch.core.app import App
from .wattwatch.core.device import DeviceRunner


class WattwatchEntity(Entity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, app: App, runner: DeviceRunner, key: str, name: str) -> None:
        self.app, self.runner, self.key = app, runner, key
        self._attr_name = name
        self._attr_unique_id = f"{runner.link.stick_id}_{key}"
        name = f"Inverter {runner.id[-4:]}" if runner.id == runner.link.stick_id else runner.id
        info = DeviceInfo(identifiers={(DOMAIN, runner.link.stick_id)}, name=name,
                          manufacturer="WattSeek (JSD Solar family)", model="Hybrid inverter",
                          sw_version=f"wattwatch {__version__}")
        if runner.link.inverter_sn:
            info["serial_number"] = runner.link.inverter_sn
        self._attr_device_info = info
        self._unsubs: list[Callable[[], None]] = []

    @property
    def status(self) -> dict[str, Any]:
        return self.app.status(self.runner)

    @property
    def reading(self) -> dict[str, Any]:
        return self.runner.reading or {}

    async def async_added_to_hass(self) -> None:
        self._unsubs.append(self.app.bus.subscribe("reading", self._on_bus))
        self._unsubs.append(self.app.bus.subscribe("status", self._on_bus))

    async def async_will_remove_from_hass(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()

    @callback
    def _on_bus(self, item: tuple) -> None:
        if item[0] == self.runner.id and self.hass is not None:
            self.async_write_ha_state()


class ReadingEntity(WattwatchEntity):
    """Available while the stick is connected and a reading is fresh."""

    @property
    def available(self) -> bool:
        age = self.runner.reading_age
        return bool(self.runner.reading) and self.runner.link.attached and age is not None and \
            age <= max(3 * self.app.cfg.poll.interval, 900)


def track_devices(hass: HomeAssistant, app: App, add: AddEntitiesCallback,
                  build: Callable[[DeviceRunner], list[Entity]]) -> Callable[[], None]:
    """Add entities for every inverter now known and for each one that connects later."""
    known: set[str] = set()

    @callback
    def check(_item: object = None) -> None:
        new = [r for r in app.runners.values() if r.id not in known]
        for runner in new:
            known.add(runner.id)
            add(build(runner))

    check()
    unsub_status = app.bus.subscribe("status", check)
    unsub_reading = app.bus.subscribe("reading", check)

    def unsubscribe() -> None:
        unsub_status()
        unsub_reading()

    return unsubscribe
