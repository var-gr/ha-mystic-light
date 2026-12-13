"""Official MSI Mystic Light SDK (MysticLight_SDK_x64.dll) backend for Windows."""

from __future__ import annotations

import concurrent.futures
import ctypes
import logging
import os
from pathlib import Path
import platform
import queue
import sys
import threading
import urllib.request
import zipfile
from typing import Any, Callable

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

MSI_SDK_DOWNLOAD_URL = "https://download.msi.com/uti_exe/Mystic_light_SDK.zip"

MLAPI_OK = 0
MLAPI_ERROR = -1
MLAPI_TIMEOUT = -2
MLAPI_NO_IMPLEMENTED = -3
MLAPI_NOT_INITIALIZED = -4
MLAPI_INVALID_ARGUMENT = -101
MLAPI_DEVICE_NOT_FOUND = -102
MLAPI_NOT_SUPPORTED = -103

STATUS_DESCRIPTIONS = {
    MLAPI_OK: "MLAPI_OK",
    MLAPI_ERROR: "MLAPI_ERROR (Generic error)",
    MLAPI_TIMEOUT: (
        "MLAPI_TIMEOUT (Request timed out — run the bridge as Administrator / Windows "
        "Service and ensure MSI Center's Mystic_Light_Service is running)"
    ),
    MLAPI_NO_IMPLEMENTED: (
        "MLAPI_NO_IMPLEMENTED (MSI Center / Mystic Light service not found or unsupported)"
    ),
    MLAPI_NOT_INITIALIZED: "MLAPI_NOT_INITIALIZED",
    MLAPI_INVALID_ARGUMENT: "MLAPI_INVALID_ARGUMENT",
    MLAPI_DEVICE_NOT_FOUND: "MLAPI_DEVICE_NOT_FOUND",
    MLAPI_NOT_SUPPORTED: "MLAPI_NOT_SUPPORTED",
}


def is_windows_admin() -> bool:
    """Return True if the current Windows process has Administrator privileges."""
    if sys.platform != "win32":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def expected_dll_name() -> str:
    """Select x64 or x86 MysticLight SDK DLL matching the Python interpreter."""
    is_64 = platform.architecture()[0] == "64bit"
    return "MysticLight_SDK_x64.dll" if is_64 else "MysticLight_SDK.dll"


def default_sdk_dir() -> Path:
    """Return the default directory where downloaded MSI SDK DLLs are stored."""
    if sys.platform == "win32":
        prog_data = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "MSI-Mystic-Light-Bridge" / "sdk"
        if prog_data.is_dir():
            return prog_data
    return Path(__file__).resolve().parent / "sdk"


def download_msi_sdk(target_dir: Path | None = None, url: str = MSI_SDK_DOWNLOAD_URL) -> Path:
    """Download the official MSI Mystic Light SDK archive and extract its DLLs."""
    dest = target_dir or default_sdk_dir()
    dest.mkdir(parents=True, exist_ok=True)
    zip_path = dest / "Mystic_light_SDK.zip"
    _LOGGER.info("Downloading official MSI Mystic Light SDK from %s ...", url)
    urllib.request.urlretrieve(url, zip_path)

    extracted_dlls: list[Path] = []
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.namelist():
            basename = os.path.basename(member)
            if basename in ("MysticLight_SDK.dll", "MysticLight_SDK_x64.dll"):
                out_file = dest / basename
                with zf.open(member) as src, open(out_file, "wb") as dst:
                    dst.write(src.read())
                extracted_dlls.append(out_file)
                _LOGGER.info("Extracted %s", out_file)

    try:
        zip_path.unlink(missing_ok=True)
    except OSError:
        pass

    target_dll = dest / expected_dll_name()
    if not target_dll.exists():
        raise BackendError(
            f"Downloaded SDK archive did not contain {expected_dll_name()} "
            f"(extracted: {[p.name for p in extracted_dlls]})"
        )
    return target_dll


