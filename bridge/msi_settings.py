"""MSI Center built-in Mystic Light settings manager & Windows wake re-sync watcher.

Reads and writes MSI Center's native Mystic Light configuration stored under:
  HKLM\\SOFTWARE\\WOW6432Node\\MSI\\MSI Center\\Component\\Mystic Light\\LED

Preserves the exact REG_SZ string encoding MSI Center expects ('1'/'0',
'True'/'False', 'ON'/'OFF'). Reading works without elevation; writing HKLM
requires Administrator / SYSTEM privileges (such as when installed via
bridge/install_windows_task.ps1).
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import struct
import subprocess
import sys
import threading
import time
from typing import Any, Callable
import uuid

_LOGGER = logging.getLogger(__name__)

MSI_LED_REG_PATH = r"SOFTWARE\WOW6432Node\MSI\MSI Center\Component\Mystic Light\LED"
MSI_SDKV2_REG_PATH = r"SOFTWARE\WOW6432Node\MSI\MSI Center\Component\Mystic Light\SDKv2"


@dataclass(frozen=True)
class MsiSettingSpec:
    """Descriptor for a built-in MSI Mystic Light toggle."""

    key: str
    name: str
    reg_name: str | None  # None for bridge-managed settings (e.g. restore_on_wake)
    true_str: str
    false_str: str
    icon: str
    description: str
    source: str = "msi_center"  # "msi_center" or "bridge"
    reg_path: str = MSI_LED_REG_PATH


BUILTIN_SETTINGS: tuple[MsiSettingSpec, ...] = (
    MsiSettingSpec(
        key="led_power_save_mode",
        name="LED Power Saving Mode",
        reg_name="LED_PowerSaveMode",
        true_str="1",
        false_str="0",
        icon="mdi:power-sleep",
        description="MSI Center built-in setting: turn off LEDs when display sleeps or PC enters sleep.",
    ),
    MsiSettingSpec(
        key="overwrite_third_party",
        name="Overwrite Third-Party RGB",
        reg_name="SW_KEEP",
        true_str="1",
        false_str="0",
        icon="mdi:shield-lock",
        description="MSI Center built-in setting (SW_KEEP): let Mystic Light overwrite third-party RGB software.",
    ),
    MsiSettingSpec(
        key="global_switch",
        name="Mystic Light Master Switch",
        reg_name="GlobalSwitchState",
        true_str="True",
        false_str="False",
        icon="mdi:lightbulb-group",
        description="MSI Center built-in global Mystic Light master power switch.",
    ),
    MsiSettingSpec(
        key="turn_off_dynamic_lighting",
        name="Disable Windows Dynamic Lighting",
        reg_name="TurnOff_DynamicLighting",
        true_str="1",
        false_str="0",
        icon="mdi:microsoft-windows",
        description="MSI Center built-in setting: prevent Windows Dynamic Lighting from overriding Mystic Light.",
    ),
    MsiSettingSpec(
        key="razer_sync",
        name="Razer Game Sync",
        reg_name="RazerSwitch",
        true_str="ON",
        false_str="OFF",
        icon="mdi:gamepad-variant",
        description="MSI Center built-in Razer Chroma / Game Sync toggle.",
    ),
    MsiSettingSpec(
        key="signalrgb_sync",
        name="SignalRGB Sync",
        reg_name="SignalRGB_Switch",
        true_str="ON",
        false_str="OFF",
        icon="mdi:sync",
        description="MSI Center built-in SignalRGB integration toggle.",
    ),
    MsiSettingSpec(
        key="festival_mode",
        name="Festival Mode",
        reg_name="Festival",
        true_str="1",
        false_str="0",
        icon="mdi:party-popper",
        description="MSI Center built-in seasonal / festival lighting toggle.",
    ),
    MsiSettingSpec(
        key="enable_msi_sdk",
        name="Enable Mystic Light SDK (RAM & Sync)",
        reg_name="IsEnableSDK",
        true_str="1",
        false_str="0",
        icon="mdi:memory",
        description="MSI Center SDKv2 flag enabling third-party SDK access to Motherboard + DDR5 RAM.",
        reg_path=MSI_SDKV2_REG_PATH,
    ),
    MsiSettingSpec(
        key="turn_off_on_screen_off",
        name="Turn Off LEDs on Screen Off",
        reg_name=None,
        true_str="1",
        false_str="0",
        icon="mdi:monitor-off",
        description="Bridge setting: natively turn off Motherboard + DDR5 RAM LEDs when your monitor turns off, and restore them when it wakes.",
        source="bridge",
    ),
    MsiSettingSpec(
        key="restore_on_wake",
        name="Re-apply HA Lights on Wake",
        reg_name=None,
        true_str="1",
        false_str="0",
        icon="mdi:restart",
        description="Bridge setting: automatically re-apply the last Home Assistant RGB state after Windows wakes from sleep.",
        source="bridge",
    ),
    MsiSettingSpec(
        key="sync_ram_with_motherboard",
        name="Sync RAM with Motherboard",
        reg_name=None,
        true_str="1",
        false_str="0",
        icon="mdi:link-variant",
        description="Bridge setting: automatically mirror Motherboard All Sync changes to DDR5 RGB RAM.",
        source="bridge",
    ),
)

SETTINGS_BY_KEY: dict[str, MsiSettingSpec] = {s.key: s for s in BUILTIN_SETTINGS}


def decode_reg_bool(raw: Any, spec: MsiSettingSpec) -> bool:
    """Parse an MSI Center registry value into a Python bool."""
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int):
        return raw != 0
    text = str(raw).strip().lower()
    if text == spec.true_str.lower() or text in ("1", "true", "on", "yes", "checked"):
        return True
    return False


def encode_reg_bool(value: bool, spec: MsiSettingSpec) -> str:
    """Serialize a Python bool into the exact REG_SZ string MSI Center expects."""
    return spec.true_str if value else spec.false_str


class SettingsPermissionError(PermissionError):
    """Raised when attempting to write HKLM MSI Center settings without admin rights."""


class BaseSettingsManager:
    """Interface for reading and updating MSI Center + bridge settings."""

    def __init__(self) -> None:
        self._bridge_flags: dict[str, bool] = {
            "turn_off_on_screen_off": True,
            "restore_on_wake": True,
            "sync_ram_with_motherboard": True,
        }
        self._lock = threading.RLock()

    def is_msi_center_available(self) -> bool:
        return False

    def is_msi_center_writable(self) -> bool:
        return False

    def get_settings(self) -> list[dict[str, Any]]:
        raise NotImplementedError

    def set_setting(self, key: str, value: bool, *, reload_service: bool = False) -> dict[str, Any]:
        raise NotImplementedError

    def sync_all_sync_color(self, rgb: tuple[int, int, int]) -> None:
        """Optionally mirror All Sync RGB into MSI Center's registry cache when writable."""
        return

    def get_bridge_flag(self, key: str, default: bool = False) -> bool:
        with self._lock:
            return self._bridge_flags.get(key, default)


