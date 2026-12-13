"""Zero-dependency Direct USB HID backend for MSI 800-series Mystic Light boards.

Supports modern MSI 800-series motherboards (AMD X870/X870E/B850/B840 and Intel
Z890/B860) exposing USB HID VID 0x0DB0 / PID 0x0076 via Feature Report 0x50
(290 bytes, 18 x 16-byte zone records + 1 store flag byte).

Works on BOTH Windows (via native hid.dll / setupapi.dll / kernel32.dll) and
Linux (via /dev/hidraw* HIDIOCGFEATURE / HIDIOCSFEATURE) with:
  - ZERO external Python packages
  - ZERO Administrator / root privileges required on Windows
  - ZERO NVRAM wear (store byte is always kept 0 by default)
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import glob
import logging
import os
import sys
import threading
import time
from typing import Any

from models import (
    OFF_STYLE_NAMES,
    BackendError,
    DeviceState,
    LedState,
    MysticLightBackend,
    SavedZoneState,
    pick_default_on_style,
)

_LOGGER = logging.getLogger(__name__)

MSI_800_VID = 0x0DB0
MSI_800_PID = 0x0076
REPORT_0X50_ID = 0x50
REPORT_0X50_SIZE = 290
NUM_SLOTS = 18
SLOT_SIZE = 16
SELECT_ALL_SLOT = 17
MIN_WRITE_INTERVAL_S = 0.01

SLOT_NAMES: dict[int, str] = {
    0: "JARGB_V2_1",
    1: "JARGB_V2_2",
    2: "JARGB_V2_3",
    3: "JAF (EZ-Conn)",
    4: "JPIPE1",
    5: "JPIPE2",
    6: "JPIPE3",
    7: "JPIPE4",
    8: "JPIPE5",
    9: "JRGB1",
    10: "JRGB2",
    11: "Onboard 1",
    12: "Onboard 2",
    13: "Onboard 3",
    14: "Onboard 4",
    15: "Onboard 5",
    16: "Onboard 6",
    17: "All Sync",
}

# Fallback zones if all slots read as 0x00 (e.g. lights turned completely off before startup)
DEFAULT_EXPOSED_SLOTS = (17, 0, 1, 2, 3, 9)

# Mapping between human-friendly style names and (mode_id, color_selection_user)
STYLE_TO_MODE: dict[str, tuple[int, bool]] = {
    "Off": (0, True),
    "Steady": (2, True),
    "Breathing": (4, True),
    "Wave": (1, True),
    "Rainbow Wave": (1, False),
    "Flame": (3, True),
    "Color Ring": (5, True),
    "Rainbow Ring": (5, False),
    "Lightning": (6, True),
    "Recreation": (7, True),
    "Meteor": (8, True),
    "Rainbow Meteor": (8, False),
    "GodLike": (10, False),
}

MODE_ID_TO_STYLE_USER: dict[int, str] = {
    0: "Off",
    1: "Wave",
    2: "Steady",
    3: "Flame",
    4: "Breathing",
    5: "Color Ring",
    6: "Lightning",
    7: "Recreation",
    8: "Meteor",
    9: "Steady",
    10: "GodLike",
}

MODE_ID_TO_STYLE_RAINBOW: dict[int, str] = {
    0: "Off",
    1: "Rainbow Wave",
    2: "Steady",
    3: "Flame",
    4: "Breathing",
    5: "Rainbow Ring",
    6: "Lightning",
    7: "Recreation",
    8: "Rainbow Meteor",
    9: "Steady",
    10: "GodLike",
}

SUPPORTED_STYLES = list(STYLE_TO_MODE.keys())


@dataclass
class ZoneRecord:
    """Decoded 16-byte zone record inside MSI 800-series Feature Report 0x50."""

    mode: int = 0
    color1: tuple[int, int, int] = (255, 255, 255)
    color2: tuple[int, int, int] = (255, 255, 255)
    color3: tuple[int, int, int] = (255, 255, 255)
    color4: tuple[int, int, int] = (255, 255, 255)
    option1: int = 0
    select_all: bool = False
    direction_inward: bool = False
    color_selection_user: bool = True
    brightness: int = 5
    speed: int = 1
    cycle_num: int = 30

    @classmethod
    def from_bytes(cls, raw: bytes) -> ZoneRecord:
        if len(raw) != SLOT_SIZE:
            raise ValueError(f"Expected {SLOT_SIZE} bytes, got {len(raw)}")
        opt2 = raw[14]
        return cls(
            mode=raw[0],
            color1=(raw[1], raw[2], raw[3]),
            color2=(raw[4], raw[5], raw[6]),
            color3=(raw[7], raw[8], raw[9]),
            color4=(raw[10], raw[11], raw[12]),
            option1=raw[13],
            select_all=bool(opt2 & 0x80),
            direction_inward=bool(opt2 & 0x40),
            color_selection_user=bool(opt2 & 0x20),
            brightness=(opt2 >> 2) & 0x07,
            speed=opt2 & 0x03,
            cycle_num=raw[15],
        )

    def to_bytes(self) -> bytes:
        mode = max(0, min(10, int(self.mode)))
        brightness = max(0, min(5, int(self.brightness)))
        speed = max(0, min(2, int(self.speed)))
        opt2 = (
            ((1 if self.select_all else 0) << 7)
            | ((1 if self.direction_inward else 0) << 6)
            | ((1 if self.color_selection_user else 0) << 5)
            | (brightness << 2)
            | speed
        )
        return bytes(
            [
                mode,
                self.color1[0], self.color1[1], self.color1[2],
                self.color2[0], self.color2[1], self.color2[2],
                self.color3[0], self.color3[1], self.color3[2],
                self.color4[0], self.color4[1], self.color4[2],
                self.option1 & 0xFF,
                opt2 & 0xFF,
                self.cycle_num & 0xFF,
            ]
        )

    def is_populated(self) -> bool:
        return any(b != 0 for b in self.to_bytes())

    def style_name(self) -> str:
        if self.color_selection_user:
            return MODE_ID_TO_STYLE_USER.get(self.mode, "Steady")
        return MODE_ID_TO_STYLE_RAINBOW.get(self.mode, "Rainbow Wave")


def parse_report_0x50(data: bytes) -> list[ZoneRecord]:
    """Parse a 290-byte Report 0x50 buffer into 18 ZoneRecords."""
    if len(data) < REPORT_0X50_SIZE:
        raise ValueError(f"Report 0x50 must be {REPORT_0X50_SIZE} bytes, got {len(data)}")
    if data[0] != REPORT_0X50_ID:
        raise ValueError(f"Unexpected report ID 0x{data[0]:02x} (expected 0x50)")
    records: list[ZoneRecord] = []
    for i in range(NUM_SLOTS):
        start = 1 + i * SLOT_SIZE
        records.append(ZoneRecord.from_bytes(data[start : start + SLOT_SIZE]))
    return records


def build_report_0x50(records: list[ZoneRecord], store: bool = False) -> bytes:
    """Serialize 18 ZoneRecords into a 290-byte Feature Report 0x50."""
    if len(records) != NUM_SLOTS:
        raise ValueError(f"Expected {NUM_SLOTS} records, got {len(records)}")
    out = bytearray([REPORT_0X50_ID])
    for rec in records:
        out.extend(rec.to_bytes())
    out.append(1 if store else 0)
    return bytes(out)


class _HidTransport:
    """Cross-platform minimal HID Feature Report transport (Windows + Linux)."""

    def open(self, vid: int, pid: int) -> None:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    def get_feature(self, report_id: int, size: int) -> bytes:
        raise NotImplementedError

    def set_feature(self, data: bytes) -> None:
        raise NotImplementedError


class _WindowsHidTransport(_HidTransport):
    """Native Win32 SetupAPI + hid.dll Feature Report transport."""

    def __init__(self) -> None:
        from ctypes import wintypes

        self._setupapi = ctypes.WinDLL("setupapi", use_last_error=True)
        self._hid = ctypes.WinDLL("hid", use_last_error=True)
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class _GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        class _SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("InterfaceClassGuid", _GUID),
                ("Flags", wintypes.DWORD),
                ("Reserved", ctypes.c_void_p),
            ]

        self._GUID = _GUID
        self._SP_DEVICE_INTERFACE_DATA = _SP_DEVICE_INTERFACE_DATA

        self._hid.HidD_GetHidGuid.argtypes = [ctypes.POINTER(_GUID)]
        self._hid.HidD_GetFeature.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.ULONG]
        self._hid.HidD_GetFeature.restype = wintypes.BOOLEAN
        self._hid.HidD_SetFeature.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.ULONG]
        self._hid.HidD_SetFeature.restype = wintypes.BOOLEAN

        self._setupapi.SetupDiGetClassDevsW.argtypes = [
            ctypes.POINTER(_GUID),
            wintypes.LPCWSTR,
            wintypes.HWND,
            wintypes.DWORD,
        ]
        self._setupapi.SetupDiGetClassDevsW.restype = ctypes.c_void_p
        self._setupapi.SetupDiEnumDeviceInterfaces.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(_GUID),
            wintypes.DWORD,
            ctypes.POINTER(_SP_DEVICE_INTERFACE_DATA),
        ]
        self._setupapi.SetupDiEnumDeviceInterfaces.restype = wintypes.BOOL
        self._setupapi.SetupDiGetDeviceInterfaceDetailW.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_SP_DEVICE_INTERFACE_DATA),
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
        ]
        self._setupapi.SetupDiGetDeviceInterfaceDetailW.restype = wintypes.BOOL
        self._setupapi.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]

        self._kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
        ]
        self._kernel32.CreateFileW.restype = ctypes.c_void_p
        self._kernel32.CloseHandle.argtypes = [ctypes.c_void_p]

        self._handle: int | None = None
        self.device_path: str | None = None

    def _find_paths(self, vid: int, pid: int) -> list[str]:
        from ctypes import wintypes

        needle_v = f"vid_{vid:04x}"
        needle_p = f"pid_{pid:04x}"
        hid_guid = self._GUID()
        self._hid.HidD_GetHidGuid(ctypes.byref(hid_guid))
        hdev = self._setupapi.SetupDiGetClassDevsW(
            ctypes.byref(hid_guid), None, None, 0x02 | 0x10
        )
        if not hdev or hdev == ctypes.c_void_p(-1).value:
            return []
        paths: list[str] = []
        detail_cb_size = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
        try:
            idx = 0
            did = self._SP_DEVICE_INTERFACE_DATA()
            did.cbSize = ctypes.sizeof(self._SP_DEVICE_INTERFACE_DATA)
            while self._setupapi.SetupDiEnumDeviceInterfaces(
                hdev, None, ctypes.byref(hid_guid), idx, ctypes.byref(did)
            ):
                req = wintypes.DWORD(0)
                self._setupapi.SetupDiGetDeviceInterfaceDetailW(
                    hdev, ctypes.byref(did), None, 0, ctypes.byref(req), None
                )
                if req.value > 0:
                    buf = ctypes.create_string_buffer(req.value)
                    ctypes.cast(buf, ctypes.POINTER(wintypes.DWORD))[0] = detail_cb_size
                    if self._setupapi.SetupDiGetDeviceInterfaceDetailW(
                        hdev, ctypes.byref(did), buf, req.value, None, None
                    ):
                        path = ctypes.wstring_at(ctypes.addressof(buf) + 4)
                        low = path.lower()
                        if needle_v in low and needle_p in low:
                            paths.append(path)
                idx += 1
        finally:
            self._setupapi.SetupDiDestroyDeviceInfoList(hdev)
        return paths

    def open(self, vid: int, pid: int) -> None:
        self.close()
        paths = self._find_paths(vid, pid)
        if not paths:
            raise BackendError(
                f"No MSI 800-series Mystic Light HID device found (VID=0x{vid:04X}, PID=0x{pid:04X})."
            )
        invalid = ctypes.c_void_p(-1).value
        last_err = 0
        for path in paths:
            h = self._kernel32.CreateFileW(
                path,
                0x80000000 | 0x40000000,  # GENERIC_READ | GENERIC_WRITE
                0x00000001 | 0x00000002,  # FILE_SHARE_READ | FILE_SHARE_WRITE
                None,
                3,  # OPEN_EXISTING
                0,
                None,
            )
            if h and h != invalid:
                self._handle = h
                self.device_path = path
                return
            last_err = ctypes.get_last_error()
        raise BackendError(
            f"Found MSI HID device ({paths[0]}), but failed to open handle (WinError {last_err})."
        )

    def close(self) -> None:
        if self._handle is not None:
            try:
                self._kernel32.CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = None

    def get_feature(self, report_id: int, size: int) -> bytes:
        if self._handle is None:
            raise BackendError("HID device handle is not open")
        buf = (ctypes.c_ubyte * size)()
        buf[0] = report_id & 0xFF
        if not self._hid.HidD_GetFeature(self._handle, buf, size):
            err = ctypes.get_last_error()
            raise BackendError(f"HidD_GetFeature(0x{report_id:02X}) failed (WinError {err})")
        return bytes(buf)

    def set_feature(self, data: bytes) -> None:
        if self._handle is None:
            raise BackendError("HID device handle is not open")
        buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
        if not self._hid.HidD_SetFeature(self._handle, buf, len(data)):
            err = ctypes.get_last_error()
            raise BackendError(f"HidD_SetFeature(0x{data[0]:02X}) failed (WinError {err})")


class _LinuxHidrawTransport(_HidTransport):
    """Native Linux /dev/hidraw* Feature Report transport (zero external packages)."""

    def __init__(self) -> None:
        self._fd: int | None = None
        self.device_path: str | None = None

    @staticmethod
    def _ioctl_num(direction: int, length: int, nr: int) -> int:
        # _IOC(dir, 'H', nr, size) on standard Linux
        return (direction << 30) | (length << 16) | (ord("H") << 8) | nr

    def _find_hidraw(self, vid: int, pid: int) -> str | None:
        target = f"0003:{vid:08X}:{pid:08X}".upper()
        for uevent in sorted(glob.glob("/sys/class/hidraw/hidraw*/device/uevent")):
            try:
                text = open(uevent, encoding="utf-8").read().upper()
            except OSError:
                continue
            if f"HID_ID={target}" in text or f":{vid:04X}:" in text and f":{pid:04X}" in text:
                name = uevent.split("/")[4]
                return f"/dev/{name}"
        return None

    def open(self, vid: int, pid: int) -> None:
        self.close()
        path = self._find_hidraw(vid, pid)
        if not path:
            raise BackendError(
                f"No /dev/hidraw* device found for MSI VID=0x{vid:04X} PID=0x{pid:04X}."
            )
        try:
            self._fd = os.open(path, os.O_RDWR)
            self.device_path = path
        except OSError as err:
            raise BackendError(
                f"Failed to open {path}: {err} (add a udev rule or run with hidraw permissions)"
            ) from err

    def close(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None

    def get_feature(self, report_id: int, size: int) -> bytes:
        import fcntl

        if self._fd is None:
            raise BackendError("hidraw device is not open")
        buf = bytearray(size)
        buf[0] = report_id & 0xFF
        # HIDIOCGFEATURE(len) = _IOC(_IOC_WRITE|_IOC_READ, 'H', 0x07, len)
        req = self._ioctl_num(3, size, 0x07)
        fcntl.ioctl(self._fd, req, buf, True)
        return bytes(buf)

    def set_feature(self, data: bytes) -> None:
        import fcntl

        if self._fd is None:
            raise BackendError("hidraw device is not open")
        buf = bytearray(data)
        # HIDIOCSFEATURE(len) = _IOC(_IOC_WRITE|_IOC_READ, 'H', 0x06, len)
        req = self._ioctl_num(3, len(buf), 0x06)
        fcntl.ioctl(self._fd, req, buf, True)


class MsiHid800Backend(MysticLightBackend):
    """Direct USB HID backend for MSI 800-series motherboards (0DB0:0076)."""

    backend_name = "hid"

    def __init__(
        self,
        vid: int = MSI_800_VID,
        pid: int = MSI_800_PID,
        persist_flash: bool = False,
        transport: _HidTransport | None = None,
    ) -> None:
        super().__init__()
        self._vid = vid
        self._pid = pid
        self._persist_flash = persist_flash
        self._lock = threading.RLock()
        self._last_write = 0.0
        self._active_slots: list[int] = list(DEFAULT_EXPOSED_SLOTS)

        if transport is not None:
            self._transport = transport
        elif sys.platform == "win32":
            self._transport = _WindowsHidTransport()
        elif sys.platform.startswith("linux"):
            self._transport = _LinuxHidrawTransport()
        else:
            raise BackendError(f"Direct HID backend is not supported on {sys.platform}")

    def initialize(self) -> None:
        with self._lock:
            self._transport.open(self._vid, self._pid)
            raw = self._transport.get_feature(REPORT_0X50_ID, REPORT_0X50_SIZE)
            records = parse_report_0x50(raw)

            populated = [i for i, rec in enumerate(records) if rec.is_populated()]
            if populated:
                # Put SelectAll (17) first if present so it appears at the top in HA
                ordered = ([SELECT_ALL_SLOT] if SELECT_ALL_SLOT in populated else []) + [
                    i for i in populated if i != SELECT_ALL_SLOT
                ]
                self._active_slots = ordered
            else:
                self._active_slots = list(DEFAULT_EXPOSED_SLOTS)

            # Ensure All Sync is always available
            if SELECT_ALL_SLOT not in self._active_slots:
                self._active_slots.insert(0, SELECT_ALL_SLOT)

            _LOGGER.info(
                "Initialized direct MSI 800-series HID backend (0x%04X:0x%04X), active slots: %s",
                self._vid,
                self._pid,
                [(s, SLOT_NAMES.get(s, f"Zone {s}")) for s in self._active_slots],
            )
            # Seed saved states from current hardware state
            for dev in self._records_to_devices(records):
                for led in dev.leds:
                    if led.is_on:
                        self._remember_active_state(dev.id, led)

    def close(self) -> None:
        with self._lock:
            self._transport.close()

    def _read_records(self) -> list[ZoneRecord]:
        raw = self._transport.get_feature(REPORT_0X50_ID, REPORT_0X50_SIZE)
        return parse_report_0x50(raw)

    def _write_records(self, records: list[ZoneRecord]) -> None:
        elapsed = time.monotonic() - self._last_write
        if elapsed < MIN_WRITE_INTERVAL_S:
            time.sleep(MIN_WRITE_INTERVAL_S - elapsed)
        payload = build_report_0x50(records, store=self._persist_flash)
        self._transport.set_feature(payload)
        self._last_write = time.monotonic()

    def _records_to_devices(self, records: list[ZoneRecord]) -> list[DeviceState]:
        leds: list[LedState] = []
        for slot in self._active_slots:
            rec = records[slot]
            style = rec.style_name()
            is_on = rec.mode != 0 and rec.brightness > 0
            leds.append(
                LedState(
                    index=slot,
                    name=SLOT_NAMES.get(slot, f"Zone {slot}"),
                    is_on=is_on,
                    rgb=rec.color1,
                    style=style,
                    styles=list(SUPPORTED_STYLES),
                    brightness=rec.brightness,
                    max_brightness=5,
                    speed=rec.speed,
                    max_speed=2,
                )
            )
        board_name = (
            self.board_model
            if "msi" in self.board_model.lower()
            else f"MSI {self.board_model}"
        )
        return [DeviceState(id="MSI_MB", name=board_name, leds=leds)]

    def refresh(self) -> list[DeviceState]:
        with self._lock:
            return self._records_to_devices(self._read_records())

    def get_devices(self) -> list[DeviceState]:
        with self._lock:
            return self._records_to_devices(self._read_records())

    def _apply_update_to_record(
        self,
        rec: ZoneRecord,
        current_led: LedState,
        device_id: str,
        *,
        state: str | None = None,
        rgb: tuple[int, int, int] | None = None,
        style: str | None = None,
        brightness: int | None = None,
        brightness_pct: float | None = None,
        speed: int | None = None,
    ) -> None:
        if state == "off":
            self._remember_active_state(device_id, current_led)
            rec.mode = 0
            return

        saved = self._saved_states.get((device_id, current_led.index), SavedZoneState())

        target_style = style
        if target_style is None and rec.mode == 0:
            target_style = saved.style or pick_default_on_style(SUPPORTED_STYLES) or "Steady"

        if target_style is not None:
            lower_map = {k.lower(): v for k, v in STYLE_TO_MODE.items()}
            if target_style.lower() in lower_map:
                mode_id, user_color = lower_map[target_style.lower()]
                rec.mode = mode_id
                rec.color_selection_user = user_color
            else:
                raise ValueError(
                    f"Unsupported style {target_style!r}; supported: {SUPPORTED_STYLES}"
                )

        target_rgb = rgb
        if target_rgb is None and state == "on" and rec.color1 == (0, 0, 0):
            target_rgb = saved.rgb
        if target_rgb is not None:
            rec.color1 = target_rgb
            rec.color2 = target_rgb
            rec.color3 = target_rgb
            rec.color4 = target_rgb
            if style is None:
                rec.color_selection_user = True

        target_bright = self._resolve_target_brightness(current_led, brightness, brightness_pct)
        if target_bright is not None:
            rec.brightness = target_bright
        elif state == "on" and rec.brightness == 0:
            rec.brightness = saved.brightness if saved.brightness is not None else 5

        if speed is not None:
            rec.speed = max(0, min(2, int(speed)))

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
        if device_id != "MSI_MB":
            raise KeyError(f"Unknown device: {device_id}")
        if led_index not in self._active_slots:
            raise KeyError(f"Unknown LED index {led_index} on {device_id}")

        with self._lock:
            records = self._read_records()
            devices = self._records_to_devices(records)
            leds_by_idx = {l.index: l for l in devices[0].leds}
            current_led = leds_by_idx[led_index]

            if led_index == SELECT_ALL_SLOT:
                # Sync every active zone + SelectAll slot together
                for slot in self._active_slots:
                    records[slot].select_all = True
                    self._apply_update_to_record(
                        records[slot],
                        leds_by_idx[slot],
                        device_id,
                        state=state,
                        rgb=rgb,
                        style=style,
                        brightness=brightness,
                        brightness_pct=brightness_pct,
                        speed=speed,
                    )
            else:
                # Independent per-zone control: clear select_all so board honors per-header settings
                for slot in self._active_slots:
                    records[slot].select_all = False
                self._apply_update_to_record(
                    records[led_index],
                    current_led,
                    device_id,
                    state=state,
                    rgb=rgb,
                    style=style,
                    brightness=brightness,
                    brightness_pct=brightness_pct,
                    speed=speed,
                )

            self._write_records(records)
            updated_records = self._read_records()
            updated_dev = self._records_to_devices(updated_records)[0]
            updated_led = next(l for l in updated_dev.leds if l.index == led_index)
            if updated_led.is_on:
                self._remember_active_state(device_id, updated_led)
            return updated_led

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
        if device_id is not None and device_id != "MSI_MB":
            raise KeyError(f"Unknown device: {device_id}")
        self.set_led(
            "MSI_MB",
            SELECT_ALL_SLOT,
            state=state,
            rgb=rgb,
            style=style,
            brightness=brightness,
            brightness_pct=brightness_pct,
            speed=speed,
        )
        return self.get_devices()