def resolve_sdk_dll(explicit_path: str | None = None, auto_download: bool = False) -> Path:
    """Locate MysticLight_SDK(_x64).dll or download it if allowed."""
    dll_name = expected_dll_name()
    candidates: list[Path] = []
    if explicit_path:
        p = Path(explicit_path)
        candidates.append(p / dll_name if p.is_dir() else p)

    env_path = os.environ.get("MSI_SDK_DLL")
    if env_path:
        p = Path(env_path)
        candidates.append(p / dll_name if p.is_dir() else p)

    if sys.platform == "win32":
        prog_data = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "MSI-Mystic-Light-Bridge" / "sdk"
        candidates.append(prog_data / dll_name)

    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        candidates.append(exe_dir / dll_name)
        candidates.append(exe_dir / "sdk" / dll_name)

    candidates.extend(
        [
            Path(__file__).resolve().parent / "sdk" / dll_name,
            Path(__file__).resolve().parent / dll_name,
            Path.cwd() / dll_name,
            Path.cwd() / "sdk" / dll_name,
        ]
    )

    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()

    if auto_download:
        target = (
            Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "MSI-Mystic-Light-Bridge" / "sdk"
            if (sys.platform == "win32" and is_windows_admin())
            else default_sdk_dir()
        )
        return download_msi_sdk(target)

    raise BackendError(
        f"Could not find {dll_name}. Run with --download-sdk to fetch the official MSI "
        f"Mystic Light SDK automatically, or pass --sdk-dll <path>."
    )


class _OleAutHelper:
    """Thin wrapper around Windows oleaut32.dll for BSTR and SAFEARRAY handling."""

    def __init__(self) -> None:
        self.oleaut32 = ctypes.WinDLL("oleaut32")
        self.oleaut32.SysAllocString.argtypes = [ctypes.c_wchar_p]
        self.oleaut32.SysAllocString.restype = ctypes.c_void_p
        self.oleaut32.SysFreeString.argtypes = [ctypes.c_void_p]
        self.oleaut32.SysFreeString.restype = None

        self.oleaut32.SafeArrayGetLBound.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.POINTER(ctypes.c_long),
        ]
        self.oleaut32.SafeArrayGetLBound.restype = ctypes.c_long

        self.oleaut32.SafeArrayGetUBound.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.POINTER(ctypes.c_long),
        ]
        self.oleaut32.SafeArrayGetUBound.restype = ctypes.c_long

        self.oleaut32.SafeArrayGetElement.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_long),
            ctypes.c_void_p,
        ]
        self.oleaut32.SafeArrayGetElement.restype = ctypes.c_long

        self.oleaut32.SafeArrayDestroy.argtypes = [ctypes.c_void_p]
        self.oleaut32.SafeArrayDestroy.restype = ctypes.c_long

    def alloc_bstr(self, value: str) -> ctypes.c_void_p:
        ptr = self.oleaut32.SysAllocString(value)
        if not ptr:
            raise MemoryError("SysAllocString failed")
        return ctypes.c_void_p(ptr)

    def free_bstr(self, ptr: ctypes.c_void_p | int | None) -> None:
        raw = ptr.value if isinstance(ptr, ctypes.c_void_p) else ptr
        if raw:
            self.oleaut32.SysFreeString(raw)

    def take_bstr(self, ptr: ctypes.c_void_p | int | None) -> str | None:
        raw = ptr.value if isinstance(ptr, ctypes.c_void_p) else ptr
        if not raw:
            return None
        try:
            return ctypes.wstring_at(raw)
        finally:
            self.oleaut32.SysFreeString(raw)

    def take_bstr_safearray(self, sa_ptr: ctypes.c_void_p | int | None) -> list[str]:
        raw = sa_ptr.value if isinstance(sa_ptr, ctypes.c_void_p) else sa_ptr
        if not raw:
            return []
        try:
            lb = ctypes.c_long()
            ub = ctypes.c_long()
            if self.oleaut32.SafeArrayGetLBound(raw, 1, ctypes.byref(lb)) != 0:
                return []
            if self.oleaut32.SafeArrayGetUBound(raw, 1, ctypes.byref(ub)) != 0:
                return []
            result: list[str] = []
            for idx_val in range(lb.value, ub.value + 1):
                idx = ctypes.c_long(idx_val)
                elem = ctypes.c_void_p()
                if self.oleaut32.SafeArrayGetElement(raw, ctypes.byref(idx), ctypes.byref(elem)) == 0:
                    text = self.take_bstr(elem)
                    if text is not None:
                        result.append(text)
            return result
        finally:
            self.oleaut32.SafeArrayDestroy(raw)


