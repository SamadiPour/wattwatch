"""Set up the integration, connect a fake stick over TLS, and check the entities."""

from __future__ import annotations

import socket

from fakes import STICK_ID, FakeStick, RegisterBank, wait_for
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.wattwatch.const import (
    CONF_ALLOW_FROM,
    CONF_CLOUD_HOST,
    CONF_CLOUD_MODE,
    CONF_POLL_INTERVAL,
    CONF_PORT,
    DOMAIN,
)

BANK = {0x0042: 3, 0x0046: 0, 0x0047: 0, 0x0048: 0, 0x0049: 0, 0x0050: 2315, 0x0053: (-850) & 0xFFFF, 0x0084: 97}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def entity_id(hass: HomeAssistant, platform: str, key: str) -> str:
    eid = er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{STICK_ID}_{key}")
    assert eid, f"no {platform} for {key}"
    return eid


async def test_config_flow_creates_entry(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] is FlowResultType.FORM
    port = free_port()
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {
        CONF_PORT: port, CONF_CLOUD_MODE: "off", CONF_POLL_INTERVAL: 30, CONF_ALLOW_FROM: "",
        CONF_CLOUD_HOST: "iot-broker-eur.ifpserver.com"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_PORT] == port
    await hass.async_block_till_done()


async def test_stick_becomes_a_device_with_entities(hass: HomeAssistant) -> None:
    port = free_port()
    entry = MockConfigEntry(domain=DOMAIN, unique_id=f"port_{port}", data={
        CONF_PORT: port, CONF_CLOUD_MODE: "off", CONF_POLL_INTERVAL: 0, CONF_ALLOW_FROM: ""})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    dev = FakeStick(port, RegisterBank(BANK))
    await dev.start()
    try:
        await dev.upload([(0x0042, 0x08), (0x0050, 0x04), (0x0084, 0x01)])
        await wait_for(lambda: er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{STICK_ID}_grid_voltage"))
        await hass.async_block_till_done()
        await wait_for(lambda: hass.states.get(entity_id(hass, "sensor", "grid_voltage")).state == "231.5")
        assert hass.states.get(entity_id(hass, "sensor", "grid_power")).state == "850"
        assert hass.states.get(entity_id(hass, "sensor", "battery_soc")).state == "97"
        assert hass.states.get(entity_id(hass, "sensor", "inverter_state")).state == "grid_mode"
        assert hass.states.get(entity_id(hass, "binary_sensor", "problem")).state == STATE_OFF
        assert hass.states.get(entity_id(hass, "binary_sensor", "stick_connected")).state == STATE_ON
        select = entity_id(hass, "select", "cloud_mode")
        assert hass.states.get(select).state == "off"

        # Nothing that could write to the inverter exists: only sensors, binary sensors and the relay mode.
        platforms = {e.domain for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)}
        assert platforms == {"sensor", "binary_sensor", "select"}

        await hass.services.async_call("select", "select_option", {"entity_id": select, "option": "readonly"},
                                       blocking=True)
        assert entry.runtime_data.links[STICK_ID].cloud_mode == "readonly"
    finally:
        await dev.close()
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
