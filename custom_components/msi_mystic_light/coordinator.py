"""DataUpdateCoordinator for the MSI Mystic Light integration."""

from __future__ import annotations

from datetime import timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import CannotConnectError, InvalidAuthError, MysticLightApiClient, MysticLightApiError
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


class MysticLightCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinator polling the MSI Mystic Light Bridge for device and LED states."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: MysticLightApiClient,
        scan_interval: int,
    ) -> None:
        self.entry = entry
        self.client = client
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{entry.entry_id}",
            update_interval=timedelta(seconds=scan_interval),
        )

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            return await self.client.async_get_state()
        except InvalidAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except (CannotConnectError, MysticLightApiError) as err:
            raise UpdateFailed(str(err)) from err

    @property
    def bridge_unique_id(self) -> str:
        """Return the bridge's stable unique ID."""
        if self.data and self.data.get("unique_id"):
            return str(self.data["unique_id"])
        return self.entry.unique_id or self.entry.entry_id

    @property
    def devices(self) -> list[dict[str, Any]]:
        """Return list of raw device dicts from the latest bridge payload."""
        if not self.data:
            return []
        return list(self.data.get("devices", []))

    @property
    def settings(self) -> list[dict[str, Any]]:
        """Return list of MSI Center & bridge setting dicts from the latest payload."""
        if not self.data:
            return []
        return list(self.data.get("settings", []))

    def get_setting(self, key: str) -> dict[str, Any] | None:
        """Look up a setting dict by its key."""
        for setting in self.settings:
            if setting.get("key") == key:
                return setting
        return None

    def update_cached_setting(self, updated_setting: dict[str, Any]) -> None:
        """Optimistically update a single setting in coordinator data and notify listeners."""
        if not self.data:
            return
        settings = self.data.get("settings", [])
        for idx, setting in enumerate(settings):
            if setting.get("key") == updated_setting.get("key"):
                settings[idx] = updated_setting
                self.async_set_updated_data(dict(self.data))
                return

    def get_device(self, device_id: str) -> dict[str, Any] | None:
        """Look up a device dict by its bridge device ID."""
        for dev in self.devices:
            if dev.get("id") == device_id:
                return dev
        return None

    def get_led(self, device_id: str, led_index: int) -> dict[str, Any] | None:
        """Look up an LED dict by device ID and LED index."""
        dev = self.get_device(device_id)
        if dev is None:
            return None
        for led in dev.get("leds", []):
            if led.get("index") == led_index:
                return led
        return None

    @property
    def expose_diagnostics(self) -> bool:
        """Return whether diagnostic entities (button/sensor) should be exposed."""
        if not self.data:
            return True
        return bool(self.data.get("expose_diagnostics", True))

    def update_cached_devices(self, devices: list[dict[str, Any]]) -> None:
        """Replace the cached devices list and immediately notify all entity listeners."""
        if not self.data:
            return
        updated = dict(self.data)
        updated["devices"] = list(devices)
        self.async_set_updated_data(updated)

    def update_cached_led(self, device_id: str, updated_led: dict[str, Any]) -> None:
        """Optimistically update a single LED in coordinator data and notify listeners."""
        if not self.data:
            return
        devices = self.data.get("devices", [])
        for dev in devices:
            if dev.get("id") != device_id:
                continue
            leds = dev.get("leds", [])
            for idx, led in enumerate(leds):
                if led.get("index") == updated_led.get("index"):
                    leds[idx] = updated_led
                    self.async_set_updated_data(dict(self.data))
                    return

    def build_device_info(self, device_id: str) -> DeviceInfo:
        """Construct Home Assistant DeviceInfo for an MSI device."""
        dev = self.get_device(device_id) or {}
        board_model = (self.data or {}).get("board_model") or "MSI Motherboard"
        bridge_version = (self.data or {}).get("bridge_version")
        hostname = (self.data or {}).get("hostname")
        dev_name = dev.get("name") or board_model
        if hostname and hostname.lower() not in dev_name.lower():
            display_name = f"{dev_name} ({hostname})"
        else:
            display_name = dev_name

        return DeviceInfo(
            identifiers={(DOMAIN, f"{self.bridge_unique_id}_{device_id}")},
            manufacturer="MSI",
            model=board_model if "MB" in device_id.upper() else device_id,
            name=display_name,
            sw_version=f"Bridge {bridge_version}" if bridge_version else None,
            configuration_url=f"{self.client.base_url}/",
        )

    def build_bridge_device_info(self) -> DeviceInfo:
        """Construct Home Assistant DeviceInfo for the bridge host itself."""
        data = self.data or {}
        hostname = data.get("hostname") or self.client.host
        board_model = data.get("board_model") or "MSI Motherboard"
        bridge_version = data.get("bridge_version")
        return DeviceInfo(
            identifiers={(DOMAIN, self.bridge_unique_id)},
            manufacturer="MSI",
            model=board_model,
            name=f"MSI Mystic Light ({hostname})",
            sw_version=f"Bridge {bridge_version}" if bridge_version else None,
            configuration_url=f"{self.client.base_url}/",
        )