class InMemorySettingsManager(BaseSettingsManager):
    """In-memory settings manager used for MockBackend and non-Windows tests."""

    def __init__(self) -> None:
        super().__init__()
        self._values: dict[str, bool] = {
            "led_power_save_mode": True,
            "overwrite_third_party": True,
            "global_switch": True,
            "turn_off_dynamic_lighting": False,
            "razer_sync": False,
            "signalrgb_sync": False,
            "festival_mode": True,
            "enable_msi_sdk": True,
            "turn_off_on_screen_off": True,
            "restore_on_wake": True,
            "sync_ram_with_motherboard": True,
        }

    def is_msi_center_available(self) -> bool:
        return True

    def is_msi_center_writable(self) -> bool:
        return True

    def get_settings(self) -> list[dict[str, Any]]:
        with self._lock:
            out: list[dict[str, Any]] = []
            for spec in BUILTIN_SETTINGS:
                val = self._values.get(spec.key, False)
                out.append(
                    {
                        "key": spec.key,
                        "name": spec.name,
                        "value": val,
                        "raw_value": encode_reg_bool(val, spec),
                        "writable": True,
                        "source": spec.source,
                        "icon": spec.icon,
                        "description": spec.description,
                    }
                )
            return out

    def set_setting(self, key: str, value: bool, *, reload_service: bool = False) -> dict[str, Any]:
        if key not in SETTINGS_BY_KEY:
            raise KeyError(f"Unknown setting: {key}")
        with self._lock:
            self._values[key] = bool(value)
            if SETTINGS_BY_KEY[key].source == "bridge":
                self._bridge_flags[key] = bool(value)
            return next(s for s in self.get_settings() if s["key"] == key)


