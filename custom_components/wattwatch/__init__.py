"""wattwatch: local, read-only monitoring of WattSeek (JSD Solar family) inverters for Home Assistant.

Runs wattwatch's built-in stick server inside Home Assistant: point the inverter's Wi-Fi stick at this
host (see the docs) and its readings appear as entities. The vendor cloud can be cut off, kept read-only
or mirrored. Nothing in this integration can change an inverter setting.
"""

from __future__ import annotations

from pathlib import Path

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady

from .const import (
    CONF_ALLOW_FROM,
    CONF_CLOUD_HOST,
    CONF_CLOUD_MODE,
    CONF_POLL_INTERVAL,
    CONF_PORT,
    DEFAULT_CLOUD_HOST,
    DEFAULT_CLOUD_MODE,
    DEFAULT_POLL_INTERVAL,
    DEFAULT_PORT,
    DOMAIN,
)
from .tls import ensure_cert
from .wattwatch import config as ww_config
from .wattwatch.core.app import App

PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR, Platform.SELECT, Platform.SENSOR]

WattwatchConfigEntry = ConfigEntry[App]


def _setting(entry: ConfigEntry, key: str, default):
    return entry.options.get(key, entry.data.get(key, default))


def build_config(hass: HomeAssistant, entry: ConfigEntry, certfile: str, keyfile: str) -> ww_config.Config:
    allow = [a.strip() for a in str(_setting(entry, CONF_ALLOW_FROM, "")).split(",") if a.strip()]
    cfg = ww_config.Config(data_dir=hass.config.path(DOMAIN, entry.entry_id))
    cfg.server = ww_config.Server(listen=f"0.0.0.0:{entry.data.get(CONF_PORT, DEFAULT_PORT)}", tls=True,
                                  certfile=certfile, keyfile=keyfile, allow_from=allow)
    cfg.cloud = ww_config.Cloud(mode=entry.data.get(CONF_CLOUD_MODE, DEFAULT_CLOUD_MODE),
                                host=entry.data.get(CONF_CLOUD_HOST, DEFAULT_CLOUD_HOST))
    cfg.poll = ww_config.Poll(interval=float(_setting(entry, CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)))
    cfg.alerts = ww_config.Alerts(on=[])  # Home Assistant's own automations do the alerting
    cfg.storage = ww_config.Storage(enabled=False)  # Home Assistant's recorder keeps the history
    cfg.web = ww_config.Web(enabled=False)  # Home Assistant is the dashboard
    return cfg


async def async_setup_entry(hass: HomeAssistant, entry: WattwatchConfigEntry) -> bool:
    """Start the stick server; entities appear when a stick connects."""
    certfile, keyfile = await hass.async_add_executor_job(ensure_cert, Path(hass.config.path(DOMAIN, "tls")))
    app = App(build_config(hass, entry, certfile, keyfile))
    try:
        await app.start()
    except OSError as err:
        await app.stop()
        raise ConfigEntryNotReady(f"cannot listen on port {entry.data.get(CONF_PORT)}: {err}") from err
    entry.runtime_data = app
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_options_updated))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: WattwatchConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.stop()
    return unloaded


async def _options_updated(hass: HomeAssistant, entry: WattwatchConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
