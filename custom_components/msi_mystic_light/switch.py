"""Switch platform for built-in MSI Center Mystic Light & bridge settings."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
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
    """Set up MSI Mystic Light built-in setting switches."""
    coordinator = entry.runtime_data
    entities = [
        MysticLightSettingSwitch(coordinator, str(setting["key"]))
        for setting in coordinator.settings
    ]
    async_add_entities(entities)


class MysticLightSettingSwitch(CoordinatorEntity[MysticLightCoordinator], SwitchEntity):
    """Switch entity controlling a built-in MSI Center or bridge setting."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: MysticLightCoordinator, setting_key: str) -> None:
        super().__init__(coordinator)
        self._setting_key = setting_key
        self._attr_unique_id = f"{coordinator.bridge_unique_id}_setting_{setting_key}"
        self._attr_device_info = coordinator.build_bridge_device_info()
        setting = coordinator.get_setting(setting_key) or {}
        self._attr_name = str(setting.get("name") or setting_key)
        self._attr_icon = str(setting.get("icon") or "mdi:toggle-switch")

    @property
    def _setting(self) -> dict[str, Any] | None:
        return self.coordinator.get_setting(self._setting_key)

    @property
    def available(self) -> bool:
        return super().available and self._setting is not None

    @property
    def is_on(self) -> bool | None:
        setting = self._setting
        if setting is None:
            return None
        return bool(setting.get("value", False))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        setting = self._setting
        if setting is None:
            return {}
        return {
            "setting_key": self._setting_key,
            "source": setting.get("source"),
            "writable": setting.get("writable"),
            "raw_value": setting.get("raw_value"),
            "description": setting.get("description"),
        }

    async def _async_set(self, value: bool) -> None:
        try:
            resp = await self.coordinator.client.async_set_setting(
                self._setting_key,
                value,
            )
        except MysticLightApiError as err:
            raise HomeAssistantError(str(err)) from err

        if "setting" in resp:
            self.coordinator.update_cached_setting(resp["setting"])
        else:
            await self.coordinator.async_request_refresh()

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable this Mystic Light setting."""
        await self._async_set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable this Mystic Light setting."""
        await self._async_set(False)