class WindowsMsiSettingsManager(BaseSettingsManager):
    """Reads/writes real MSI Center Mystic Light settings in the Windows registry."""

    def __init__(self, reg_path: str = MSI_LED_REG_PATH) -> None:
        super().__init__()
        self._reg_path = reg_path

    def is_msi_center_available(self) -> bool:
        if sys.platform != "win32":
            return False
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, self._reg_path, 0, winreg.KEY_READ):
                return True
        except OSError:
            return False

    def is_msi_center_writable(self) -> bool:
        if sys.platform != "win32":
            return False
        import winreg

        try:
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                self._reg_path,
                0,
                winreg.KEY_READ | winreg.KEY_SET_VALUE,
            ):
                return True
        except OSError:
            return False

    def get_settings(self) -> list[dict[str, Any]]:
        with self._lock:
            results: list[dict[str, Any]] = []
            writable_hklm = self.is_msi_center_writable()
            reg_values: dict[str, tuple[Any, int]] = {}

            if sys.platform == "win32":
                import winreg

                for spec in BUILTIN_SETTINGS:
                    if spec.reg_name is None:
                        continue
                    target_path = spec.reg_path if self._reg_path == MSI_LED_REG_PATH else self._reg_path
                    try:
                        with winreg.OpenKey(
                            winreg.HKEY_LOCAL_MACHINE, target_path, 0, winreg.KEY_READ
                        ) as key_handle:
                            val, reg_type = winreg.QueryValueEx(key_handle, spec.reg_name)
                            reg_values[spec.key] = (val, reg_type)
                    except OSError:
                        continue

            for spec in BUILTIN_SETTINGS:
                if spec.source == "bridge":
                    val = self._bridge_flags.get(spec.key, True)
                    results.append(
                        {
                            "key": spec.key,
                            "name": spec.name,
                            "value": val,
                            "raw_value": encode_reg_bool(val, spec),
                            "writable": True,
                            "source": spec.source,
                            "icon": spec.icon,
                            "description": spec.description,
                        }
                    )
                elif spec.key in reg_values:
                    raw_val, _reg_type = reg_values[spec.key]
                    results.append(
                        {
                            "key": spec.key,
                            "name": spec.name,
                            "value": decode_reg_bool(raw_val, spec),
                            "raw_value": str(raw_val),
                            "writable": writable_hklm,
                            "source": spec.source,
                            "icon": spec.icon,
                            "description": spec.description,
                        }
                    )
            return results

    def _reload_msi_service(self) -> None:
        """Best-effort nudge of Mystic_Light_Service so MSI Center reloads registry flags."""
        if sys.platform != "win32":
            return
        try:
            subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "Restart-Service -Name 'Mystic_Light_Service' -Force -ErrorAction SilentlyContinue",
                ],
                capture_output=True,
                timeout=10,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Could not restart Mystic_Light_Service: %s", err)

    def set_setting(self, key: str, value: bool, *, reload_service: bool = False) -> dict[str, Any]:
        if key not in SETTINGS_BY_KEY:
            raise KeyError(f"Unknown setting: {key}")
        spec = SETTINGS_BY_KEY[key]

        with self._lock:
            if spec.source == "bridge":
                self._bridge_flags[key] = bool(value)
                return next(s for s in self.get_settings() if s["key"] == key)

            if sys.platform != "win32" or spec.reg_name is None:
                raise SettingsPermissionError(
                    "MSI Center registry settings can only be modified on Windows."
                )

            import winreg

            encoded = encode_reg_bool(bool(value), spec)
            target_path = spec.reg_path if self._reg_path == MSI_LED_REG_PATH else self._reg_path
            try:
                with winreg.OpenKey(
                    winreg.HKEY_LOCAL_MACHINE,
                    target_path,
                    0,
                    winreg.KEY_READ | winreg.KEY_SET_VALUE,
                ) as key_handle:
                    try:
                        _, existing_type = winreg.QueryValueEx(key_handle, spec.reg_name)
                    except FileNotFoundError:
                        existing_type = winreg.REG_SZ

                    if existing_type == winreg.REG_DWORD:
                        winreg.SetValueEx(key_handle, spec.reg_name, 0, winreg.REG_DWORD, 1 if value else 0)
                    else:
                        winreg.SetValueEx(key_handle, spec.reg_name, 0, winreg.REG_SZ, encoded)
            except PermissionError as err:
                raise SettingsPermissionError(
                    f"Administrator privileges required to modify MSI Center setting '{spec.name}'. "
                    "Install/run the bridge elevated using bridge/install_windows_task.ps1 or bridge/run_as_admin.bat."
                ) from err

            if reload_service:
                self._reload_msi_service()

            updated = next((s for s in self.get_settings() if s["key"] == key), None)
            if updated is None:
                raise KeyError(f"Setting '{key}' not found after update")
            return updated

    def sync_all_sync_color(self, rgb: tuple[int, int, int]) -> None:
        """Mirror All Sync RGB into MSI Center's CurrentAllSyncR/G/B if HKLM is writable."""
        if sys.platform != "win32":
            return
        import winreg

        try:
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                self._reg_path,
                0,
                winreg.KEY_SET_VALUE,
            ) as key_handle:
                winreg.SetValueEx(key_handle, "CurrentAllSyncR", 0, winreg.REG_SZ, str(int(rgb[0])))
                winreg.SetValueEx(key_handle, "CurrentAllSyncG", 0, winreg.REG_SZ, str(int(rgb[1])))
                winreg.SetValueEx(key_handle, "CurrentAllSyncB", 0, winreg.REG_SZ, str(int(rgb[2])))
        except OSError:
            # Non-elevated or MSI Center not installed — silently skip
            return


