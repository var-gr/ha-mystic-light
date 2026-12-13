"""Pure-Python OpenRGB SDK TCP client backend (zero external dependencies).

Allows controlling MSI motherboards on Windows or Linux without MSI Center
installed, by talking to OpenRGB's SDK Server (default 127.0.0.1:6742).
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import socket
import struct
import threading
from typing import Any

from models import (
    OFF_STYLE_NAMES,
    BackendError,
    DeviceState,
    LedState,
    MysticLightBackend,
    SavedZoneState,
    pick_default_on_style,
    pick_off_style,
)

_LOGGER = logging.getLogger(__name__)

OPENRGB_MAGIC = b"ORGB"
HDR_FMT = "<4sIII"
HDR_SIZE = struct.calcsize(HDR_FMT)

NET_PACKET_ID_REQUEST_CONTROLLER_COUNT = 0
NET_PACKET_ID_REQUEST_CONTROLLER_DATA = 1
NET_PACKET_ID_REQUEST_PROTOCOL_VERSION = 40
NET_PACKET_ID_SET_CLIENT_NAME = 50
NET_PACKET_ID_RGBCONTROLLER_UPDATELEDS = 1050
NET_PACKET_ID_RGBCONTROLLER_UPDATEZONELEDS = 1051
NET_PACKET_ID_RGBCONTROLLER_UPDATEMODE = 1101

MODE_FLAG_HAS_SPEED = 1 << 0
MODE_FLAG_HAS_BRIGHTNESS = 1 << 7
MODE_FLAG_HAS_PER_LED_COLOR = 1 << 5
MODE_FLAG_HAS_MODE_SPECIFIC_COLOR = 1 << 6


@dataclass
class _OpenRgbMode:
    index: int
    name: str
    value: int
    flags: int
    speed_min: int
    speed_max: int
    brightness_min: int
    brightness_max: int
    colors_min: int
    colors_max: int
    speed: int
    brightness: int
    direction: int
    color_mode: int
    colors: list[tuple[int, int, int]]


@dataclass
class _OpenRgbZone:
    index: int
    name: str
    leds_count: int
    start_idx: int


@dataclass
class _OpenRgbController:
    index: int
    dev_type: int
    name: str
    vendor: str
    active_mode: int
    modes: list[_OpenRgbMode]
    zones: list[_OpenRgbZone]
    colors: list[tuple[int, int, int]]


def _read_u16(buf: bytes, off: int) -> tuple[int, int]:
    return struct.unpack_from("<H", buf, off)[0], off + 2


def _read_u32(buf: bytes, off: int) -> tuple[int, int]:
    return struct.unpack_from("<I", buf, off)[0], off + 4


def _read_str(buf: bytes, off: int) -> tuple[str, int]:
    length, off = _read_u16(buf, off)
    raw = buf[off : off + length]
    return raw.rstrip(b"\x00").decode("utf-8", errors="replace"), off + length


def _read_color(buf: bytes, off: int) -> tuple[tuple[int, int, int], int]:
    r, g, b, _ = struct.unpack_from("<BBBB", buf, off)
    return (r, g, b), off + 4


def _pack_str(text: str) -> bytes:
    encoded = text.encode("utf-8") + b"\x00"
    return struct.pack("<H", len(encoded)) + encoded


def _pack_color(rgb: tuple[int, int, int]) -> bytes:
    return struct.pack("<BBBB", rgb[0], rgb[1], rgb[2], 0)


def parse_controller_data(index: int, payload: bytes, protocol_version: int) -> _OpenRgbController:
    """Parse OpenRGB NET_PACKET_ID_REQUEST_CONTROLLER_DATA payload."""
    off = 4  # skip data_size u32
    dev_type, off = _read_u32(payload, off)
    name, off = _read_str(payload, off)
    vendor = ""
    if protocol_version >= 1:
        vendor, off = _read_str(payload, off)
    _description, off = _read_str(payload, off)
    _version, off = _read_str(payload, off)
    _serial, off = _read_str(payload, off)
    _location, off = _read_str(payload, off)

    num_modes, off = _read_u16(payload, off)
    active_mode, off = _read_u32(payload, off)

    modes: list[_OpenRgbMode] = []
    for m_idx in range(num_modes):
        m_name, off = _read_str(payload, off)
        m_value, off = _read_u32(payload, off)
        m_flags, off = _read_u32(payload, off)
        speed_min, off = _read_u32(payload, off)
        speed_max, off = _read_u32(payload, off)
        if protocol_version >= 3:
            bright_min, off = _read_u32(payload, off)
            bright_max, off = _read_u32(payload, off)
        else:
            bright_min, bright_max = 0, 0
        colors_min, off = _read_u32(payload, off)
        colors_max, off = _read_u32(payload, off)
        speed, off = _read_u32(payload, off)
        if protocol_version >= 3:
            brightness, off = _read_u32(payload, off)
        else:
            brightness = 0
        direction, off = _read_u32(payload, off)
        color_mode, off = _read_u32(payload, off)
        num_colors, off = _read_u16(payload, off)
        m_colors: list[tuple[int, int, int]] = []
        for _ in range(num_colors):
            col, off = _read_color(payload, off)
            m_colors.append(col)
        modes.append(
            _OpenRgbMode(
                index=m_idx,
                name=m_name,
                value=m_value,
                flags=m_flags,
                speed_min=speed_min,
                speed_max=speed_max,
                brightness_min=bright_min,
                brightness_max=bright_max,
                colors_min=colors_min,
                colors_max=colors_max,
                speed=speed,
                brightness=brightness,
                direction=direction,
                color_mode=color_mode,
                colors=m_colors,
            )
        )

    num_zones, off = _read_u16(payload, off)
    zones: list[_OpenRgbZone] = []
    led_cursor = 0
    for z_idx in range(num_zones):
        z_name, off = _read_str(payload, off)
        _z_type, off = _read_u32(payload, off)
        _leds_min, off = _read_u32(payload, off)
        _leds_max, off = _read_u32(payload, off)
        leds_count, off = _read_u32(payload, off)
        mat_len, off = _read_u16(payload, off)
        off += mat_len
        if protocol_version >= 4:
            num_segments, off = _read_u16(payload, off)
            for _ in range(num_segments):
                _seg_name, off = _read_str(payload, off)
                off += 12  # type, start_idx, leds_count
        zones.append(_OpenRgbZone(index=z_idx, name=z_name, leds_count=leds_count, start_idx=led_cursor))
        led_cursor += leds_count

    num_leds, off = _read_u16(payload, off)
    for _ in range(num_leds):
        _led_name, off = _read_str(payload, off)
        off += 4  # led_value

    num_colors, off = _read_u16(payload, off)
    colors: list[tuple[int, int, int]] = []
    for _ in range(num_colors):
        col, off = _read_color(payload, off)
        colors.append(col)

    return _OpenRgbController(
        index=index,
        dev_type=dev_type,
        name=name,
        vendor=vendor,
        active_mode=active_mode,
        modes=modes,
        zones=zones,
        colors=colors,
    )


def pack_mode_update(mode: _OpenRgbMode, protocol_version: int) -> bytes:
    """Serialize an OpenRGB mode packet for NET_PACKET_ID_RGBCONTROLLER_UPDATEMODE."""
    body = bytearray()
    body += struct.pack("<I", mode.index)
    body += _pack_str(mode.name)
    body += struct.pack("<II", mode.value, mode.flags)
    body += struct.pack("<II", mode.speed_min, mode.speed_max)
    if protocol_version >= 3:
        body += struct.pack("<II", mode.brightness_min, mode.brightness_max)
    body += struct.pack("<II", mode.colors_min, mode.colors_max)
    body += struct.pack("<I", mode.speed)
    if protocol_version >= 3:
        body += struct.pack("<I", mode.brightness)
    body += struct.pack("<II", mode.direction, mode.color_mode)
    body += struct.pack("<H", len(mode.colors))
    for c in mode.colors:
        body += _pack_color(c)
    return struct.pack("<I", len(body) + 4) + bytes(body)


class OpenRgbBackend(MysticLightBackend):
    """Controls MSI motherboards through OpenRGB's SDK Server over TCP."""

    backend_name = "openrgb"

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 6742,
        client_name: str = "HA Mystic Light Bridge",
        only_msi: bool = False,
        timeout: float = 5.0,
    ) -> None:
        super().__init__()
        self._host = host
        self._port = port
        self._client_name = client_name
        self._only_msi = only_msi
        self._timeout = timeout
        self._sock: socket.socket | None = None
        self._protocol_version = 3
        self._lock = threading.RLock()
        self._controllers: dict[str, _OpenRgbController] = {}

    def _recv_exact(self, length: int) -> bytes:
        assert self._sock is not None
        chunks: list[bytes] = []
        remaining = length
        while remaining > 0:
            data = self._sock.recv(remaining)
            if not data:
                raise BackendError("OpenRGB SDK server closed the connection")
            chunks.append(data)
            remaining -= len(data)
        return b"".join(chunks)

    def _send_packet(self, dev_idx: int, pkt_id: int, data: bytes = b"") -> None:
        assert self._sock is not None
        header = struct.pack(HDR_FMT, OPENRGB_MAGIC, dev_idx, pkt_id, len(data))
        self._sock.sendall(header + data)

    def _recv_packet(self) -> tuple[int, int, bytes]:
        header = self._recv_exact(HDR_SIZE)
        magic, dev_idx, pkt_id, length = struct.unpack(HDR_FMT, header)
        if magic != OPENRGB_MAGIC:
            raise BackendError(f"Invalid OpenRGB magic bytes: {magic!r}")
        payload = self._recv_exact(length) if length > 0 else b""
        return dev_idx, pkt_id, payload

    def initialize(self) -> None:
        with self._lock:
            self.close()
            try:
                self._sock = socket.create_connection((self._host, self._port), timeout=self._timeout)
            except OSError as err:
                raise BackendError(
                    f"Could not connect to OpenRGB SDK Server at {self._host}:{self._port}: {err}"
                ) from err

            self._send_packet(0, NET_PACKET_ID_SET_CLIENT_NAME, self._client_name.encode("utf-8") + b"\x00")
            try:
                self._send_packet(0, NET_PACKET_ID_REQUEST_PROTOCOL_VERSION, struct.pack("<I", 4))
                _, _, payload = self._recv_packet()
                if len(payload) >= 4:
                    server_ver = struct.unpack("<I", payload[:4])[0]
                    self._protocol_version = min(4, server_ver)
            except Exception:
                self._protocol_version = 0

            _LOGGER.info(
                "Connected to OpenRGB SDK at %s:%d (protocol v%d)",
                self._host,
                self._port,
                self._protocol_version,
            )
            self.refresh()

    def close(self) -> None:
        with self._lock:
            if self._sock is not None:
                try:
                    self._sock.close()
                except OSError:
                    pass
                self._sock = None

    def _controller_to_device(self, dev_id: str, ctrl: _OpenRgbController) -> DeviceState:
        mode = ctrl.modes[ctrl.active_mode] if 0 <= ctrl.active_mode < len(ctrl.modes) else None
        styles = [m.name for m in ctrl.modes]
        active_style = mode.name if mode else "Direct"

        max_bright = 0
        cur_bright: int | None = None
        if mode and (mode.flags & MODE_FLAG_HAS_BRIGHTNESS) and mode.brightness_max > mode.brightness_min:
            max_bright = mode.brightness_max - mode.brightness_min
            cur_bright = max(0, mode.brightness - mode.brightness_min)

        max_speed = 0
        cur_speed: int | None = None
        if mode and (mode.flags & MODE_FLAG_HAS_SPEED) and mode.speed_max != mode.speed_min:
            max_speed = abs(mode.speed_max - mode.speed_min)
            cur_speed = abs(mode.speed - mode.speed_min)

        leds: list[LedState] = []
        zones = ctrl.zones or [_OpenRgbZone(index=0, name="All LEDs", leds_count=len(ctrl.colors), start_idx=0)]
        for zone in zones:
            zone_rgb = (255, 255, 255)
            if zone.start_idx < len(ctrl.colors):
                zone_rgb = ctrl.colors[zone.start_idx]
            elif mode and mode.colors:
                zone_rgb = mode.colors[0]
            is_on = (
                active_style.strip().lower() not in OFF_STYLE_NAMES
                and (zone_rgb != (0, 0, 0) or (mode is not None and not (mode.flags & MODE_FLAG_HAS_PER_LED_COLOR)))
                and (cur_bright is None or cur_bright > 0 or max_bright == 0)
            )
            led = LedState(
                index=zone.index,
                name=zone.name or f"Zone {zone.index}",
                is_on=is_on,
                rgb=zone_rgb,
                style=active_style,
                styles=styles,
                brightness=cur_bright,
                max_brightness=max_bright,
                speed=cur_speed,
                max_speed=max_speed,
            )
            if is_on and (dev_id, zone.index) not in self._saved_states:
                self._remember_active_state(dev_id, led)
            leds.append(led)
        return DeviceState(id=dev_id, name=ctrl.name or dev_id, leds=leds)

    def refresh(self) -> list[DeviceState]:
        with self._lock:
            if self._sock is None:
                self.initialize()
            self._send_packet(0, NET_PACKET_ID_REQUEST_CONTROLLER_COUNT)
            _, _, count_payload = self._recv_packet()
            count = struct.unpack("<I", count_payload[:4])[0]

            controllers: dict[str, _OpenRgbController] = {}
            devices: list[DeviceState] = []
            for idx in range(count):
                req = struct.pack("<I", self._protocol_version) if self._protocol_version >= 1 else b""
                self._send_packet(idx, NET_PACKET_ID_REQUEST_CONTROLLER_DATA, req)
                _, _, payload = self._recv_packet()
                ctrl = parse_controller_data(idx, payload, self._protocol_version)
                if self._only_msi and "msi" not in f"{ctrl.vendor} {ctrl.name}".lower():
                    continue
                dev_id = f"OPENRGB_{idx}"
                controllers[dev_id] = ctrl
                devices.append(self._controller_to_device(dev_id, ctrl))
            self._controllers = controllers
            return devices

    def get_devices(self) -> list[DeviceState]:
        return self.refresh()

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
            if device_id not in self._controllers:
                self.refresh()
            if device_id not in self._controllers:
                raise KeyError(f"Unknown OpenRGB device: {device_id}")

            ctrl = self._controllers[device_id]
            dev_state = self._controller_to_device(device_id, ctrl)
            current = next((l for l in dev_state.leds if l.index == led_index), None)
            if current is None:
                raise KeyError(f"Unknown zone index {led_index} on {device_id}")

            if state == "off":
                self._remember_active_state(device_id, current)
                off_style = pick_off_style(current.styles)
                if off_style is not None and len(dev_state.leds) == 1:
                    self._apply_mode(ctrl, style_name=off_style)
                else:
                    self._apply_zone_color(ctrl, led_index, (0, 0, 0))
            else:
                saved = self._saved_states.get((device_id, led_index), SavedZoneState())
                target_style = style
                if target_style is None and current.style.strip().lower() in OFF_STYLE_NAMES:
                    target_style = saved.style or pick_default_on_style(current.styles)
                target_bright = self._resolve_target_brightness(current, brightness, brightness_pct)
                if target_style is not None or target_bright is not None or speed is not None:
                    self._apply_mode(
                        ctrl,
                        style_name=target_style,
                        brightness=target_bright,
                        speed=speed,
                        mode_color=rgb,
                    )
                target_rgb = rgb
                if target_rgb is None and state == "on" and current.rgb == (0, 0, 0):
                    target_rgb = saved.rgb
                if target_rgb is not None:
                    self._apply_zone_color(ctrl, led_index, target_rgb)

            refreshed_devices = self.refresh()
            refreshed_dev = next(d for d in refreshed_devices if d.id == device_id)
            updated = next(l for l in refreshed_dev.leds if l.index == led_index)
            if updated.is_on:
                self._remember_active_state(device_id, updated)
            return updated

    def _apply_mode(
        self,
        ctrl: _OpenRgbController,
        *,
        style_name: str | None = None,
        brightness: int | None = None,
        speed: int | None = None,
        mode_color: tuple[int, int, int] | None = None,
    ) -> None:
        if not ctrl.modes:
            return
        mode = ctrl.modes[ctrl.active_mode] if 0 <= ctrl.active_mode < len(ctrl.modes) else ctrl.modes[0]
        if style_name is not None:
            matched = next((m for m in ctrl.modes if m.name.lower() == style_name.lower()), None)
            if matched is not None:
                mode = matched
        if brightness is not None and (mode.flags & MODE_FLAG_HAS_BRIGHTNESS):
            mode.brightness = max(mode.brightness_min, min(mode.brightness_max, mode.brightness_min + brightness))
        if speed is not None and (mode.flags & MODE_FLAG_HAS_SPEED):
            if mode.speed_max >= mode.speed_min:
                mode.speed = max(mode.speed_min, min(mode.speed_max, mode.speed_min + speed))
            else:
                mode.speed = max(mode.speed_max, min(mode.speed_min, mode.speed_min - speed))
        if mode_color is not None and (mode.flags & MODE_FLAG_HAS_MODE_SPECIFIC_COLOR):
            if mode.colors:
                mode.colors = [mode_color for _ in mode.colors]
            elif mode.colors_max > 0:
                mode.colors = [mode_color]
        payload = pack_mode_update(mode, self._protocol_version)
        self._send_packet(ctrl.index, NET_PACKET_ID_RGBCONTROLLER_UPDATEMODE, payload)

    def _apply_zone_color(self, ctrl: _OpenRgbController, zone_idx: int, rgb: tuple[int, int, int]) -> None:
        if ctrl.zones and 0 <= zone_idx < len(ctrl.zones):
            zone = ctrl.zones[zone_idx]
            count = max(1, zone.leds_count)
            body = bytearray()
            body += struct.pack("<IH", zone_idx, count)
            for _ in range(count):
                body += _pack_color(rgb)
            payload = struct.pack("<I", len(body) + 4) + bytes(body)
            self._send_packet(ctrl.index, NET_PACKET_ID_RGBCONTROLLER_UPDATEZONELEDS, payload)
        else:
            count = max(1, len(ctrl.colors))
            body = bytearray()
            body += struct.pack("<H", count)
            for _ in range(count):
                body += _pack_color(rgb)
            payload = struct.pack("<I", len(body) + 4) + bytes(body)
            self._send_packet(ctrl.index, NET_PACKET_ID_RGBCONTROLLER_UPDATELEDS, payload)
