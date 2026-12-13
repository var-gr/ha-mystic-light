"""Number platform for controlling MSI Mystic Light animation speed."""

from __future__ import annotations

from typing import Any

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import MysticLightConfigEntry
from .api import MysticLightApiError
from .coordinator import MysticLightCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MysticLightConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up effect speed number entities for LED zones supporting speed."""
    coordinator = entry.runtime_data
    entities: list[MysticLightSpeedNumber] = []
    for device in coordinator.devices:
        device_id = str(device["id"])
        for led in device.get("leds", []):
            if int(led.get("max_speed") or 0) > 0:
                entities.append(
                    MysticLightSpeedNumber(
                        coordinator=coordinator,
                        device_id=device_id,
                        led_index=int(led["index"]),
                    )
                )
    async_add_entities(entities)


class MysticLightSpeedNumber(CoordinatorEntity[MysticLightCoordinator], NumberEntity):
    """Number entity adjusting an LED zone's animation speed."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:speedometer"
    _attr_mode = NumberMode.SLIDER
    _attr_native_min_value = 0.0
    _attr_native_step = 1.0

    def __init__(
        self,
        coordinator: MysticLightCoordinator,
        device_id: str,
        led_index: int,
    ) -> None:
        super().__init__(coordinator)
        self._device_id = device_id
        self._led_index = led_index
        self._attr_unique_id = (
            f"{coordinator.bridge_unique_id}_{device_id}_led_{led_index}_speed"
        )
        self._attr_device_info = coordinator.build_device_info(device_id)
        led = coordinator.get_led(device_id, led_index) or {}
        led_name = led.get("name") or f"LED {led_index}"
        self._attr_name = f"{led_name} Speed"
        self._attr_native_max_value = float(led.get("max_speed") or 1)

    @property
    def _led(self) -> dict[str, Any] | None:
        return self.coordinator.get_led(self._device_id, self._led_index)

    @property
    def available(self) -> bool:
        return super().available and self._led is not None

    @property
    def native_value(self) -> float | None:
        led = self._led
        if led is None or led.get("speed") is None:
            return None
        return float(led["speed"])

    async def async_set_native_value(self, value: float) -> None:
        """Set the animation speed on the bridge."""
        try:
            resp = await self.coordinator.client.async_set_led(
                self._device_id,
                self._led_index,
                speed=round(value),
            )
        except MysticLightApiError as err:
            raise HomeAssistantError(str(err)) from err

        if isinstance(resp.get("devices"), list):
            self.coordinator.update_cached_devices(resp["devices"])
        elif "led" in resp:
            self.coordinator.update_cached_led(self._device_id, resp["led"])
        else:
            await self.coordinator.async_refresh()
