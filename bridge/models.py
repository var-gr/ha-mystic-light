"""Data models and base backend interface for the MSI Mystic Light Bridge."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
import hashlib
import platform
import socket
import subprocess
from typing import Any


OFF_STYLE_NAMES = {"off", "no animation", "none", "disabled"}
DEFAULT_ON_STYLE_CANDIDATES = ("Steady", "Static", "Direct", "Direct All Sync")


def normalize_rgb(rgb: Any) -> tuple[int, int, int]:
    """Validate and clamp an RGB triplet to 0..255."""
    if not isinstance(rgb, (list, tuple)) or len(rgb) != 3:
        raise ValueError("rgb must be a 3-element list/tuple [R, G, B]")
    r, g, b = (int(v) for v in rgb)
    return (max(0, min(255, r)), max(0, min(255, g)), max(0, min(255, b)))


def pick_off_style(styles: list[str]) -> str | None:
    """Return the style name representing Off, if supported by this LED."""
    for style in styles:
        if style.strip().lower() == "off":
            return style
    for style in styles:
        if style.strip().lower() in OFF_STYLE_NAMES:
            return style
    return None


def pick_default_on_style(styles: list[str]) -> str | None:
    """Pick the best steady/static style when turning a light back on."""
    lower_map = {s.strip().lower(): s for s in styles}
    for candidate in DEFAULT_ON_STYLE_CANDIDATES:
        if candidate.lower() in lower_map:
            return lower_map[candidate.lower()]
    for style in styles:
        if style.strip().lower() not in OFF_STYLE_NAMES:
            return style
    return styles[0] if styles else None


def detect_board_model() -> str:
    """Best-effort detection of the host motherboard model."""
    system = platform.system()
    if system == "Windows":
        try:
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            proc = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "(Get-CimInstance Win32_BaseBoard | Select-Object -First 1 -ExpandProperty Product)",
                ],
                capture_output=True,
                text=True,
                timeout=4,
                check=False,
                creationflags=creationflags,
            )
            model = proc.stdout.strip()
            if model:
                return model
        except Exception:
            pass
    elif system == "Linux":
        for path in (
            "/sys/devices/virtual/dmi/id/board_name",
            "/sys/class/dmi/id/board_name",
        ):
            try:
                with open(path, encoding="utf-8") as fh:
                    model = fh.read().strip()
                    if model:
                        return model
            except OSError:
                continue
    return "MSI Motherboard"


def compute_bridge_unique_id(hostname: str, board_model: str) -> str:
    """Generate a stable unique ID for this host + motherboard."""
    raw = f"{hostname.lower()}::{board_model.lower()}".encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()[:12]
    return f"msi_mystic_light_{digest}"


@dataclass
class LedState:
    """Normalized state of a single LED zone."""

    index: int
    name: str
    is_on: bool = True
    rgb: tuple[int, int, int] = (255, 255, 255)
    style: str = "Steady"
    styles: list[str] = field(default_factory=list)
    brightness: int | None = None
    max_brightness: int = 0
    speed: int | None = None
    max_speed: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "name": self.name,
            "is_on": self.is_on,
            "rgb": list(self.rgb),
            "style": self.style,
            "styles": list(self.styles),
            "brightness": self.brightness,
            "max_brightness": self.max_brightness,
            "speed": self.speed,
            "max_speed": self.max_speed,
        }


@dataclass
class DeviceState:
    """Normalized state of a single MSI Mystic Light device."""

    id: str
    name: str
    leds: list[LedState] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "led_count": len(self.leds),
            "leds": [led.to_dict() for led in self.leds],
        }


@dataclass
class SavedZoneState:
    """Remembers the last active settings before turning a zone off."""

    rgb: tuple[int, int, int] = (255, 255, 255)
    style: str = "Steady"
    brightness: int | None = None


class BackendError(RuntimeError):
    """Raised when a backend fails to communicate with hardware."""


class MysticLightBackend(ABC):
    """Abstract interface implemented by SDK, OpenRGB, and Mock backends."""

    backend_name: str = "base"

    def __init__(self) -> None:
        self.hostname = socket.gethostname()
        self.board_model = detect_board_model()
        self.unique_id = compute_bridge_unique_id(self.hostname, self.board_model)
        self._saved_states: dict[tuple[str, int], SavedZoneState] = {}

    @abstractmethod
    def initialize(self) -> None:
        """Initialize the backend and discover devices."""

    @abstractmethod
    def close(self) -> None:
        """Release backend resources."""

    @abstractmethod
    def refresh(self) -> list[DeviceState]:
        """Re-enumerate hardware devices and return current state."""

    @abstractmethod
    def get_devices(self) -> list[DeviceState]:
        """Return current device and LED states."""

    @abstractmethod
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
        """Apply updates to a specific LED zone and return its new state."""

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
        """Apply updates across all LEDs on one device or every device."""
        devices = self.get_devices()
        matched = False
        for dev in devices:
            if device_id is not None and dev.id != device_id:
                continue
            matched = True
            for led in dev.leds:
                self.set_led(
                    dev.id,
                    led.index,
                    state=state,
                    rgb=rgb,
                    style=style,
                    brightness=brightness,
                    brightness_pct=brightness_pct,
                    speed=speed,
                )
        if device_id is not None and not matched:
            raise KeyError(f"Unknown device: {device_id}")
        return self.get_devices()

    def _remember_active_state(self, device_id: str, led: LedState) -> None:
        """Save active color/style/brightness so turn_on restores them cleanly."""
        if not led.is_on:
            return
        style = led.style
        if style and style.strip().lower() in OFF_STYLE_NAMES:
            style = pick_default_on_style(led.styles) or "Steady"
        rgb = led.rgb if led.rgb != (0, 0, 0) else (255, 255, 255)
        brightness = led.brightness
        if brightness is not None and brightness <= 0 and led.max_brightness > 0:
            brightness = led.max_brightness
        self._saved_states[(device_id, led.index)] = SavedZoneState(
            rgb=rgb,
            style=style or "Steady",
            brightness=brightness,
        )

    def _resolve_target_brightness(
        self,
        led: LedState,
        brightness: int | None,
        brightness_pct: float | None,
    ) -> int | None:
        """Convert either raw brightness or 0..100 percentage to device scale."""
        if led.max_brightness <= 0:
            return None
        if brightness is not None:
            return max(0, min(led.max_brightness, int(brightness)))
        if brightness_pct is not None:
            pct = max(0.0, min(100.0, float(brightness_pct)))
            val = round((pct / 100.0) * led.max_brightness)
            if pct > 0 and val == 0:
                val = 1
            return max(0, min(led.max_brightness, val))
        return None
