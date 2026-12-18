"""Config flow: the port the stick connects to, the cloud relay mode and the poll interval."""

from __future__ import annotations

import socket
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    CLOUD_MODES,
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


def port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("0.0.0.0", port))
        except OSError:
            return False
    return True


def _interval() -> vol.All:
    return vol.All(vol.Coerce(int), vol.Range(min=0, max=3600))


class WattwatchConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            port = int(user_input[CONF_PORT])
            await self.async_set_unique_id(f"port_{port}")
            self._abort_if_unique_id_configured()
            if not await self.hass.async_add_executor_job(port_free, port):
                errors[CONF_PORT] = "port_in_use"
            else:
                return self.async_create_entry(title=f"wattwatch (port {port})", data={
                    CONF_PORT: port,
                    CONF_CLOUD_MODE: user_input[CONF_CLOUD_MODE],
                    CONF_CLOUD_HOST: user_input[CONF_CLOUD_HOST].strip() or DEFAULT_CLOUD_HOST,
                    CONF_POLL_INTERVAL: user_input[CONF_POLL_INTERVAL],
                    CONF_ALLOW_FROM: user_input.get(CONF_ALLOW_FROM, "").strip(),
                })
        schema = vol.Schema({
            vol.Required(CONF_PORT, default=DEFAULT_PORT): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
            vol.Required(CONF_CLOUD_MODE, default=DEFAULT_CLOUD_MODE): selector.SelectSelector(
                selector.SelectSelectorConfig(options=CLOUD_MODES, translation_key=CONF_CLOUD_MODE,
                                              mode=selector.SelectSelectorMode.LIST)),
            vol.Required(CONF_POLL_INTERVAL, default=DEFAULT_POLL_INTERVAL): _interval(),
            vol.Optional(CONF_ALLOW_FROM, default=""): str,
            vol.Required(CONF_CLOUD_HOST, default=DEFAULT_CLOUD_HOST): str,
        })
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return WattwatchOptionsFlow()


class WattwatchOptionsFlow(OptionsFlow):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        current = {**self.config_entry.data, **self.config_entry.options}
        schema = vol.Schema({
            vol.Required(CONF_POLL_INTERVAL, default=current.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)):
                _interval(),
            vol.Optional(CONF_ALLOW_FROM, default=current.get(CONF_ALLOW_FROM, "")): str,
        })
        return self.async_show_form(step_id="init", data_schema=schema)
