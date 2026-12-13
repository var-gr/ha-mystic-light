"""Light platform for MSI Mystic Light zones."""

from __future__ import annotations

from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_EFFECT,
    ATTR_RGB_COLOR,
    ColorMode,
    LightEntity,
    LightEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import MysticLightConfigEntry
from .api import MysticLightApiError
from .const import OFF_STYLE_NAMES
from .coordinator import MysticLightCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MysticLightConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up MSI Mystic Light entities from a config entry."""
    coordinator = entry.runtime_data
    entities: list[MysticLightEntity] = []
    for device in coordinator.devices:
        device_id = str(device["id"])
        for led in device.get("leds", []):
            entities.append(
                MysticLightEntity(
                    coordinator=coordinator,
                    device_id=device_id,
                    led_index=int(led["index"]),
                )
            )
    async_add_entities(entities)


class MysticLightEntity(CoordinatorEntity[MysticLightCoordinator], LightEntity):
    """Represents a single MSI Mystic Light LED zone in Home Assistant."""

    _attr_has_entity_name = True
    _attr_supported_color_modes = {ColorMode.RGB}
    _attr_color_mode = ColorMode.RGB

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
            f"{coordinator.bridge_unique_id}_{device_id}_led_{led_index}"
        )
        self._attr_device_info = coordinator.build_device_info(device_id)
        led = coordinator.get_led(device_id, led_index)
        self._attr_name = (led or {}).get("name") or f"LED {led_index}"

    @property
    def name(self) -> str | None:
        led = self._led
        if led and led.get("name"):
            return str(led["name"])
        return self._attr_name

    @property
    def _led(self) -> dict[str, Any] | None:
        return self.coordinator.get_led(self._device_id, self._led_index)

    @property
    def available(self) -> bool:
        return super().available and self._led is not None

    @property
    def is_on(self) -> bool | None:
        led = self._led
        if led is None:
            return None
        return bool(led.get("is_on", False))

    @property
    def rgb_color(self) -> tuple[int, int, int] | None:
        led = self._led
        if led is None:
            return None
        rgb = led.get("rgb")
        if isinstance(rgb, list) and len(rgb) == 3:
            return (int(rgb[0]), int(rgb[1]), int(rgb[2]))
        return None

    @property
    def brightness(self) -> int | None:
        led = self._led
        if led is None:
            return None
        if not led.get("is_on", False):
            return 0
        max_b = int(led.get("max_brightness") or 0)
        cur_b = led.get("brightness")
        if max_b > 0 and cur_b is not None:
            return max(0, min(255, round((int(cur_b) / max_b) * 255)))
        return 255

    @property
    def effect_list(self) -> list[str] | None:
        led = self._led
        if led is None:
            return None
        styles = [
            s
            for s in (led.get("styles") or [])
            if str(s).strip().lower() not in OFF_STYLE_NAMES
        ]
        return styles or None

    @property
    def supported_features(self) -> LightEntityFeature:
        if self.effect_list:
            return LightEntityFeature.EFFECT
        return LightEntityFeature(0)

    @property
    def effect(self) -> str | None:
        led = self._led
        if led is None:
            return None
        style = led.get("style")
        if style and str(style).strip().lower() not in OFF_STYLE_NAMES:
            return str(style)
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        led = self._led
        if led is None:
            return {}
        return {
            "device_id": self._device_id,
            "led_index": self._led_index,
            "raw_style": led.get("style"),
            "hardware_brightness": led.get("brightness"),
            "max_hardware_brightness": led.get("max_brightness"),
            "speed": led.get("speed"),
            "max_speed": led.get("max_speed"),
        }

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the LED zone on and apply requested RGB, brightness, or effect."""
        led = self._led or {}
        rgb = kwargs.get(ATTR_RGB_COLOR)
        effect = kwargs.get(ATTR_EFFECT)
        ha_brightness = kwargs.get(ATTR_BRIGHTNESS)

        brightness_pct: float | None = None
        if ha_brightness is not None:
            max_b = int(led.get("max_brightness") or 0)
            if max_b > 0:
                brightness_pct = round((float(ha_brightness) / 255.0) * 100.0, 2)
            else:
                # Hardware lacks a separate brightness register: scale RGB proportionally
                base_rgb = rgb or self.rgb_color or (255, 255, 255)
                scale = max(0.0, min(1.0, float(ha_brightness) / 255.0))
                rgb = (
                    round(base_rgb[0] * scale),
                    round(base_rgb[1] * scale),
                    round(base_rgb[2] * scale),
                )

        try:
            resp = await self.coordinator.client.async_set_led(
                self._device_id,
                self._led_index,
                state="on",
                rgb=rgb,
                style=effect,
                brightness_pct=brightness_pct,
            )
        except MysticLightApiError as err:
            raise HomeAssistantError(str(err)) from err

        await self._async_apply_led_response(resp)

    def _is_group_led(self) -> bool:
        led_name = ((self._led or {}).get("name") or self._attr_name or "").strip().lower()
        if self._device_id == "MSI_MB":
            return self._led_index == 17 or led_name in ("all sync", "select all")
        if self._device_id == "ENE_DRAM":
            return self._led_index == 0 or led_name == "all ram"
        return False

    def _apply_led_response_sync(self, resp: dict[str, Any]) -> bool:
        """Apply immediate cached state from a set_led response. Returns True if refresh still needed."""
        if isinstance(resp.get("devices"), list):
            self.coordinator.update_cached_devices(resp["devices"])
            return False
        if "led" in resp:
            self.coordinator.update_cached_led(self._device_id, resp["led"])
            return self._is_group_led()
        return True

    async def _async_apply_led_response(self, resp: dict[str, Any]) -> None:
        needs_refresh = self._apply_led_response_sync(resp)
        if needs_refresh:
            # Use async_refresh() instead of async_request_refresh() so we bypass
            # Home Assistant's 10-second debouncer cooldown.
            await self.coordinator.async_refresh()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the LED zone off."""
        try:
            resp = await self.coordinator.client.async_set_led(
                self._device_id,
                self._led_index,
                state="off",
            )
        except MysticLightApiError as err:
            raise HomeAssistantError(str(err)) from err

        await self._async_apply_led_response(resp)