# Windows Power Setting GUIDs for monitor / display state notifications
GUID_CONSOLE_DISPLAY_STATE_STR = "6fe69556-704a-47a0-8f24-c28d936fda47"
GUID_MONITOR_POWER_ON_STR = "02731015-4510-4526-99e6-e5a17ebd1aea"
_DISPLAY_POWER_GUIDS_LE = {
    uuid.UUID(GUID_CONSOLE_DISPLAY_STATE_STR).bytes_le,
    uuid.UUID(GUID_MONITOR_POWER_ON_STR).bytes_le,
}

PBT_APMSUSPEND = 0x0004
PBT_APMRESUMESUSPEND = 0x0007
PBT_APMRESUMEAUTOMATIC = 0x0012
PBT_POWERSETTINGCHANGE = 0x8013
DEVICE_NOTIFY_WINDOW_HANDLE = 0x00000000
DEVICE_NOTIFY_SERVICE_HANDLE = 0x00000001


def parse_powerbroadcast_setting(raw_bytes: bytes) -> tuple[str, int] | None:
    """Parse a Win32 POWERBROADCAST_SETTING buffer into (guid_str, dword_value)."""
    if len(raw_bytes) < 21:
        return None
    guid_bytes = raw_bytes[:16]
    data_len = struct.unpack_from("<I", raw_bytes, 16)[0]
    if data_len >= 4 and len(raw_bytes) >= 24:
        val = struct.unpack_from("<I", raw_bytes, 20)[0]
    elif data_len >= 1:
        val = raw_bytes[20]
    else:
        return None
    return (str(uuid.UUID(bytes_le=guid_bytes)), int(val))


