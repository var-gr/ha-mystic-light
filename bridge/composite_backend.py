"""Composite backend combining multiple Mystic Light hardware backends.

For example, pairs the zero-latency direct USB HID 800-series motherboard
backend with the official MSI Mystic Light SDK backend (which exposes DDR5
RGB RAM, MSI GPUs, and synced peripherals when running as a Windows Service).
"""

from __future__ import annotations

import logging
from typing import Callable

from models import DeviceState, LedState, MysticLightBackend

_LOGGER = logging.getLogger(__name__)


class CompositeBackend(MysticLightBackend):
    """Unifies devices from multiple backends behind one MysticLightBackend."""

    backend_name = "composite"

    def __init__(
        self,
        backends: list[MysticLightBackend],
        sync_secondary_on_all_sync: Callable[[], bool] | None = None,
    ) -> None:
        super().__init__()
        if not backends:
            raise ValueError("CompositeBackend requires at least one child backend")
        self._backends = list(backends)
        self._sync_secondary = sync_secondary_on_all_sync or (lambda: True)
        self._device_owner: dict[str, MysticLightBackend] = {}
        names = "+".join(b.backend_name for b in self._backends)
        self.backend_name = names

    def initialize(self) -> None:
        self._rebuild_device_map()

    def close(self) -> None:
        for backend in self._backends:
            try:
                backend.close()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Error closing child backend %s: %s", backend.backend_name, err)

    def _rebuild_device_map(self) -> list[DeviceState]:
        devices: list[DeviceState] = []
        owners: dict[str, MysticLightBackend] = {}
        for backend in self._backends:
            try:
                child_devices = backend.get_devices()
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "Child backend %s failed during device query: %s",
                    backend.backend_name,
                    err,
                )
                continue
            for dev in child_devices:
                if dev.id in owners:
                    # First backend in priority order owns duplicate device IDs
                    continue
                owners[dev.id] = backend
                devices.append(dev)
        self._device_owner = owners
        return devices

    def refresh(self) -> list[DeviceState]:
        for backend in self._backends:
            try:
                backend.refresh()
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Child backend %s refresh failed: %s", backend.backend_name, err)
        return self._rebuild_device_map()

    def get_devices(self) -> list[DeviceState]:
        return self._rebuild_device_map()

    def sync_secondary_from_motherboard(self) -> bool:
        """Mirror the motherboard's current All Sync state onto secondary devices (e.g. DDR5 RAM).

        Returns True if secondary devices were synced, False if skipped or no motherboard found.
        """
        if not self._sync_secondary():
            return False
        devices = self._rebuild_device_map()
        mb_dev = next((d for d in devices if d.id == "MSI_MB"), None)
        if mb_dev is None or not mb_dev.leds:
            return False

        mb_led = next(
            (
                l
                for l in mb_dev.leds
                if l.index == 17 or l.name.strip().lower() in ("all sync", "select all")
            ),
            mb_dev.leds[0],
        )

        synced_any = False
        for other_id, other_owner in list(self._device_owner.items()):
            if other_id == "MSI_MB":
                continue
            try:
                if not mb_led.is_on:
                    other_owner.set_all(other_id, state="off")
                else:
                    bright_pct: float | None = None
                    if mb_led.max_brightness > 0 and mb_led.brightness is not None:
                        bright_pct = round((mb_led.brightness / mb_led.max_brightness) * 100.0, 2)
                    other_owner.set_all(
                        other_id,
                        state="on",
                        rgb=mb_led.rgb,
                        style=mb_led.style,
                        brightness_pct=bright_pct,
                        speed=mb_led.speed,
                    )
                synced_any = True
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Failed to sync %s from motherboard state: %s", other_id, err)

        if synced_any:
            _LOGGER.info(
                "Synced secondary RGB devices to match motherboard All Sync (on=%s, style=%s, rgb=%s)",
                mb_led.is_on,
                mb_led.style,
                mb_led.rgb,
            )
        return synced_any

    def set_led(
        self,
        device_id: str,
        led_index: int,
        *,
        state: str | None = None,
        rgb: tuple[int, int, int] | None = None,
        style: str | None = None,
        brightness: int | None = None,
        brightness_pct: float | None = None,
        speed: int | None = None,
    ) -> LedState:
        owner = self._device_owner.get(device_id)
        if owner is None:
            self._rebuild_device_map()
            owner = self._device_owner.get(device_id)
        if owner is None:
            raise KeyError(f"Unknown device: {device_id}")
        result = owner.set_led(
            device_id,
            led_index,
            state=state,
            rgb=rgb,
            style=style,
            brightness=brightness,
            brightness_pct=brightness_pct,
            speed=speed,
        )

        # When Motherboard "All Sync" is changed, mirror to RAM / secondary devices
        is_mb_all_sync = device_id == "MSI_MB" and (
            led_index == 17 or result.name.strip().lower() in ("all sync", "select all")
        )
        if is_mb_all_sync and self._sync_secondary():
            for other_id, other_owner in list(self._device_owner.items()):
                if other_id == device_id:
                    continue
                try:
                    other_owner.set_all(
                        other_id,
                        state=state,
                        rgb=rgb,
                        style=style,
                        brightness=brightness,
                        brightness_pct=brightness_pct,
                        speed=speed,
                    )
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning("Failed to sync %s with motherboard All Sync: %s", other_id, err)

        return result

    def set_all(
        self,
        device_id: str | None = None,
        *,
        state: str | None = None,
        rgb: tuple[int, int, int] | None = None,
        style: str | None = None,
        brightness: int | None = None,
        brightness_pct: float | None = None,
        speed: int | None = None,
    ) -> list[DeviceState]:
        if device_id is not None:
            owner = self._device_owner.get(device_id)
            if owner is None:
                self._rebuild_device_map()
                owner = self._device_owner.get(device_id)
            if owner is None:
                raise KeyError(f"Unknown device: {device_id}")
            owner.set_all(
                device_id,
                state=state,
                rgb=rgb,
                style=style,
                brightness=brightness,
                brightness_pct=brightness_pct,
                speed=speed,
            )
            if device_id == "MSI_MB" and self._sync_secondary():
                for other_id, other_owner in list(self._device_owner.items()):
                    if other_id == device_id:
                        continue
                    try:
                        other_owner.set_all(
                            other_id,
                            state=state,
                            rgb=rgb,
                            style=style,
                            brightness=brightness,
                            brightness_pct=brightness_pct,
                            speed=speed,
                        )
                    except Exception as err:  # noqa: BLE001
                        _LOGGER.warning("Failed to sync %s with MSI_MB set_all: %s", other_id, err)
            return self.get_devices()

        if not self._device_owner:
            self._rebuild_device_map()
        for dev_id, owner in list(self._device_owner.items()):
            try:
                owner.set_all(
                    dev_id,
                    state=state,
                    rgb=rgb,
                    style=style,
                    brightness=brightness,
                    brightness_pct=brightness_pct,
                    speed=speed,
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Failed set_all on %s (%s): %s", dev_id, owner.backend_name, err)
        return self.get_devices()
