"""Direct ENE DDR5/DDR4 RGB RAM backend via the official signed PawnIO 2.x driver.

Controls ENE SMBus RGB memory modules (such as ADATA XPG Lancer Blade DDR5
AX5U6000C3016G, G.Skill Trident Z5, etc.) on AMD AM5/AM4 motherboards without
requiring OpenRGB or MSI Center:
  - Loads ONLY the official PawnIO 2.x library from Program Files\\PawnIO\\PawnIOLib.dll
  - Verifies the SHA-256 integrity of the signed AMD SmbusPIIX4.bin module
  - Acquires Windows' shared SMBus mutex (Global\\Access_SMBUS.HTP.Method)
  - Restores the previous PIIX4 SMBus port selection after every transaction
  - Writes ONLY volatile ENE registers (never touches SPD, flash, or address remap)
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import hashlib
import logging
from pathlib import Path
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

SMBUS_PIIX4_SHA256 = "91f9b4b1c39e3d399ce48477a89d8f6bd3e58a2241064a4daec3a1513dff56e5"
AMD_PIIX4_PCI_ID = 0x790B1022
ENE_SCAN_ADDRESSES = (0x71, 0x73, 0x70, 0x72, 0x74, 0x75, 0x76, 0x77)

ENE_REG_DEVICE_NAME = 0x1000
ENE_REG_LED_COUNT = 0x1C02
ENE_REG_COLORS_EFFECT = 0x8000
ENE_REG_DIRECT = 0x8020
ENE_REG_MODE = 0x8021
ENE_REG_SPEED = 0x8022
ENE_REG_APPLY = 0x80A0
ENE_REG_COLORS_DIRECT = 0x8100

ENE_EFFECT_MODES: dict[str, int] = {
    "Off": 0,
    "Steady": 1,
    "Breathing": 2,
    "Flashing": 3,
    "Spectrum Cycle": 4,
    "Rainbow": 5,
    "Chase Fade": 6,
    "Chase": 7,
    "Random Flicker": 8,
}

SUPPORTED_RAM_STYLES = list(ENE_EFFECT_MODES.keys())


def _find_pawnio_dll() -> Path | None:
    """Resolve official Program Files\\PawnIO\\PawnIOLib.dll via KnownFolder API."""
    if sys.platform != "win32":
        return None
    try:
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        ole32 = ctypes.WinDLL("ole32", use_last_error=True)

        class GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        # FOLDERID_ProgramFiles = {905e63b6-c1bf-494e-b29c-65b732d3d21a}
        fid = GUID(
            0x905E63B6,
            0xC1BF,
            0x494E,
            (ctypes.c_ubyte * 8)(0xB2, 0x9C, 0x65, 0xB7, 0x32, 0xD3, 0xD2, 0x1A),
        )
        shell32.SHGetKnownFolderPath.argtypes = [
            ctypes.POINTER(GUID), wintypes.DWORD, wintypes.HANDLE, ctypes.POINTER(wintypes.LPWSTR)
        ]
        shell32.SHGetKnownFolderPath.restype = ctypes.c_long
        ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]

        out_ptr = wintypes.LPWSTR()
        hr = shell32.SHGetKnownFolderPath(ctypes.byref(fid), 0, None, ctypes.byref(out_ptr))
        if hr == 0 and out_ptr.value:
            try:
                p = Path(out_ptr.value) / "PawnIO" / "PawnIOLib.dll"
                if p.is_file():
                    return p
            finally:
                ole32.CoTaskMemFree(out_ptr)
    except Exception:
        pass
    fallback = Path(r"C:\Program Files\PawnIO\PawnIOLib.dll")
    return fallback if fallback.is_file() else None


def _find_smbus_module() -> Path | None:
    """Locate the bundled signed SmbusPIIX4.bin module."""
    roots: list[Path] = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            roots.append(Path(meipass))
        roots.append(Path(sys.executable).resolve().parent)
    roots.append(Path(__file__).resolve().parent)
    roots.append(Path.cwd() / "bridge")

    for root in roots:
        for rel in ("assets/SmbusPIIX4.bin", "SmbusPIIX4.bin", "bridge/assets/SmbusPIIX4.bin"):
            cand = root / rel
            if cand.is_file():
                return cand
    return None


def is_pawnio_installed() -> bool:
    """Return True if PawnIO 2.x is installed on this Windows machine."""
    dll_path = _find_pawnio_dll()
    if dll_path is None:
        return False
    try:
        lib = ctypes.WinDLL(str(dll_path))
        lib.pawnio_version.argtypes = [ctypes.POINTER(wintypes.ULONG)]
        lib.pawnio_version.restype = ctypes.c_long
        ver = wintypes.ULONG(0)
        return lib.pawnio_version(ctypes.byref(ver)) >= 0 and (ver.value >> 16) == 2
    except Exception:
        return False


class _SmbusTransport:
    """Abstract ENE SMBus register transport (implemented by PawnIO or fake test double)."""

    def open(self) -> None:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    def read_reg(self, address: int, reg: int) -> int | None:
        raise NotImplementedError

    def write_reg(self, address: int, reg: int, value: int) -> bool:
        raise NotImplementedError

    def write_rgb_block(self, address: int, reg: int, r: int, g: int, b: int) -> bool:
        raise NotImplementedError

    def batch(self, fn: Any) -> Any:
        """Execute multiple SMBus ops under a single bus lock where supported."""
        return fn()


class _PawnIoPiix4Transport(_SmbusTransport):
    """AMD PIIX4 SMBus transport backed by official PawnIO 2.x + SmbusPIIX4.bin."""

    def __init__(self) -> None:
        self._lib: Any = None
        self._handle: int | None = None
        self._mutex: int | None = None
        self._lock = threading.RLock()
        self._smbus_lock_depth = 0

    def _call(self, name: bytes, inputs: list[int], expected_out: int) -> list[int] | None:
        assert self._lib is not None and self._handle is not None
        in_arr = (ctypes.c_uint64 * len(inputs))(*inputs) if inputs else None
        out_cap = max(1, expected_out)
        out_arr = (ctypes.c_uint64 * out_cap)()
        returned = ctypes.c_size_t(0)
        hr = self._lib.pawnio_execute(
            self._handle,
            name,
            in_arr,
            len(inputs),
            out_arr,
            expected_out,
            ctypes.byref(returned),
        )
        if hr < 0 or returned.value != expected_out:
            return None
        return [int(out_arr[i]) for i in range(expected_out)]

    def _with_smbus_lock(self, fn: Any) -> Any:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
        kernel32.ReleaseMutex.restype = wintypes.BOOL

        with self._lock:
            if self._smbus_lock_depth > 0:
                return fn()
            wait = kernel32.WaitForSingleObject(self._mutex, 300)
            if wait not in (0, 0x80):  # WAIT_OBJECT_0 or WAIT_ABANDONED
                raise BackendError("SMBus mutex busy or timed out")
            try:
                prev = self._call(b"ioctl_piix4_port_sel", [0], 1)
                if prev is None:
                    raise BackendError("PawnIO ioctl_piix4_port_sel(0) failed")
                self._smbus_lock_depth += 1
                try:
                    return fn()
                finally:
                    self._smbus_lock_depth -= 1
                    # Restore previous PIIX4 SMBus port selection
                    if self._call(b"ioctl_piix4_port_sel", [prev[0]], 1) is None:
                        self._call(b"ioctl_piix4_port_sel", [prev[0]], 1)
            finally:
                kernel32.ReleaseMutex(self._mutex)

    def batch(self, fn: Any) -> Any:
        return self._with_smbus_lock(fn)

    def open(self) -> None:
        self.close()
        if sys.platform != "win32":
            raise BackendError("PawnIO RAM backend is only supported on Windows.")

        dll_path = _find_pawnio_dll()
        if dll_path is None:
            raise BackendError(
                "PawnIO 2.x is not installed (expected C:\\Program Files\\PawnIO\\PawnIOLib.dll). "
                "Install from https://pawnio.eu or via: winget install namazso.PawnIO"
            )

        mod_path = _find_smbus_module()
        if mod_path is None:
            raise BackendError("Signed SmbusPIIX4.bin module is missing from bridge/assets/.")
        blob = mod_path.read_bytes()
        digest = hashlib.sha256(blob).hexdigest().lower()
        if digest != SMBUS_PIIX4_SHA256:
            raise BackendError(f"SmbusPIIX4.bin SHA-256 mismatch ({digest})")

        lib = ctypes.WinDLL(str(dll_path))
        lib.pawnio_version.argtypes = [ctypes.POINTER(wintypes.ULONG)]
        lib.pawnio_version.restype = ctypes.c_long
        lib.pawnio_open.argtypes = [ctypes.POINTER(wintypes.HANDLE)]
        lib.pawnio_open.restype = ctypes.c_long
        lib.pawnio_load.argtypes = [wintypes.HANDLE, ctypes.c_char_p, ctypes.c_size_t]
        lib.pawnio_load.restype = ctypes.c_long
        lib.pawnio_execute.argtypes = [
            wintypes.HANDLE,
            ctypes.c_char_p,
            ctypes.POINTER(ctypes.c_uint64),
            ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_uint64),
            ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_size_t),
        ]
        lib.pawnio_execute.restype = ctypes.c_long
        lib.pawnio_close.argtypes = [wintypes.HANDLE]
        lib.pawnio_close.restype = ctypes.c_long

        ver = wintypes.ULONG(0)
        if lib.pawnio_version(ctypes.byref(ver)) < 0 or (ver.value >> 16) != 2:
            raise BackendError("PawnIO 2.x driver is required.")

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexExW.argtypes = [
            ctypes.c_void_p, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD
        ]
        kernel32.CreateMutexExW.restype = wintypes.HANDLE
        # SYNCHRONIZE (0x00100000) | MUTEX_MODIFY_STATE (0x00000001)
        mutex = kernel32.CreateMutexExW(
            None, r"Global\Access_SMBUS.HTP.Method", 0, 0x00100001
        )
        if not mutex:
            raise BackendError(
                f"Failed to acquire shared SMBus mutex (WinError {ctypes.get_last_error()})"
            )

        handle = wintypes.HANDLE()
        hr_open = lib.pawnio_open(ctypes.byref(handle))
        if hr_open < 0:
            kernel32.CloseHandle(mutex)
            raise BackendError(
                f"pawnio_open failed (0x{hr_open & 0xFFFFFFFF:08X}) — run as Administrator or Windows Service."
            )

        hr_load = lib.pawnio_load(handle, blob, len(blob))
        if hr_load < 0:
            lib.pawnio_close(handle)
            kernel32.CloseHandle(mutex)
            raise BackendError(f"pawnio_load(SmbusPIIX4.bin) failed (0x{hr_load & 0xFFFFFFFF:08X})")

        self._lib = lib
        self._handle = int(handle.value)
        self._mutex = int(mutex)

        ident = self._call(b"ioctl_identity", [], 3)
        if ident is None or (ident[2] & 0xFFFFFFFF) != AMD_PIIX4_PCI_ID:
            self.close()
            raise BackendError("AMD PIIX4 SMBus controller (1022:790B) not detected")

    def close(self) -> None:
        with self._lock:
            if self._handle is not None and self._lib is not None:
                try:
                    self._lib.pawnio_close(self._handle)
                except Exception:
                    pass
                self._handle = None
            if self._mutex is not None:
                try:
                    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
                    kernel32.CloseHandle(self._mutex)
                except Exception:
                    pass
                self._mutex = None

    def _select_unlocked(self, address: int, reg: int) -> bool:
        swapped = ((reg & 0xFF) << 8) | ((reg >> 8) & 0xFF)
        in_vec = [address, 0, 0, 3, swapped, 0, 0, 0, 0]
        return self._call(b"ioctl_smbus_xfer", in_vec, 0) is not None

    def read_reg(self, address: int, reg: int) -> int | None:
        def _op() -> int | None:
            if not self._select_unlocked(address, reg):
                return None
            out = self._call(b"ioctl_smbus_xfer", [address, 1, 0x81, 2, 0, 0, 0, 0, 0], 1)
            if out is None or out[0] > 255:
                return None
            return out[0]

        return self._with_smbus_lock(_op)

    def write_reg(self, address: int, reg: int, value: int) -> bool:
        def _op() -> bool:
            if not self._select_unlocked(address, reg):
                return False
            return (
                self._call(
                    b"ioctl_smbus_xfer",
                    [address, 0, 1, 2, value & 0xFF, 0, 0, 0, 0],
                    0,
                )
                is not None
            )

        return bool(self._with_smbus_lock(_op))

    def write_rgb_block(self, address: int, reg: int, r: int, g: int, b: int) -> bool:
        def _op() -> bool:
            if not self._select_unlocked(address, reg):
                return False
            # ENE V2 wire order is R, B, G in a 3-byte SMBus block write
            word = 3 | ((r & 0xFF) << 8) | ((b & 0xFF) << 16) | ((g & 0xFF) << 24)
            return (
                self._call(
                    b"ioctl_smbus_xfer",
                    [address, 0, 3, 5, word, 0, 0, 0, 0],
                    0,
                )
                is not None
            )

        return bool(self._with_smbus_lock(_op))


@dataclass
class _RamStickState:
    address: int
    device_name: str
    led_count: int
    is_on: bool = True
    rgb: tuple[int, int, int] = (255, 255, 255)
    style: str = "Steady"
    brightness: int = 5
    speed: int = 1


class PawnIoRamBackend(MysticLightBackend):
    """Controls ENE DDR5/DDR4 RGB RAM sticks directly via PawnIO 2.x SMBus."""

    backend_name = "pawnio_ram"

    def __init__(
        self,
        transport: _SmbusTransport | None = None,
        brightness_scale_provider: Any = None,
    ) -> None:
        super().__init__()
        self._transport = transport or _PawnIoPiix4Transport()
        self._brightness_scale_provider = brightness_scale_provider or (lambda: 100)
        self._lock = threading.RLock()
        self._sticks: list[_RamStickState] = []

    def _probe_stick(self, address: int) -> _RamStickState | None:
        chars: list[int] = []
        for i in range(16):
            val = self._transport.read_reg(address, ENE_REG_DEVICE_NAME + i)
            if val is None:
                return None
            if val == 0:
                break
            chars.append(val)
        name = bytes(chars).decode("ascii", errors="ignore").strip()
        if not name.startswith(("AUDA", "AUMA")):
            return None
        led_count = self._transport.read_reg(address, ENE_REG_LED_COUNT)
        if led_count is None or not (1 <= led_count <= 20):
            led_count = 8
        # Read initial RGB from direct buffer if present
        r = self._transport.read_reg(address, ENE_REG_COLORS_DIRECT) or 255
        b = self._transport.read_reg(address, ENE_REG_COLORS_DIRECT + 1) or 255
        g = self._transport.read_reg(address, ENE_REG_COLORS_DIRECT + 2) or 255
        return _RamStickState(
            address=address,
            device_name=name,
            led_count=led_count,
            is_on=(r, g, b) != (0, 0, 0),
            rgb=(r, g, b),
            style="Steady" if (r, g, b) != (0, 0, 0) else "Off",
        )

    def initialize(self) -> None:
        with self._lock:
            self._transport.open()
            sticks: list[_RamStickState] = []
            # Retry briefly during early Windows boot in case SMBus/LEDKeeper2 holds the bus
            for attempt in range(3):
                sticks = []
                for addr in ENE_SCAN_ADDRESSES:
                    try:
                        stick = self._probe_stick(addr)
                    except Exception:
                        continue
                    if stick is not None:
                        sticks.append(stick)
                if sticks:
                    break
                if attempt < 2:
                    time.sleep(0.5)
            if not sticks:
                self._transport.close()
                raise BackendError("No ENE RGB DDR5/DDR4 RAM modules found on SMBus 0x70-0x77")
            self._sticks = sticks
            _LOGGER.info(
                "Initialized PawnIO ENE RAM backend: %s",
                [(hex(s.address), s.device_name, s.led_count) for s in self._sticks],
            )
            for dev in self._build_devices():
                for led in dev.leds:
                    if led.is_on:
                        self._remember_active_state(dev.id, led)

    def close(self) -> None:
        with self._lock:
            self._transport.close()

    def _build_devices(self) -> list[DeviceState]:
        if not self._sticks:
            return []
        first = self._sticks[0]
        any_on = any(s.is_on for s in self._sticks)
        leds: list[LedState] = [
            LedState(
                index=0,
                name="All RAM",
                is_on=any_on,
                rgb=first.rgb,
                style=first.style if any_on else "Off",
                styles=list(SUPPORTED_RAM_STYLES),
                brightness=first.brightness,
                max_brightness=5,
                speed=first.speed,
                max_speed=4,
            )
        ]
        for idx, stick in enumerate(self._sticks, start=1):
            leds.append(
                LedState(
                    index=idx,
                    name=f"RAM Stick {idx} (0x{stick.address:02X})",
                    is_on=stick.is_on,
                    rgb=stick.rgb,
                    style=stick.style,
                    styles=list(SUPPORTED_RAM_STYLES),
                    brightness=stick.brightness,
                    max_brightness=5,
                    speed=stick.speed,
                    max_speed=4,
                )
            )
        return [DeviceState(id="ENE_DRAM", name="DDR5 RGB RAM", leds=leds)]

    def refresh(self) -> list[DeviceState]:
        with self._lock:
            return self._build_devices()

    def get_devices(self) -> list[DeviceState]:
        with self._lock:
            return self._build_devices()

    def _write_stick_hardware(self, stick: _RamStickState) -> None:
        def _do_write() -> None:
            try:
                ram_scale_pct = max(10, min(100, int(self._brightness_scale_provider())))
            except Exception:
                ram_scale_pct = 100
            scale = max(0.0, min(1.0, (stick.brightness / 5.0) * (ram_scale_pct / 100.0)))
            if not stick.is_on or stick.style.strip().lower() in OFF_STYLE_NAMES:
                r, g, b = 0, 0, 0
                if not self._transport.write_reg(stick.address, ENE_REG_DIRECT, 1):
                    raise BackendError(f"Failed to set direct mode on RAM 0x{stick.address:02X}")
                self._transport.write_reg(stick.address, ENE_REG_APPLY, 1)
                for led in range(stick.led_count):
                    if not self._transport.write_rgb_block(
                        stick.address, ENE_REG_COLORS_DIRECT + 3 * led, r, g, b
                    ):
                        raise BackendError(f"Failed to write LED {led} on RAM 0x{stick.address:02X}")
                return

            r = round(stick.rgb[0] * scale)
            g = round(stick.rgb[1] * scale)
            b = round(stick.rgb[2] * scale)

            if stick.style == "Steady":
                if not self._transport.write_reg(stick.address, ENE_REG_DIRECT, 1):
                    raise BackendError(f"Failed to set direct mode on RAM 0x{stick.address:02X}")
                self._transport.write_reg(stick.address, ENE_REG_APPLY, 1)
                for led in range(stick.led_count):
                    if not self._transport.write_rgb_block(
                        stick.address, ENE_REG_COLORS_DIRECT + 3 * led, r, g, b
                    ):
                        raise BackendError(f"Failed to write LED {led} on RAM 0x{stick.address:02X}")
            else:
                mode_id = ENE_EFFECT_MODES.get(stick.style, 1)
                # Volatile hardware effect mode (never writes flash)
                self._transport.write_reg(stick.address, ENE_REG_DIRECT, 0)
                self._transport.write_reg(stick.address, ENE_REG_MODE, mode_id)
                self._transport.write_reg(stick.address, ENE_REG_SPEED, max(0, min(4, stick.speed)))
                for led in range(stick.led_count):
                    self._transport.write_rgb_block(
                        stick.address, ENE_REG_COLORS_EFFECT + 3 * led, r, g, b
                    )
                self._transport.write_reg(stick.address, ENE_REG_APPLY, 1)

        self._transport.batch(_do_write)

    def _apply_to_stick(
        self,
        stick: _RamStickState,
        current_led: LedState,
        *,
        state: str | None = None,
        rgb: tuple[int, int, int] | None = None,
        style: str | None = None,
        brightness: int | None = None,
        brightness_pct: float | None = None,
        speed: int | None = None,
    ) -> None:
        if state == "off":
            self._remember_active_state("ENE_DRAM", current_led)
            stick.is_on = False
            stick.style = "Off"
            self._write_stick_hardware(stick)
            return

        saved = self._saved_states.get(("ENE_DRAM", current_led.index), SavedZoneState())
        if style is not None:
            lower_map = {k.lower(): k for k in ENE_EFFECT_MODES}
            # Map common MSI motherboard style names cleanly onto ENE RAM modes
            aliases = {
                "wave": "Rainbow",
                "rainbow wave": "Rainbow",
                "color ring": "Spectrum Cycle",
                "rainbow ring": "Spectrum Cycle",
                "meteor": "Chase",
                "rainbow meteor": "Chase Fade",
                "lightning": "Flashing",
                "flame": "Breathing",
                "godlike": "Rainbow",
            }
            resolved = lower_map.get(style.lower()) or aliases.get(style.lower())
            if resolved is None:
                resolved = "Steady"
            stick.style = resolved
        elif stick.style.strip().lower() in OFF_STYLE_NAMES:
            stick.style = saved.style or pick_default_on_style(SUPPORTED_RAM_STYLES) or "Steady"

        if rgb is not None:
            stick.rgb = rgb
        elif state == "on" and stick.rgb == (0, 0, 0):
            stick.rgb = saved.rgb

        target_bright = self._resolve_target_brightness(current_led, brightness, brightness_pct)
        if target_bright is not None:
            stick.brightness = target_bright
        elif state == "on" and stick.brightness == 0:
            stick.brightness = saved.brightness if saved.brightness is not None else 5

        if speed is not None:
            stick.speed = max(0, min(4, int(speed)))

        stick.is_on = stick.style.strip().lower() not in OFF_STYLE_NAMES and stick.brightness > 0
        self._write_stick_hardware(stick)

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
        if device_id != "ENE_DRAM":
            raise KeyError(f"Unknown device: {device_id}")
        with self._lock:
            dev = self._build_devices()[0]
            leds_by_idx = {l.index: l for l in dev.leds}
            if led_index not in leds_by_idx:
                raise KeyError(f"Unknown RAM LED index {led_index}")

            if led_index == 0:
                for idx, stick in enumerate(self._sticks, start=1):
                    self._apply_to_stick(
                        stick,
                        leds_by_idx[idx],
                        state=state,
                        rgb=rgb,
                        style=style,
                        brightness=brightness,
                        brightness_pct=brightness_pct,
                        speed=speed,
                    )
            else:
                stick = self._sticks[led_index - 1]
                self._apply_to_stick(
                    stick,
                    leds_by_idx[led_index],
                    state=state,
                    rgb=rgb,
                    style=style,
                    brightness=brightness,
                    brightness_pct=brightness_pct,
                    speed=speed,
                )

            updated_dev = self._build_devices()[0]
            updated_led = next(l for l in updated_dev.leds if l.index == led_index)
            if updated_led.is_on:
                self._remember_active_state("ENE_DRAM", updated_led)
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
        if device_id is not None and device_id != "ENE_DRAM":
            raise KeyError(f"Unknown device: {device_id}")
        self.set_led(
            "ENE_DRAM",
            0,
            state=state,
            rgb=rgb,
            style=style,
            brightness=brightness,
            brightness_pct=brightness_pct,
            speed=speed,
        )
        return self.get_devices()