class MsiSdkBackend(MysticLightBackend):
    """Controls MSI RGB hardware via the official MysticLight_SDK_x64.dll.

    All DLL calls are serialized onto a single COM-initialized STA worker thread
    to guarantee thread safety and proper COM apartment affinity.
    """

    backend_name = "sdk"

    def __init__(
        self,
        dll_path: str | None = None,
        auto_download: bool = True,
    ) -> None:
        super().__init__()
        self._explicit_dll_path = dll_path
        self._auto_download = auto_download
        self._dll_path: Path | None = None
        self._dll: ctypes.CDLL | None = None
        self._ole: _OleAutHelper | None = None
        self._initialized = False
        self._devices_cache: list[DeviceState] = []

        self._queue: queue.Queue[
            tuple[Callable[[], Any], concurrent.futures.Future[Any]] | None
        ] = queue.Queue()
        self._worker_thread: threading.Thread | None = None

    def _start_worker(self) -> None:
        if self._worker_thread is not None and self._worker_thread.is_alive():
            return
        self._worker_thread = threading.Thread(
            target=self._worker_loop,
            name="msi-sdk-com-worker",
            daemon=True,
        )
        self._worker_thread.start()

    def _worker_loop(self) -> None:
        ole32 = ctypes.WinDLL("ole32")
        ole32.CoInitialize(None)
        try:
            while True:
                item = self._queue.get()
                if item is None:
                    break
                fn, fut = item
                if fut.set_running_or_notify_cancel():
                    try:
                        fut.set_result(fn())
                    except BaseException as exc:  # noqa: BLE001
                        fut.set_exception(exc)
        finally:
            if self._initialized and self._dll is not None:
                try:
                    self._dll.MLAPI_Release()
                except Exception:
                    pass
                self._initialized = False
            ole32.CoUninitialize()

    def _run_on_worker(self, fn: Callable[[], Any], timeout: float = 30.0) -> Any:
        self._start_worker()
        fut: concurrent.futures.Future[Any] = concurrent.futures.Future()
        self._queue.put((fn, fut))
        return fut.result(timeout=timeout)

    def _bind_dll(self, dll_path: Path) -> ctypes.CDLL:
        from ctypes import wintypes

        ml = ctypes.CDLL(str(dll_path))
        ml.MLAPI_Initialize.argtypes = []
        ml.MLAPI_Initialize.restype = ctypes.c_int

        ml.MLAPI_Release.argtypes = []
        ml.MLAPI_Release.restype = ctypes.c_int

        ml.MLAPI_GetErrorMessage.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
        ml.MLAPI_GetErrorMessage.restype = ctypes.c_int

        ml.MLAPI_GetDeviceInfo.argtypes = [
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        ml.MLAPI_GetDeviceInfo.restype = ctypes.c_int

        ml.MLAPI_GetDeviceName.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        ml.MLAPI_GetDeviceName.restype = ctypes.c_int

        ml.MLAPI_GetLedInfo.argtypes = [
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        ml.MLAPI_GetLedInfo.restype = ctypes.c_int

        ml.MLAPI_GetLedColor.argtypes = [
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
        ]
        ml.MLAPI_GetLedColor.restype = ctypes.c_int

        ml.MLAPI_GetLedStyle.argtypes = [
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        ml.MLAPI_GetLedStyle.restype = ctypes.c_int

        ml.MLAPI_GetLedMaxBright.argtypes = [
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        ml.MLAPI_GetLedMaxBright.restype = ctypes.c_int

        ml.MLAPI_GetLedBright.argtypes = [
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        ml.MLAPI_GetLedBright.restype = ctypes.c_int

        ml.MLAPI_GetLedMaxSpeed.argtypes = [
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        ml.MLAPI_GetLedMaxSpeed.restype = ctypes.c_int

        ml.MLAPI_GetLedSpeed.argtypes = [
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        ml.MLAPI_GetLedSpeed.restype = ctypes.c_int

        ml.MLAPI_SetLedColor.argtypes = [
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
        ]
        ml.MLAPI_SetLedColor.restype = ctypes.c_int

        ml.MLAPI_SetLedStyle.argtypes = [
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.c_void_p,
        ]
        ml.MLAPI_SetLedStyle.restype = ctypes.c_int

        ml.MLAPI_SetLedBright.argtypes = [
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
        ]
        ml.MLAPI_SetLedBright.restype = ctypes.c_int

        ml.MLAPI_SetLedSpeed.argtypes = [
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
        ]
        ml.MLAPI_SetLedSpeed.restype = ctypes.c_int
        return ml

    def _format_status(self, code: int) -> str:
        desc = STATUS_DESCRIPTIONS.get(code, f"MLAPI status {code}")
        if self._dll is not None and self._ole is not None:
            try:
                p_desc = ctypes.c_void_p()
                if self._dll.MLAPI_GetErrorMessage(code, ctypes.byref(p_desc)) == MLAPI_OK:
                    sdk_msg = self._ole.take_bstr(p_desc)
                    if sdk_msg:
                        return f"{desc} [{sdk_msg}]"
            except Exception:
                pass
        return desc

    def _init_on_worker(self) -> None:
        if sys.platform != "win32":
            raise BackendError("MSI Mystic Light SDK backend is only supported on Windows.")

        if not is_windows_admin():
            _LOGGER.warning(
                "Bridge is NOT running as Administrator. MSI Mystic Light SDK calls "
                "(MLAPI_GetDeviceInfo) typically time out unless elevated or installed "
                "as a Windows Scheduled Task / Service."
            )

        self._dll_path = resolve_sdk_dll(
            explicit_path=self._explicit_dll_path,
            auto_download=self._auto_download,
        )
        self._ole = _OleAutHelper()
        self._dll = self._bind_dll(self._dll_path)

        rc = self._dll.MLAPI_Initialize()
        if rc != MLAPI_OK:
            raise BackendError(
                f"MLAPI_Initialize failed with {rc}: {self._format_status(rc)}"
            )
        self._initialized = True
        _LOGGER.info("Initialized MSI Mystic Light SDK from %s", self._dll_path)

    def initialize(self) -> None:
        self._run_on_worker(self._init_on_worker)
        self.refresh()

    def close(self) -> None:
        if self._worker_thread is not None and self._worker_thread.is_alive():
            self._queue.put(None)
            self._worker_thread.join(timeout=5.0)
        self._worker_thread = None

    def _read_led_on_worker(self, b_type: ctypes.c_void_p, dev_id: str, idx: int) -> LedState:
        from ctypes import wintypes

        assert self._dll is not None and self._ole is not None

        p_name = ctypes.c_void_p()
        p_styles = ctypes.c_void_p()
        rc_info = self._dll.MLAPI_GetLedInfo(b_type, idx, ctypes.byref(p_name), ctypes.byref(p_styles))
        if rc_info != MLAPI_OK:
            raise BackendError(
                f"MLAPI_GetLedInfo({dev_id}, {idx}) failed: {self._format_status(rc_info)}"
            )
        led_name = self._ole.take_bstr(p_name) or f"LED {idx}"
        styles = self._ole.take_bstr_safearray(p_styles)

        r, g, b = wintypes.DWORD(0), wintypes.DWORD(0), wintypes.DWORD(0)
        rc_col = self._dll.MLAPI_GetLedColor(
            b_type, idx, ctypes.byref(r), ctypes.byref(g), ctypes.byref(b)
        )
        rgb = (int(r.value), int(g.value), int(b.value)) if rc_col == MLAPI_OK else (255, 255, 255)

        p_style = ctypes.c_void_p()
        rc_st = self._dll.MLAPI_GetLedStyle(b_type, idx, ctypes.byref(p_style))
        cur_style = self._ole.take_bstr(p_style) if rc_st == MLAPI_OK else None
        if not cur_style:
            cur_style = pick_default_on_style(styles) or "Steady"

        max_bright_dw = wintypes.DWORD(0)
        cur_bright_dw = wintypes.DWORD(0)
        rc_mb = self._dll.MLAPI_GetLedMaxBright(b_type, idx, ctypes.byref(max_bright_dw))
        max_bright = int(max_bright_dw.value) if rc_mb == MLAPI_OK else 0
        brightness: int | None = None
        if max_bright > 0:
            rc_cb = self._dll.MLAPI_GetLedBright(b_type, idx, ctypes.byref(cur_bright_dw))
            brightness = int(cur_bright_dw.value) if rc_cb == MLAPI_OK else max_bright

        max_speed_dw = wintypes.DWORD(0)
        cur_speed_dw = wintypes.DWORD(0)
        rc_ms = self._dll.MLAPI_GetLedMaxSpeed(b_type, idx, ctypes.byref(max_speed_dw))
        max_speed = int(max_speed_dw.value) if rc_ms == MLAPI_OK else 0
        speed: int | None = None
        if max_speed > 0:
            rc_cs = self._dll.MLAPI_GetLedSpeed(b_type, idx, ctypes.byref(cur_speed_dw))
            speed = int(cur_speed_dw.value) if rc_cs == MLAPI_OK else 0

        style_is_off = cur_style.strip().lower() in OFF_STYLE_NAMES
        bright_is_off = brightness is not None and max_bright > 0 and brightness == 0
        color_is_off = rgb == (0, 0, 0) and cur_style.strip().lower() in ("steady", "static", "direct")
        is_on = not (style_is_off or bright_is_off or color_is_off)

        led = LedState(
            index=idx,
            name=led_name,
            is_on=is_on,
            rgb=rgb,
            style=cur_style,
            styles=styles,
            brightness=brightness,
            max_brightness=max_bright,
            speed=speed,
            max_speed=max_speed,
        )
        if is_on and (dev_id, idx) not in self._saved_states:
            self._remember_active_state(dev_id, led)
        return led

    def _enumerate_on_worker(self) -> list[DeviceState]:
        assert self._dll is not None and self._ole is not None

        p_types = ctypes.c_void_p()
        p_counts = ctypes.c_void_p()
        rc = self._dll.MLAPI_GetDeviceInfo(ctypes.byref(p_types), ctypes.byref(p_counts))
        if rc != MLAPI_OK:
            raise BackendError(
                f"MLAPI_GetDeviceInfo failed with {rc}: {self._format_status(rc)}"
            )

        dev_types = self._ole.take_bstr_safearray(p_types)
        led_counts = self._ole.take_bstr_safearray(p_counts)

        devices: list[DeviceState] = []
        for dev_type, count_str in zip(dev_types, led_counts):
            try:
                led_count = int(count_str)
            except (TypeError, ValueError):
                led_count = 0

            b_type = self._ole.alloc_bstr(dev_type)
            try:
                p_dev_names = ctypes.c_void_p()
                rc_dn = self._dll.MLAPI_GetDeviceName(b_type, ctypes.byref(p_dev_names))
                friendly_names = (
                    self._ole.take_bstr_safearray(p_dev_names) if rc_dn == MLAPI_OK else []
                )
                friendly_name = (
                    friendly_names[0]
                    if friendly_names
                    else (self.board_model if "MB" in dev_type.upper() else dev_type)
                )

                leds: list[LedState] = []
                for idx in range(led_count):
                    try:
                        leds.append(self._read_led_on_worker(b_type, dev_type, idx))
                    except Exception as err:  # noqa: BLE001
                        _LOGGER.warning("Skipping %s LED[%d]: %s", dev_type, idx, err)
                devices.append(DeviceState(id=dev_type, name=friendly_name, leds=leds))
            finally:
                self._ole.free_bstr(b_type)

        self._devices_cache = devices
        return devices

    def refresh(self) -> list[DeviceState]:
        return self._run_on_worker(self._enumerate_on_worker)

    def get_devices(self) -> list[DeviceState]:
        return self._run_on_worker(self._enumerate_on_worker)

    def _set_led_on_worker(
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
        assert self._dll is not None and self._ole is not None

        b_type = self._ole.alloc_bstr(device_id)
        try:
            current = self._read_led_on_worker(b_type, device_id, led_index)

            if state == "off":
                self._remember_active_state(device_id, current)
                off_style = pick_off_style(current.styles)
                if off_style is not None:
                    b_style = self._ole.alloc_bstr(off_style)
                    try:
                        rc = self._dll.MLAPI_SetLedStyle(b_type, led_index, b_style)
                        if rc != MLAPI_OK:
                            raise BackendError(
                                f"MLAPI_SetLedStyle({off_style}) failed: {self._format_status(rc)}"
                            )
                    finally:
                        self._ole.free_bstr(b_style)
                else:
                    self._dll.MLAPI_SetLedColor(b_type, led_index, 0, 0, 0)
                    if current.max_brightness > 0:
                        self._dll.MLAPI_SetLedBright(b_type, led_index, 0)
                return self._read_led_on_worker(b_type, device_id, led_index)

            saved = self._saved_states.get((device_id, led_index), SavedZoneState())

            # Determine target style (set style BEFORE color so Off -> On works reliably)
            target_style = style
            if target_style is None and (state == "on" or rgb is not None or brightness is not None or brightness_pct is not None):
                if current.style.strip().lower() in OFF_STYLE_NAMES:
                    target_style = saved.style or pick_default_on_style(current.styles)
            if target_style is not None:
                if current.styles and target_style not in current.styles:
                    lower_map = {s.lower(): s for s in current.styles}
                    if target_style.lower() in lower_map:
                        target_style = lower_map[target_style.lower()]
                b_style = self._ole.alloc_bstr(target_style)
                try:
                    rc = self._dll.MLAPI_SetLedStyle(b_type, led_index, b_style)
                    if rc not in (MLAPI_OK, MLAPI_NOT_SUPPORTED):
                        raise BackendError(
                            f"MLAPI_SetLedStyle({target_style}) failed: {self._format_status(rc)}"
                        )
                finally:
                    self._ole.free_bstr(b_style)

            target_rgb = rgb
            if target_rgb is None and state == "on" and current.rgb == (0, 0, 0):
                target_rgb = saved.rgb
            if target_rgb is not None:
                r, g, b = target_rgb
                rc = self._dll.MLAPI_SetLedColor(b_type, led_index, r, g, b)
                if rc not in (MLAPI_OK, MLAPI_NOT_SUPPORTED):
                    raise BackendError(
                        f"MLAPI_SetLedColor({r},{g},{b}) failed: {self._format_status(rc)}"
                    )

            target_bright = self._resolve_target_brightness(current, brightness, brightness_pct)
            if target_bright is None and state == "on" and current.max_brightness > 0:
                if current.brightness is not None and current.brightness == 0:
                    target_bright = saved.brightness or current.max_brightness
            if target_bright is not None:
                rc = self._dll.MLAPI_SetLedBright(b_type, led_index, target_bright)
                if rc not in (MLAPI_OK, MLAPI_NOT_SUPPORTED):
                    raise BackendError(
                        f"MLAPI_SetLedBright({target_bright}) failed: {self._format_status(rc)}"
                    )

            if speed is not None and current.max_speed > 0:
                clamped_speed = max(0, min(current.max_speed, int(speed)))
                rc = self._dll.MLAPI_SetLedSpeed(b_type, led_index, clamped_speed)
                if rc not in (MLAPI_OK, MLAPI_NOT_SUPPORTED):
                    raise BackendError(
                        f"MLAPI_SetLedSpeed({clamped_speed}) failed: {self._format_status(rc)}"
                    )

            updated = self._read_led_on_worker(b_type, device_id, led_index)
            if updated.is_on:
                self._remember_active_state(device_id, updated)
            return updated
        finally:
            self._ole.free_bstr(b_type)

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
        return self._run_on_worker(
            lambda: self._set_led_on_worker(
                device_id,
                led_index,
                state=state,
                rgb=rgb,
                style=style,
                brightness=brightness,
                brightness_pct=brightness_pct,
                speed=speed,
            )
        )
