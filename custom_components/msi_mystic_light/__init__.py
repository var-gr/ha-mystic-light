"""The MSI Mystic Light integration for Home Assistant."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ACCESS_TOKEN, CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import MysticLightApiClient, MysticLightApiError
from .const import (
    ATTR_BRIGHTNESS_PCT,
    ATTR_DEVICE_ID,
    ATTR_LED_INDEX,
    ATTR_RGB_COLOR,
    ATTR_SPEED,
    ATTR_STATE,
    ATTR_STYLE,
    CONF_SCAN_INTERVAL,
    DEFAULT_PORT,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    PLATFORMS,
    SERVICE_SET_ALL_COLOR,
    SERVICE_SET_STYLE,
)
from .coordinator import MysticLightCoordinator

_LOGGER = logging.getLogger(__name__)

type MysticLightConfigEntry = ConfigEntry[MysticLightCoordinator]

SERVICE_SET_ALL_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_DEVICE_ID): cv.string,
        vol.Optional(ATTR_STATE): vol.In(["on", "off"]),
        vol.Optional(ATTR_RGB_COLOR): vol.All(
            vol.ExactSequence((vol.All(vol.Coerce(int), vol.Range(min=0, max=255)),) * 3)
        ),
        vol.Optional(ATTR_STYLE): cv.string,
        vol.Optional(ATTR_BRIGHTNESS_PCT): vol.All(
            vol.Coerce(float), vol.Range(min=0.0, max=100.0)
        ),
        vol.Optional(ATTR_SPEED): vol.All(vol.Coerce(int), vol.Range(min=0, max=255)),
    }
)

SERVICE_SET_STYLE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_STYLE): cv.string,
        vol.Optional(ATTR_DEVICE_ID): cv.string,
        vol.Optional(ATTR_LED_INDEX): vol.All(vol.Coerce(int), vol.Range(min=0)),
        vol.Optional(ATTR_SPEED): vol.All(vol.Coerce(int), vol.Range(min=0, max=255)),
    }
)


def _loaded_coordinators(hass: HomeAssistant) -> list[MysticLightCoordinator]:
    coordinators: list[MysticLightCoordinator] = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        runtime = getattr(entry, "runtime_data", None)
        if isinstance(runtime, MysticLightCoordinator):
            coordinators.append(runtime)
    return coordinators


def _async_register_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, SERVICE_SET_ALL_COLOR):
        return

    async def handle_set_all_color(call: ServiceCall) -> None:
        coordinators = _loaded_coordinators(hass)
        if not coordinators:
            raise HomeAssistantError("No MSI Mystic Light bridges are configured.")
        device_id = call.data.get(ATTR_DEVICE_ID)
        rgb = call.data.get(ATTR_RGB_COLOR)
        style = call.data.get(ATTR_STYLE)
        brightness_pct = call.data.get(ATTR_BRIGHTNESS_PCT)
        speed = call.data.get(ATTR_SPEED)
        state = call.data.get(ATTR_STATE)

        for coordinator in coordinators:
            if device_id and coordinator.get_device(device_id) is None:
                continue
            try:
                updated_state = await coordinator.client.async_set_all(
                    device_id=device_id,
                    state=state,
                    rgb=rgb,
                    style=style,
                    brightness_pct=brightness_pct,
                    speed=speed,
                )
                coordinator.async_set_updated_data(updated_state)
            except MysticLightApiError as err:
                raise HomeAssistantError(str(err)) from err

    async def handle_set_style(call: ServiceCall) -> None:
        coordinators = _loaded_coordinators(hass)
        if not coordinators:
            raise HomeAssistantError("No MSI Mystic Light bridges are configured.")
        device_id = call.data.get(ATTR_DEVICE_ID)
        led_index = call.data.get(ATTR_LED_INDEX)
        style = call.data[ATTR_STYLE]
        speed = call.data.get(ATTR_SPEED)

        for coordinator in coordinators:
            if device_id and coordinator.get_device(device_id) is None:
                continue
            try:
                if device_id is not None and led_index is not None:
                    resp = await coordinator.client.async_set_led(
                        device_id,
                        led_index,
                        style=style,
                        speed=speed,
                    )
                    if "led" in resp:
                        coordinator.update_cached_led(device_id, resp["led"])
                    else:
                        await coordinator.async_request_refresh()
                else:
                    updated_state = await coordinator.client.async_set_all(
                        device_id=device_id,
                        style=style,
                        speed=speed,
                    )
                    coordinator.async_set_updated_data(updated_state)
            except MysticLightApiError as err:
                raise HomeAssistantError(str(err)) from err

    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_ALL_COLOR,
        handle_set_all_color,
        schema=SERVICE_SET_ALL_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_STYLE,
        handle_set_style,
        schema=SERVICE_SET_STYLE_SCHEMA,
    )


async def async_setup_entry(hass: HomeAssistant, entry: MysticLightConfigEntry) -> bool:
    """Set up MSI Mystic Light from a config entry."""
    session = async_get_clientsession(hass)
    client = MysticLightApiClient(
        session=session,
        host=entry.data[CONF_HOST],
        port=entry.data.get(CONF_PORT, DEFAULT_PORT),
        token=entry.data.get(CONF_ACCESS_TOKEN),
    )
    scan_interval = int(
        entry.options.get(
            CONF_SCAN_INTERVAL,
            entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
        )
    )

    coordinator = MysticLightCoordinator(hass, entry, client, scan_interval)
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    _async_register_services(hass)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_update_listener(hass: HomeAssistant, entry: MysticLightConfigEntry) -> None:
    """Reload integration when options are updated."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: MysticLightConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        remaining = [
            e
            for e in hass.config_entries.async_entries(DOMAIN)
            if e.entry_id != entry.entry_id and getattr(e, "runtime_data", None) is not None
        ]
        if not remaining:
            hass.services.async_remove(DOMAIN, SERVICE_SET_ALL_COLOR)
            hass.services.async_remove(DOMAIN, SERVICE_SET_STYLE)
    return unload_ok
