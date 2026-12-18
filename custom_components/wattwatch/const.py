"""Constants for the wattwatch integration."""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "wattwatch"

CONF_PORT: Final = "port"
CONF_CLOUD_MODE: Final = "cloud_mode"
CONF_CLOUD_HOST: Final = "cloud_host"
CONF_POLL_INTERVAL: Final = "poll_interval"
CONF_ALLOW_FROM: Final = "allow_from"

DEFAULT_PORT: Final = 8883
DEFAULT_CLOUD_MODE: Final = "off"
DEFAULT_CLOUD_HOST: Final = "iot-broker-eur.ifpserver.com"
DEFAULT_POLL_INTERVAL: Final = 30
CLOUD_MODES: Final = ["off", "readonly", "mirror"]
