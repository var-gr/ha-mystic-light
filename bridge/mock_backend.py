"""Simulated MSI Mystic Light backend for testing, CI, and dry-run demos."""

from __future__ import annotations

import copy
import threading

from models import (
    OFF_STYLE_NAMES,
    DeviceState,
    LedState,
    MysticLightBackend,
    SavedZoneState,
    pick_default_on_style,
    pick_off_style,
)

DEFAULT_STYLES = [
    "Off",
    "Steady",
    "Breathing",
    "Flashing",
    "Double flashing",
    "Lightning",
    "Rainbow",
    "Meteor",
    "Stack",
    "Color Ring",
    "Planetary",
    "Double Meteor",
    "Energy",
    "Blink",
    "Clock",
    "Color Pulse",
    "Color Shift",
    "Color Wave",
    "Marquee",
    "Visor",
]


class MockBackend(MysticLightBackend):
    """In-memory mock mimicking an MSI PRO X870E-P WIFI motherboard."""

    backend_name = "mock"

    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.RLock()
        self._devices: list[DeviceState] = []

    def initialize(self) -> None:
        with self._lock:
            self._devices = [
                DeviceState(
                    id="MSI_MB",
                    name=f"MSI {self.board_model}" if "MSI" not in self.board_model.upper() else self.board_model,
                    leds=[
                        LedState(
                            index=0,
                            name="All Sync",
                            is_on=True,
                            rgb=(0, 170, 255),
                            style="Steady",
                            styles=list(DEFAULT_STYLES),
                            brightness=10,
                            max_brightness=10,
                            speed=1,
                            max_speed=2,
                        ),
                        LedState(
                            index=1,
                            name="JARGB_V2_1",
                            is_on=True,
                            rgb=(255, 64, 128),
                            style="Breathing",
                            styles=list(DEFAULT_STYLES),
                            brightness=8,
                            max_brightness=10,
                            speed=1,
                            max_speed=2,
                        ),
                        LedState(
                            index=2,
                            name="JARGB_V2_2",
                            is_on=True,
                            rgb=(128, 0, 255),
                            style="Rainbow",
                            styles=list(DEFAULT_STYLES),
                            brightness=10,
                            max_brightness=10,
                            speed=2,
                            max_speed=2,
                        ),
                        LedState(
                            index=3,
                            name="JRGB1",
                            is_on=False,
                            rgb=(255, 255, 255),
                            style="Off",
                            styles=["Off", "Steady", "Breathing", "Flashing", "Double flashing", "Lightning"],
                            brightness=10,
                            max_brightness=10,
                            speed=0,
                            max_speed=2,
                        ),
                    ],
                )
            ]
            for dev in self._devices:
                for led in dev.leds:
                    if led.is_on:
                        self._remember_active_state(dev.id, led)

    def close(self) -> None:
        return

    def refresh(self) -> list[DeviceState]:
        with self._lock:
            return copy.deepcopy(self._devices)

    def get_devices(self) -> list[DeviceState]:
        with self._lock:
            return copy.deepcopy(self._devices)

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
        with self._lock:
            dev = next((d for d in self._devices if d.id == device_id), None)
            if dev is None:
                raise KeyError(f"Unknown device: {device_id}")
            led = next((l for l in dev.leds if l.index == led_index), None)
            if led is None:
                raise KeyError(f"Unknown LED index {led_index} on device {device_id}")

            if state == "off":
                self._remember_active_state(device_id, led)
                off_style = pick_off_style(led.styles)
                if off_style is not None:
                    led.style = off_style
                else:
                    led.rgb = (0, 0, 0)
                led.is_on = False
                return copy.deepcopy(led)

            saved = self._saved_states.get((device_id, led_index), SavedZoneState())

            if style is not None:
                lower_map = {s.lower(): s for s in led.styles}
                if style.lower() not in lower_map:
                    raise ValueError(f"Unsupported style {style!r}; supported: {led.styles}")
                led.style = lower_map[style.lower()]
            elif led.style.strip().lower() in OFF_STYLE_NAMES:
                led.style = saved.style or pick_default_on_style(led.styles) or "Steady"

            if rgb is not None:
                led.rgb = rgb
            elif state == "on" and led.rgb == (0, 0, 0):
                led.rgb = saved.rgb

            target_bright = self._resolve_target_brightness(led, brightness, brightness_pct)
            if target_bright is not None:
                led.brightness = target_bright
            elif state == "on" and led.brightness == 0 and led.max_brightness > 0:
                led.brightness = saved.brightness or led.max_brightness

            if speed is not None and led.max_speed > 0:
                led.speed = max(0, min(led.max_speed, int(speed)))

            led.is_on = (
                led.style.strip().lower() not in OFF_STYLE_NAMES
                and (led.brightness is None or led.brightness > 0 or led.max_brightness == 0)
            )
            if led.is_on:
                self._remember_active_state(device_id, led)
            return copy.deepcopy(led)
