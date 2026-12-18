"""The cloud relay mode, switchable at runtime: off (local only), readonly or mirror.

This changes only what wattwatch passes between the stick and the vendor cloud, never the inverter."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import WattwatchConfigEntry
from .const import CLOUD_MODES
from .entity import WattwatchEntity, track_devices
from .wattwatch.core.app import App
from .wattwatch.core.device import DeviceRunner


class CloudModeSelect(WattwatchEntity, SelectEntity):
    _attr_entity_category = EntityCategory.CONFIG
    _attr_options = CLOUD_MODES
    _attr_icon = "mdi:cloud-lock"

    def __init__(self, app: App, runner: DeviceRunner) -> None:
        super().__init__(app, runner, "cloud_mode", "Cloud relay mode")

    @property
    def current_option(self) -> str:
        return str(self.runner.link.cloud_mode)

    async def async_select_option(self, option: str) -> None:
        self.app.set_cloud_mode(self.runner.id, option)
        self.async_write_ha_state()


async def async_setup_entry(hass: HomeAssistant, entry: WattwatchConfigEntry, add: AddEntitiesCallback) -> None:
    app = entry.runtime_data
    entry.async_on_unload(track_devices(hass, app, add, lambda runner: [CloudModeSelect(app, runner)]))
