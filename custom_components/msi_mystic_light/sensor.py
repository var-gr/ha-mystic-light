"""Diagnostic sensor platform for the MSI Mystic Light Bridge."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import MysticLightConfigEntry
from .coordinator import MysticLightCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MysticLightConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up MSI Mystic Light diagnostic sensors."""
    coordinator = entry.runtime_data
    if not coordinator.expose_diagnostics:
        return
    async_add_entities([MysticLightBackendSensor(coordinator)])


class MysticLightBackendSensor(CoordinatorEntity[MysticLightCoordinator], SensorEntity):
    """Diagnostic sensor reporting the active bridge backend and hardware metadata."""

    _attr_has_entity_name = True
    _attr_name = "Bridge Backend"
    _attr_icon = "mdi:chip"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: MysticLightCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.bridge_unique_id}_backend"
        self._attr_device_info = coordinator.build_bridge_device_info()

    @property
    def native_value(self) -> str | None:
        if not self.coordinator.data:
            return None
        return str(self.coordinator.data.get("backend", "unknown"))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data or {}
        return {
            "hostname": data.get("hostname"),
            "board_model": data.get("board_model"),
            "bridge_version": data.get("bridge_version"),
            "device_count": len(data.get("devices", [])),
            "zone_count": sum(
                len(dev.get("leds", [])) for dev in data.get("devices", [])
            ),
        }
