"""Constants for the MSI Mystic Light integration."""

from __future__ import annotations

from homeassistant.const import Platform

DOMAIN = "msi_mystic_light"

CONF_SCAN_INTERVAL = "scan_interval"

DEFAULT_PORT = 7420
DEFAULT_SCAN_INTERVAL = 10
MIN_SCAN_INTERVAL = 2
MAX_SCAN_INTERVAL = 300
DEFAULT_TIMEOUT = 10

OFF_STYLE_NAMES = {"off", "no animation", "none", "disabled"}

SERVICE_SET_ALL_COLOR = "set_all_color"
SERVICE_SET_STYLE = "set_style"

ATTR_DEVICE_ID = "device_id"
ATTR_LED_INDEX = "led_index"
ATTR_RGB_COLOR = "rgb_color"
ATTR_STYLE = "style"
ATTR_BRIGHTNESS_PCT = "brightness_pct"
ATTR_SPEED = "speed"
ATTR_STATE = "state"

PLATFORMS: list[Platform] = [
    Platform.LIGHT,
    Platform.NUMBER,
    Platform.SWITCH,
    Platform.BUTTON,
    Platform.SENSOR,
]
