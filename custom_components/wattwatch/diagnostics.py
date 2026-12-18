"""Diagnostics for wattwatch. Identifiers (stick id, serial numbers, ids handed out by the cloud, hosts and
addresses) are redacted. From packwatch's diagnostics (SamadiPour/packwatch, MIT)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import WattwatchConfigEntry

TO_REDACT = {
    "unique_id", "title", "allow_from", "cloud_host", "host", "stick_id", "inverter_sn", "inverter_serial",
    "inverter_id", "device", "ssid", "deviceIdentifier", "token", "username", "password",
}


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: WattwatchConfigEntry) -> dict[str, Any]:
    app = entry.runtime_data
    return async_redact_data({
        "entry": {"title": entry.title, "unique_id": entry.unique_id, "data": dict(entry.data),
                  "options": dict(entry.options)},
        "devices": [
            {"status": app.status(runner), "reading": runner.reading, "link": runner.link.describe(),
             "polls": {"ok": runner.polls_ok, "failed": runner.polls_failed}}
            for runner in app.runners.values()
        ],
    }, TO_REDACT)