def parse_display_state_from_ptr(lparam_ptr: int) -> int | None:
    """Read display state (0=Off, 1=On, 2=Dimmed) from a Win32 POWERBROADCAST_SETTING pointer."""
    if not lparam_ptr:
        return None
    import ctypes

    raw = ctypes.string_at(lparam_ptr, 24)
    if raw[:16] not in _DISPLAY_POWER_GUIDS_LE:
        return None
    parsed = parse_powerbroadcast_setting(raw)
    if parsed is None:
        return None
    return parsed[1]


class DisplayStateTracker:
    """Tracks Windows display state transitions while ignoring initial & duplicate events."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: int | None = None

    def update(self, new_state: int) -> str | None:
        """Record a display state (0=Off, 1=On, 2=Dimmed).

        Returns:
          'off' on transition to Off (0)
          'on'  on transition from Off (0) back to On (1)
          None  on initial registration state, duplicate events, or dim (2)
        """
        with self._lock:
            prev = self._state
            self._state = new_state
            if prev is None:
                # Ignore initial notification emitted immediately by RegisterPowerSettingNotification
                return None
            if new_state == 0 and prev != 0:
                return "off"
            if new_state == 1 and prev == 0:
                return "on"
            return None


class WindowsWakeWatcher:
    """Listens for Windows display-off/on and sleep/resume events on a background thread.

    Used in standalone user-session mode. (When running as a Windows Service,
    SCM delivers SERVICE_CONTROL_POWEREVENT natively via win_service.py.)
    """

    WM_POWERBROADCAST = 0x0218
    PBT_APMSUSPEND = PBT_APMSUSPEND
    PBT_APMRESUMESUSPEND = PBT_APMRESUMESUSPEND
    PBT_APMRESUMEAUTOMATIC = PBT_APMRESUMEAUTOMATIC
    PBT_POWERSETTINGCHANGE = PBT_POWERSETTINGCHANGE
    WM_QUIT = 0x0012

    def __init__(
        self,
        on_resume: Callable[[], None],
        delay_seconds: float = 3.0,
        *,
        on_display_off: Callable[[], None] | None = None,
        on_display_on: Callable[[], None] | None = None,
        on_suspend: Callable[[], None] | None = None,
    ) -> None:
        self._on_resume = on_resume
        self._on_display_off = on_display_off
        self._on_display_on = on_display_on
        self._on_suspend = on_suspend
        self._delay_seconds = delay_seconds
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._stop_event = threading.Event()
        self._last_trigger = 0.0
        self._display_tracker = DisplayStateTracker()

    def start(self) -> None:
        if sys.platform != "win32":
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name="msi-windows-wake-watcher", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if sys.platform == "win32" and self._thread_id is not None:
            try:
                import ctypes

                ctypes.windll.user32.PostThreadMessageW(self._thread_id, self.WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=3.0)
        self._thread = None

    def _trigger_delayed(self) -> None:
        now = time.monotonic()
        if now - self._last_trigger < 5.0:
            return
        self._last_trigger = now

        def _worker() -> None:
            if self._stop_event.wait(self._delay_seconds):
                return
            try:
                self._on_resume()
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Failed to re-apply lighting state after wake: %s", err)

        threading.Thread(target=_worker, name="msi-wake-reapply", daemon=True).start()

    def _dispatch_async(self, fn: Callable[[], None] | None, label: str) -> None:
        if fn is None:
            return

        def _worker() -> None:
            try:
                fn()
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Power event handler (%s) failed: %s", label, err)

        threading.Thread(target=_worker, name=f"msi-power-{label}", daemon=True).start()

    def _run_loop(self) -> None:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentThreadId.argtypes = []
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD
        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE
        self._thread_id = int(kernel32.GetCurrentThreadId())

        LRESULT = ctypes.c_ssize_t
        WNDPROC = ctypes.WINFUNCTYPE(
            LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
        )

        class WNDCLASSW(ctypes.Structure):
            _fields_ = [
                ("style", wintypes.UINT),
                ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE),
                ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HICON),
                ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR),
            ]

        user32.DefWindowProcW.argtypes = [
            wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
        ]
        user32.DefWindowProcW.restype = LRESULT
        user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
        user32.RegisterClassW.restype = wintypes.ATOM
        user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
        user32.UnregisterClassW.restype = wintypes.BOOL
        user32.CreateWindowExW.argtypes = [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
        ]
        user32.CreateWindowExW.restype = wintypes.HWND
        user32.DestroyWindow.argtypes = [wintypes.HWND]
        user32.DestroyWindow.restype = wintypes.BOOL
        user32.GetMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT
        ]
        user32.GetMessageW.restype = wintypes.BOOL
        user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
        user32.TranslateMessage.restype = wintypes.BOOL
        user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
        user32.DispatchMessageW.restype = LRESULT
        user32.RegisterPowerSettingNotification.argtypes = [
            wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD
        ]
        user32.RegisterPowerSettingNotification.restype = wintypes.HANDLE
        user32.UnregisterPowerSettingNotification.argtypes = [wintypes.HANDLE]
        user32.UnregisterPowerSettingNotification.restype = wintypes.BOOL

        @WNDPROC
        def wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            if msg == self.WM_POWERBROADCAST:
                if wparam == self.PBT_POWERSETTINGCHANGE and lparam:
                    state = parse_display_state_from_ptr(int(lparam))
                    if state is not None:
                        transition = self._display_tracker.update(state)
                        if transition == "off":
                            _LOGGER.info("Display turned OFF (state=0)")
                            self._dispatch_async(self._on_display_off, "display-off")
                        elif transition == "on":
                            _LOGGER.info("Display turned ON (state=1)")
                            self._dispatch_async(self._on_display_on, "display-on")
                elif wparam == self.PBT_APMSUSPEND:
                    _LOGGER.info("Detected Windows entering sleep (PBT_APMSUSPEND)")
                    self._dispatch_async(self._on_suspend, "suspend")
                elif wparam in (self.PBT_APMRESUMESUSPEND, self.PBT_APMRESUMEAUTOMATIC):
                    _LOGGER.info("Detected Windows resume from sleep (wParam=0x%X)", wparam)
                    self._trigger_delayed()
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        # Keep reference to callback alive for the lifetime of the window
        self._wndproc_ref = wndproc
        hinst = kernel32.GetModuleHandleW(None)
        class_name = f"MsiMysticLightWakeWatcher_{self._thread_id}"
        wc = WNDCLASSW()
        wc.lpfnWndProc = wndproc
        wc.hInstance = hinst
        wc.lpszClassName = class_name

        if not user32.RegisterClassW(ctypes.byref(wc)):
            return

        hwnd = user32.CreateWindowExW(
            0, class_name, class_name, 0, 0, 0, 0, 0, None, None, hinst, None
        )
        if not hwnd:
            user32.UnregisterClassW(class_name, hinst)
            return

        # Register for monitor/console display power notifications
        reg_handles: list[int] = []
        for g_str in (GUID_CONSOLE_DISPLAY_STATE_STR, GUID_MONITOR_POWER_ON_STR):
            g_buf = ctypes.create_string_buffer(uuid.UUID(g_str).bytes_le, 16)
            h_notif = user32.RegisterPowerSettingNotification(
                hwnd, ctypes.byref(g_buf), DEVICE_NOTIFY_WINDOW_HANDLE
            )
            if h_notif:
                reg_handles.append(int(h_notif))

        msg = wintypes.MSG()
        try:
            while not self._stop_event.is_set():
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            for h_notif in reg_handles:
                try:
                    user32.UnregisterPowerSettingNotification(h_notif)
                except Exception:
                    pass
            user32.DestroyWindow(hwnd)
            user32.UnregisterClassW(class_name, hinst)
