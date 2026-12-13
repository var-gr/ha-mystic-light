"""Button platform for triggering an MSI Mystic Light hardware rescan."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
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
    """Set up bridge diagnostic buttons."""
    coordinator = entry.runtime_data
    if not coordinator.expose_diagnostics:
        return
    async_add_entities([MysticLightRefreshButton(coordinator)])


class MysticLightRefreshButton(CoordinatorEntity[MysticLightCoordinator], ButtonEntity):
    """Button that tells the bridge to re-enumerate hardware RGB controllers."""

    _attr_has_entity_name = True
    _attr_name = "Refresh Devices"
    _attr_icon = "mdi:refresh"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: MysticLightCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.bridge_unique_id}_refresh"
        self._attr_device_info = coordinator.build_bridge_device_info()

    async def async_press(self) -> None:
        """Rescan MSI hardware on the bridge and refresh coordinator data."""
        try:
            state = await self.coordinator.client.async_refresh_hardware()
        except MysticLightApiError as err:
            raise HomeAssistantError(str(err)) from err
        self.coordinator.async_set_updated_data(state)
