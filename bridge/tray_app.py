#!/usr/bin/env python3
"""Windows System Tray application & Settings UI for MSI Mystic Light Bridge.

Features:
  - Native Windows system tray icon (green/red when active, gray when disabled)
  - One-click Enable / Disable (MSI Center Mode) that releases hardware handles
    and stops the bridge server so MSI Center has exclusive control
  - Dark-themed Settings window with:
      * General & Home Assistant connection info (LAN IP, Port, Backend, Wake sync)
      * Multi-API-Key manager (create, copy, rotate, revoke, show/hide, auth toggle)
      * Built-in MSI Center settings (LED Power Saving Mode, SW_KEEP, etc.) + UAC elevate button
  - Quick color presets & Web Dashboard launcher directly from the tray menu
  - Single-instance lock so launching twice opens Settings instead of duplicating
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import logging
import os
from pathlib import Path
import socket
import sys
import threading
import tkinter as tk
from tkinter import colorchooser, messagebox, simpledialog, ttk
from typing import Any, Callable
import webbrowser

# Ensure bridge modules are importable both from source and when frozen via PyInstaller
if getattr(sys, "frozen", False):
    _APP_DIR = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
else:
    _APP_DIR = Path(__file__).resolve().parent
if str(_APP_DIR) not in sys.path:
    sys.path.insert(0, str(_APP_DIR))

from composite_backend import CompositeBackend
from config import (
    BridgeConfig,
    SERVICE_NAME,
    default_config_path,
    is_start_with_windows_enabled,
    load_config,
    save_config,
    service_config_path,
    set_start_with_windows,
    user_config_path,
)
from hid_backend import MsiHid800Backend
from mock_backend import MockBackend
from models import BackendError, MysticLightBackend
from msi_sdk import MsiSdkBackend, is_windows_admin
from msi_settings import (
    BaseSettingsManager,
    InMemorySettingsManager,
    SettingsPermissionError,
    WindowsMsiSettingsManager,
    WindowsWakeWatcher,
)
from openrgb_backend import OpenRgbBackend
from ram_pawnio import PawnIoRamBackend
from server import BRIDGE_VERSION, MysticLightHTTPServer
from win_service import ServiceControlClient, run_windows_service

_LOGGER = logging.getLogger("msi_tray")


def _asset_path(filename: str) -> Path:
    candidates = [
        _APP_DIR / "assets" / filename,
        _APP_DIR / "bridge" / "assets" / filename,
        Path(__file__).resolve().parent / "assets" / filename,
    ]
    for c in candidates:
        if c.is_file():
            return c
    return candidates[0]


def _get_local_ip() -> str:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()


def _copy_to_clipboard(text: str, root: tk.Tk | None = None) -> None:
    if root is not None:
        root.clipboard_clear()
        root.clipboard_append(text)
        root.update_idletasks()
        return
    if sys.platform == "win32":
        import subprocess

        subprocess.run(["clip"], input=text.encode("utf-8"), check=False)


class _OptionalZeroconf:
    def __init__(self, backend: MysticLightBackend, port: int) -> None:
        self._backend = backend
        self._port = port
        self._zc: Any = None
        self._info: Any = None

    def start(self) -> None:
        try:
            from zeroconf import ServiceInfo, Zeroconf  # type: ignore[import-not-found]
        except ImportError:
            return
        ip_str = _get_local_ip()
        service_type = "_msi-mystic-light._tcp.local."
        instance = f"{self._backend.hostname}.{service_type}"
        self._info = ServiceInfo(
            service_type,
            instance,
            addresses=[socket.inet_aton(ip_str)],
            port=self._port,
            properties={
                "version": BRIDGE_VERSION,
                "backend": self._backend.backend_name,
                "board_model": self._backend.board_model,
                "unique_id": self._backend.unique_id,
            },
            server=f"{self._backend.hostname}.local.",
        )
        self._zc = Zeroconf()
        self._zc.register_service(self._info)

    def stop(self) -> None:
        if self._zc is not None and self._info is not None:
            try:
                self._zc.unregister_service(self._info)
                self._zc.close()
            except Exception:
                pass
        self._zc = None
        self._info = None


class BridgeController:
    """Manages lifecycle of the HTTP server, hardware backend, and wake watcher.

    When disabled (MSI Center Only mode), the HTTP server, wake watcher, and
    hardware handles are completely stopped and released so MSI Center has
    exclusive control with zero interference.
    """

    def __init__(
        self,
        config: BridgeConfig,
        config_path: Path | None = None,
        on_status_change: Callable[[], None] | None = None,
        *,
        is_service: bool = False,
    ) -> None:
        self.config = config
        self.config_path = config_path
        self._on_status_change = on_status_change
        self._is_service = is_service
        self._lock = threading.RLock()
        self._startup_cancel = threading.Event()

        self.backend: MysticLightBackend | None = None
        self.server: MysticLightHTTPServer | None = None
        self._server_thread: threading.Thread | None = None
        self._wake_watcher: WindowsWakeWatcher | None = None
        self._zeroconf: _OptionalZeroconf | None = None
        self.last_error: str | None = None

        self.settings_manager: BaseSettingsManager = (
            InMemorySettingsManager()
            if config.backend == "mock"
            else WindowsMsiSettingsManager()
        )
        self.settings_manager.set_setting(
            "turn_off_on_screen_off", config.turn_off_on_screen_off
        )
        self.settings_manager.set_setting("restore_on_wake", config.restore_on_wake)
        self.settings_manager.set_setting("sync_ram_with_motherboard", config.sync_ram_with_motherboard)

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self.server is not None and self.backend is not None

    @property
    def status_summary(self) -> str:
        with self._lock:
            if not self.config.enabled:
                return "Disabled — MSI Center Mode"
            if self.is_running and self.backend is not None:
                return f"Running ({self.backend.backend_name} · :{self.config.port})"
            if self.last_error:
                return f"Error — {self.last_error[:60]}"
            return "Stopped"

    def _create_backend(self) -> MysticLightBackend:
        mode = self.config.backend.lower()
        if mode == "mock":
            b: MysticLightBackend = MockBackend()
            b.initialize()
            return b
        if mode == "hid":
            b = MsiHid800Backend(persist_flash=self.config.hid_persist_flash)
            b.initialize()
            return b
        if mode == "sdk":
            b = MsiSdkBackend(auto_download=True)
            b.initialize()
            return b
        if mode == "openrgb":
            b = OpenRgbBackend(
                host=self.config.openrgb_host,
                port=self.config.openrgb_port,
                only_msi=self.config.openrgb_only_msi,
            )
            b.initialize()
            return b
        if mode == "pawnio_ram":
            b = PawnIoRamBackend(
                brightness_scale_provider=lambda: self.config.ram_brightness_scale
            )
            b.initialize()
            return b

        # auto:
        # 1) Direct HID (0DB0:0076) for MSI 800-series motherboards (fast, zero-lag)
        # 2) Direct PawnIO ENE DDR5/DDR4 RAM (0x71/0x73) when PawnIO 2.x is installed
        # 3) Optional OpenRGB SDK (127.0.0.1:6742) if OpenRGB is running
        # 4) Official MSI SDK fallback for older non-800-series MSI boards
        errors: list[str] = []
        children: list[MysticLightBackend] = []
        hid_ok = False
        try:
            b = MsiHid800Backend(persist_flash=self.config.hid_persist_flash)
            b.initialize()
            children.append(b)
            hid_ok = True
        except Exception as err:  # noqa: BLE001
            errors.append(f"hid: {err}")

        if sys.platform == "win32":
            try:
                ram = PawnIoRamBackend(
                    brightness_scale_provider=lambda: self.config.ram_brightness_scale
                )
                ram.initialize()
                children.append(ram)
            except Exception as err:  # noqa: BLE001
                _LOGGER.info("PawnIO RAM backend skipped: %s", err)
                errors.append(f"pawnio_ram: {err}")

        # Quick non-intrusive probe for OpenRGB SDK Server
        try:
            orgb = OpenRgbBackend(
                host=self.config.openrgb_host,
                port=self.config.openrgb_port,
                only_msi=self.config.openrgb_only_msi,
                timeout=0.5,
            )
            orgb.initialize()
            children.append(orgb)
        except Exception as err:  # noqa: BLE001
            errors.append(f"openrgb: {err}")

        if not hid_ok and sys.platform == "win32":
            try:
                sdk = MsiSdkBackend(auto_download=True)
                sdk.initialize()
                children.append(sdk)
            except Exception as err:  # noqa: BLE001
                errors.append(f"sdk: {err}")

        if len(children) == 1:
            return children[0]
        if len(children) > 1:
            comp = CompositeBackend(
                children,
                sync_secondary_on_all_sync=lambda: self.settings_manager.get_bridge_flag(
                    "sync_ram_with_motherboard", True
                ),
            )
            comp.initialize()
            return comp

        raise BackendError("; ".join(errors))

    def _exposure_options(self) -> dict[str, Any]:
        return {
            "ha_exposure_mode": self.config.ha_exposure_mode,
            "hidden_zones": list(self.config.hidden_zones),
            "expose_speed_controls": self.config.expose_speed_controls,
            "expose_msi_settings": self.config.expose_msi_settings,
            "expose_diagnostics": self.config.expose_diagnostics,
            "all_sync_name": self.config.all_sync_name,
        }

    def sync_runtime_options(self) -> None:
        """Apply non-restart settings (HA entity exposure, log level) to live server."""
        with self._lock:
            lvl = getattr(logging, self.config.log_level.upper(), logging.INFO)
            logging.getLogger().setLevel(lvl)
            if self.server is not None:
                self.server.set_exposure_options(self._exposure_options())

    def start(self) -> bool:
        with self._lock:
            self.stop()
            self.last_error = None
            if not self.config.enabled:
                self._notify()
                return False

            lvl = getattr(logging, self.config.log_level.upper(), logging.INFO)
            logging.getLogger().setLevel(lvl)

            try:
                backend = self._create_backend()
                if backend.backend_name == "mock":
                    if not isinstance(self.settings_manager, InMemorySettingsManager):
                        self.settings_manager = InMemorySettingsManager()
                elif not isinstance(self.settings_manager, WindowsMsiSettingsManager):
                    self.settings_manager = WindowsMsiSettingsManager()
                self.settings_manager.set_setting(
                    "turn_off_on_screen_off", self.config.turn_off_on_screen_off
                )
                self.settings_manager.set_setting("restore_on_wake", self.config.restore_on_wake)
                self.settings_manager.set_setting(
                    "sync_ram_with_motherboard", self.config.sync_ram_with_motherboard
                )

                last_state_file = (
                    (self.config_path or default_config_path(for_service=self._is_service))
                    .with_name("last_state.json")
                )
                server = MysticLightHTTPServer(
                    (self.config.host, self.config.port),
                    backend=backend,
                    tokens=self.config.active_tokens(),
                    settings_manager=self.settings_manager,
                    exposure_options=self._exposure_options(),
                    last_state_path=last_state_file,
                )
            except Exception as err:  # noqa: BLE001
                self.last_error = str(err)
                _LOGGER.error("Failed to start bridge: %s", err)
                self._notify()
                return False

            self.backend = backend
            self.server = server
            self._startup_cancel.clear()
            self._server_thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.4},
                name="msi-bridge-http",
                daemon=True,
            )
            self._server_thread.start()

            if self.config.zeroconf:
                self._zeroconf = _OptionalZeroconf(backend, self.config.port)
                self._zeroconf.start()

            # In Windows Service mode, SCM delivers SERVICE_CONTROL_POWEREVENT natively.
            # In standalone tray mode, use a hidden user-session HWND for power broadcasts.
            if not self._is_service:
                self._wake_watcher = WindowsWakeWatcher(
                    on_resume=lambda: server.handle_system_resume(delay_seconds=0.0),
                    on_display_off=server.handle_display_off,
                    on_display_on=server.handle_display_on,
                    on_suspend=server.handle_system_suspend,
                )
                self._wake_watcher.start()

            self._apply_startup_lighting(backend, server)

            _LOGGER.info(
                "Bridge started (backend=%s, host=%s, port=%d, auth=%s, exposure=%s)",
                backend.backend_name,
                self.config.host,
                self.config.port,
                bool(self.config.active_tokens()),
                self.config.ha_exposure_mode,
            )
            self._notify()
            return True

    def _apply_startup_lighting(
        self, backend: MysticLightBackend, server: MysticLightHTTPServer
    ) -> None:
        """Apply startup lighting action and sync DDR5 RAM to match the motherboard.

        Also schedules delayed boot-settle checks (+5s and +15s) that abort if
        the user or Home Assistant sends any command, preventing MSI Center's
        late-starting LEDKeeper2 from leaving RAM mismatched after Windows boot.
        """
        action = (self.config.startup_action or "keep").lower()

        def _apply_once(is_settle: bool = False) -> None:
            try:
                if action == "off":
                    kw: dict[str, Any] = {"state": "off"}
                    backend.set_all(None, **kw)
                    if not is_settle:
                        server.record_all_command(None, kw)
                elif action == "color":
                    rgb_list = self.config.startup_color or [255, 110, 84]
                    rgb = (int(rgb_list[0]), int(rgb_list[1]), int(rgb_list[2]))
                    kw = {
                        "state": "on",
                        "rgb": rgb,
                        "style": "Steady",
                        "brightness_pct": float(self.config.startup_brightness_pct),
                    }
                    backend.set_all(None, **kw)
                    if not is_settle:
                        server.record_all_command(None, kw)
                elif action == "restore_last":
                    restored = server.apply_persisted_last_state()
                    if not restored and hasattr(backend, "sync_secondary_from_motherboard"):
                        backend.sync_secondary_from_motherboard()
                else:
                    # "keep": mirror current motherboard All Sync state onto DDR5 RAM
                    if hasattr(backend, "sync_secondary_from_motherboard"):
                        backend.sync_secondary_from_motherboard()
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Startup lighting pass (%s) failed: %s", action, err)

        _apply_once(is_settle=False)

        # Skip delayed boot-settle threads for the mock backend in unit tests
        if backend.backend_name == "mock":
            return

        initial_epoch = server.command_epoch
        cancel_ev = self._startup_cancel

        def _boot_settle() -> None:
            for delay in (5.0, 10.0):
                if cancel_ev.wait(delay):
                    return
                if self.server is not server or server.command_epoch != initial_epoch:
                    return
                _apply_once(is_settle=True)

        threading.Thread(target=_boot_settle, name="msi-startup-settle", daemon=True).start()

    def handle_display_off(self) -> None:
        srv = self.server
        if srv is not None:
            srv.handle_display_off()

    def handle_display_on(self) -> None:
        srv = self.server
        if srv is not None:
            srv.handle_display_on()

    def handle_system_suspend(self) -> None:
        srv = self.server
        if srv is not None:
            srv.handle_system_suspend()

    def handle_system_resume(self) -> None:
        srv = self.server
        if srv is not None:
            srv.handle_system_resume()

    def stop(self) -> None:
        with self._lock:
            self._startup_cancel.set()
            if self._wake_watcher is not None:
                self._wake_watcher.stop()
                self._wake_watcher = None
            if self._zeroconf is not None:
                self._zeroconf.stop()
                self._zeroconf = None
            if self.server is not None:
                try:
                    self.server.shutdown()
                    self.server.server_close()
                except Exception:
                    pass
                self.server = None
            if self._server_thread is not None:
                self._server_thread.join(timeout=3.0)
                self._server_thread = None
            if self.backend is not None:
                try:
                    self.backend.close()
                except Exception:
                    pass
                self.backend = None
            self._notify()

    def set_enabled(self, enabled: bool) -> bool:
        with self._lock:
            self.config.enabled = bool(enabled)
            save_config(self.config, self.config_path)
            if self.config.enabled:
                return self.start()
            self.stop()
            return True

    def sync_tokens(self) -> None:
        """Persist config and hot-update API keys on the live server."""
        with self._lock:
            save_config(self.config, self.config_path)
            if self.server is not None:
                self.server.set_tokens(self.config.active_tokens())

    def apply_config(self) -> bool:
        """Persist current config and start/stop bridge accordingly."""
        with self._lock:
            self.settings_manager.set_setting(
                "turn_off_on_screen_off", self.config.turn_off_on_screen_off
            )
            self.settings_manager.set_setting("restore_on_wake", self.config.restore_on_wake)
            self.settings_manager.set_setting(
                "sync_ram_with_motherboard", self.config.sync_ram_with_motherboard
            )
            save_config(self.config, self.config_path)
            if self.config.enabled:
                return self.start()
            self.stop()
            return True

    def get_raw_devices(self) -> list[dict[str, Any]]:
        with self._lock:
            if not self.backend:
                return []
            try:
                return [d.to_dict() for d in self.backend.get_devices()]
            except Exception:
                return []

    def get_device_summary(self) -> str:
        with self._lock:
            if not self.backend:
                return "N/A (bridge stopped)"
            try:
                devs = self.backend.get_devices()
                if devs:
                    return ", ".join(f"{d.name} ({len(d.leds)} zones)" for d in devs)
            except Exception:
                pass
            return self.backend.board_model

    @property
    def is_remote_service(self) -> bool:
        return False

    def quick_set_all(
        self,
        *,
        state: str = "on",
        rgb: tuple[int, int, int] | None = None,
        style: str | None = None,
    ) -> None:
        with self._lock:
            if not self.is_running or self.backend is None or self.server is None:
                return
            kwargs: dict[str, Any] = {"state": state}
            if rgb is not None:
                kwargs["rgb"] = rgb
            if style is not None:
                kwargs["style"] = style
            self.backend.set_all(None, **kwargs)
            self.server.record_all_command(None, kwargs)

    def _notify(self) -> None:
        if self._on_status_change is not None:
            try:
                self._on_status_change()
            except Exception:
                pass


class _RemoteSettingsProxy(BaseSettingsManager):
    """Proxies MSI Center & bridge setting reads/writes to the LocalSystem Windows Service."""

    def __init__(self, remote: RemoteServiceController) -> None:
        super().__init__()
        self._remote = remote

    def is_msi_center_available(self) -> bool:
        return bool(self._remote.last_status.get("msi_center_available", False))

    def is_msi_center_writable(self) -> bool:
        return bool(self._remote.last_status.get("msi_center_writable", False))

    def get_settings(self) -> list[dict[str, Any]]:
        self._remote.refresh_status()
        return list(self._remote.last_status.get("settings", []))

    def set_setting(self, key: str, value: bool, *, reload_service: bool = False) -> dict[str, Any]:
        resp = self._remote.client.set_setting(key, value, reload_service=reload_service)
        self._remote.refresh_status()
        return resp.get("setting", {})


class RemoteServiceController:
    """Tray UI controller delegating all operations to the LocalSystem Windows Service.

    Allows the non-admin tray app to manage API keys, enable/disable MSI Center
    mode, control Motherboard + DDR5 RAM, and toggle HKLM MSI Center settings
    without any UAC prompts.
    """

    def __init__(
        self,
        config: BridgeConfig,
        config_path: Path | None = None,
        on_status_change: Callable[[], None] | None = None,
    ) -> None:
        self.config = config
        self.config_path = config_path
        self._on_status_change = on_status_change
        self.client = ServiceControlClient(config.control_port, config.control_token)
        self.last_status: dict[str, Any] = {}
        self.last_error: str | None = None
        self.backend: Any = None
        self.settings_manager: BaseSettingsManager = _RemoteSettingsProxy(self)
        self.refresh_status()

    @property
    def is_remote_service(self) -> bool:
        return True

    def refresh_status(self) -> None:
        try:
            st = self.client.get_status()
            self.last_status = st
            self.last_error = st.get("last_error")
            if isinstance(st.get("config"), dict):
                self.config = BridgeConfig.from_dict(st["config"])
        except Exception as err:  # noqa: BLE001
            self.last_error = str(err)

    @property
    def is_running(self) -> bool:
        return bool(self.last_status.get("running", False))

    @property
    def status_summary(self) -> str:
        base = str(self.last_status.get("status_summary") or "Service Connected")
        return f"Service · {base}"

    def get_raw_devices(self) -> list[dict[str, Any]]:
        self.refresh_status()
        return list(self.last_status.get("devices") or [])

    def get_device_summary(self) -> str:
        devs = self.last_status.get("devices") or []
        if devs:
            return ", ".join(f"{d.get('name', d.get('id'))} ({d.get('led_count', 0)} zones)" for d in devs)
        return str(self.last_status.get("board_model") or "N/A (bridge stopped)")

    def start(self) -> bool:
        return self.set_enabled(True)

    def stop(self) -> None:
        # Exiting the tray UI leaves the background Windows Service running!
        return

    def set_enabled(self, enabled: bool) -> bool:
        try:
            st = self.client.set_enabled(enabled)
            self.last_status = st
            self.last_error = st.get("last_error")
            if isinstance(st.get("config"), dict):
                self.config = BridgeConfig.from_dict(st["config"])
            self._notify()
            return bool(st.get("running", False)) if enabled else True
        except Exception as err:  # noqa: BLE001
            self.last_error = str(err)
            self._notify()
            return False

    def sync_tokens(self) -> None:
        self.apply_config()

    def apply_config(self) -> bool:
        try:
            st = self.client.push_config(self.config)
            self.last_status = st
            self.last_error = st.get("last_error")
            if isinstance(st.get("config"), dict):
                self.config = BridgeConfig.from_dict(st["config"])
            self._notify()
            return bool(st.get("running", False)) if self.config.enabled else True
        except Exception as err:  # noqa: BLE001
            self.last_error = str(err)
            self._notify()
            return False

    def quick_set_all(
        self,
        *,
        state: str = "on",
        rgb: tuple[int, int, int] | None = None,
        style: str | None = None,
    ) -> None:
        try:
            self.client.quick_color(state=state, rgb=rgb, style=style)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Quick color via service failed: %s", err)

    def _notify(self) -> None:
        if self._on_status_change is not None:
            try:
                self._on_status_change()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Native Win32 System Tray (zero third-party GUI dependencies)
# ---------------------------------------------------------------------------

WM_DESTROY = 0x0002
WM_USER = 0x0400
WM_TRAY = WM_USER + 20
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_QUIT = 0x0012

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002

NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004
NIF_INFO = 0x00000010

NIIF_INFO = 0x00000001

MF_STRING = 0x00000000
MF_GRAYED = 0x00000001
MF_CHECKED = 0x00000008
MF_POPUP = 0x00000010
MF_SEPARATOR = 0x00000800

TPM_LEFTALIGN = 0x0000
TPM_BOTTOMALIGN = 0x0020
TPM_RETURNCMD = 0x0100
TPM_NONOTIFY = 0x0080

IMAGE_ICON = 1
LR_LOADFROMFILE = 0x00000010
LR_DEFAULTSIZE = 0x00000040
IDI_APPLICATION = 32512

CMD_TOGGLE_ENABLED = 1001
CMD_OPEN_SETTINGS = 1002
CMD_OPEN_DASHBOARD = 1003
CMD_COPY_API_KEY = 1004
CMD_TOGGLE_STARTUP = 1005
CMD_EXIT = 1006
CMD_COLOR_GREEN = 1101
CMD_COLOR_WHITE = 1102
CMD_COLOR_ORANGE = 1103
CMD_COLOR_RED = 1104
CMD_COLOR_BLUE = 1105
CMD_COLOR_OFF = 1106


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", _GUID),
        ("hBalloonIcon", wintypes.HICON),
    ]


class Win32TrayIcon:
    """Lightweight native Windows system tray icon running on a daemon thread."""

    def __init__(
        self,
        controller: BridgeController,
        on_open_settings: Callable[[], None],
        on_copy_key: Callable[[], None],
        on_toggle_startup: Callable[[], None],
        on_exit: Callable[[], None],
    ) -> None:
        self._controller = controller
        self._on_open_settings = on_open_settings
        self._on_copy_key = on_copy_key
        self._on_toggle_startup = on_toggle_startup
        self._on_exit = on_exit

        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._hwnd: int | None = None
        self._ready = threading.Event()
        self._icon_active: int | None = None
        self._icon_disabled: int | None = None
        self._stop = False

    def start(self) -> None:
        if sys.platform != "win32":
            return
        self._thread = threading.Thread(target=self._run, name="msi-win32-tray", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=3.0)

    def stop(self) -> None:
        self._stop = True
        if sys.platform != "win32":
            return
        if self._hwnd:
            try:
                self._remove_icon()
            except Exception:
                pass
        if self._thread_id:
            try:
                ctypes.windll.user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._thread:
            self._thread.join(timeout=3.0)

    def _load_icon(self, filename: str) -> int:
        user32 = ctypes.windll.user32
        user32.LoadImageW.argtypes = [
            wintypes.HINSTANCE,
            wintypes.LPCWSTR,
            wintypes.UINT,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        user32.LoadImageW.restype = wintypes.HANDLE
        path = _asset_path(filename)
        if path.is_file():
            hicon = user32.LoadImageW(None, str(path), IMAGE_ICON, 0, 0, LR_LOADFROMFILE | LR_DEFAULTSIZE)
            if hicon:
                return int(hicon)
        user32.LoadIconW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
        user32.LoadIconW.restype = wintypes.HICON
        return int(user32.LoadIconW(None, IDI_APPLICATION))

    def _current_icon(self) -> int:
        if self._controller.config.enabled and self._controller.is_running:
            return self._icon_active or self._icon_disabled or 0
        return self._icon_disabled or self._icon_active or 0

    def _make_nid(self, flags: int, tip: str | None = None, info: str | None = None, title: str | None = None) -> _NOTIFYICONDATAW:
        nid = _NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = 1
        nid.uFlags = flags
        nid.uCallbackMessage = WM_TRAY
        nid.hIcon = self._current_icon()
        if tip is not None:
            nid.szTip = tip[:127]
        if info is not None:
            nid.szInfo = info[:255]
            nid.szInfoTitle = (title or "MSI Mystic Light Bridge")[:63]
            nid.dwInfoFlags = NIIF_INFO
        return nid

    def update_icon(self) -> None:
        if sys.platform != "win32" or not self._hwnd:
            return
        shell32 = ctypes.windll.shell32
        shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(_NOTIFYICONDATAW)]
        shell32.Shell_NotifyIconW.restype = wintypes.BOOL
        tip = f"MSI Mystic Light Bridge — {self._controller.status_summary}"
        nid = self._make_nid(NIF_ICON | NIF_TIP, tip=tip)
        shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def show_balloon(self, title: str, message: str) -> None:
        if sys.platform != "win32" or not self._hwnd:
            return
        shell32 = ctypes.windll.shell32
        shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(_NOTIFYICONDATAW)]
        shell32.Shell_NotifyIconW.restype = wintypes.BOOL
        nid = self._make_nid(NIF_INFO, info=message, title=title)
        shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def _remove_icon(self) -> None:
        shell32 = ctypes.windll.shell32
        shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(_NOTIFYICONDATAW)]
        shell32.Shell_NotifyIconW.restype = wintypes.BOOL
        nid = self._make_nid(0)
        shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))

    def _show_context_menu(self) -> None:
        user32 = ctypes.windll.user32
        user32.CreatePopupMenu.restype = wintypes.HMENU
        user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
        user32.TrackPopupMenu.argtypes = [
            wintypes.HMENU,
            wintypes.UINT,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HWND,
            ctypes.c_void_p,
        ]
        user32.TrackPopupMenu.restype = wintypes.BOOL
        user32.DestroyMenu.argtypes = [wintypes.HMENU]
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]

        user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.PostMessageW.restype = wintypes.BOOL

        menu = user32.CreatePopupMenu()
        color_menu = user32.CreatePopupMenu()
        color_menu_attached = False
        try:
            user32.AppendMenuW(menu, MF_STRING | MF_GRAYED, 0, self._controller.status_summary)
            user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)

            en_flags = MF_STRING | (MF_CHECKED if self._controller.config.enabled else 0)
            user32.AppendMenuW(
                menu,
                en_flags,
                CMD_TOGGLE_ENABLED,
                "Enable Bridge (uncheck for MSI Center only)",
            )
            user32.AppendMenuW(menu, MF_STRING, CMD_OPEN_SETTINGS, "Settings & API Keys...")

            dash_flags = MF_STRING | (0 if self._controller.is_running else MF_GRAYED)
            user32.AppendMenuW(menu, dash_flags, CMD_OPEN_DASHBOARD, "Open Web Dashboard")
            user32.AppendMenuW(menu, MF_STRING, CMD_COPY_API_KEY, "Copy Primary API Key")

            if self._controller.is_running:
                user32.AppendMenuW(color_menu, MF_STRING, CMD_COLOR_GREEN, "Green")
                user32.AppendMenuW(color_menu, MF_STRING, CMD_COLOR_ORANGE, "Warm Orange")
                user32.AppendMenuW(color_menu, MF_STRING, CMD_COLOR_WHITE, "White")
                user32.AppendMenuW(color_menu, MF_STRING, CMD_COLOR_RED, "Red")
                user32.AppendMenuW(color_menu, MF_STRING, CMD_COLOR_BLUE, "Blue")
                user32.AppendMenuW(color_menu, MF_SEPARATOR, 0, None)
                user32.AppendMenuW(color_menu, MF_STRING, CMD_COLOR_OFF, "Turn Lights Off")
                user32.AppendMenuW(menu, MF_POPUP, int(color_menu), "Quick Colors")
                color_menu_attached = True

            user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            su_flags = MF_STRING | (MF_CHECKED if is_start_with_windows_enabled() else 0)
            user32.AppendMenuW(menu, su_flags, CMD_TOGGLE_STARTUP, "Start with Windows")
            user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(menu, MF_STRING, CMD_EXIT, "Exit")

            pt = wintypes.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            user32.SetForegroundWindow(self._hwnd)
            cmd = user32.TrackPopupMenu(
                menu,
                TPM_LEFTALIGN | TPM_BOTTOMALIGN | TPM_RETURNCMD | TPM_NONOTIFY,
                pt.x,
                pt.y,
                0,
                self._hwnd,
                None,
            )
            user32.PostMessageW(self._hwnd, 0, 0, 0)
            if cmd:
                self._handle_command(int(cmd))
        finally:
            if not color_menu_attached:
                user32.DestroyMenu(color_menu)
            user32.DestroyMenu(menu)

    def _handle_command(self, cmd: int) -> None:
        if cmd == CMD_TOGGLE_ENABLED:
            new_state = not self._controller.config.enabled
            ok = self._controller.set_enabled(new_state)
            self.update_icon()
            if not new_state:
                self.show_balloon(
                    "MSI Center Mode Active",
                    "Bridge disabled and hardware handle released. MSI Center has exclusive control.",
                )
            elif ok:
                self.show_balloon(
                    "Bridge Enabled",
                    f"Listening on port {self._controller.config.port} ({self._controller.backend.backend_name if self._controller.backend else ''}).",
                )
            else:
                self.show_balloon("Bridge Error", self._controller.last_error or "Could not start bridge.")
        elif cmd == CMD_OPEN_SETTINGS:
            self._on_open_settings()
        elif cmd == CMD_OPEN_DASHBOARD:
            webbrowser.open(f"http://127.0.0.1:{self._controller.config.port}/")
        elif cmd == CMD_COPY_API_KEY:
            self._on_copy_key()
        elif cmd == CMD_TOGGLE_STARTUP:
            self._on_toggle_startup()
        elif cmd == CMD_EXIT:
            self._on_exit()
        elif cmd == CMD_COLOR_GREEN:
            self._controller.quick_set_all(state="on", rgb=(0, 255, 0), style="Steady")
        elif cmd == CMD_COLOR_ORANGE:
            self._controller.quick_set_all(state="on", rgb=(255, 112, 57), style="Steady")
        elif cmd == CMD_COLOR_WHITE:
            self._controller.quick_set_all(state="on", rgb=(255, 255, 255), style="Steady")
        elif cmd == CMD_COLOR_RED:
            self._controller.quick_set_all(state="on", rgb=(255, 0, 0), style="Steady")
        elif cmd == CMD_COLOR_BLUE:
            self._controller.quick_set_all(state="on", rgb=(0, 128, 255), style="Steady")
        elif cmd == CMD_COLOR_OFF:
            self._controller.quick_set_all(state="off")

    def _run(self) -> None:
        try:
            self._run_impl()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Win32 tray thread crashed")
            self._ready.set()

    def _run_impl(self) -> None:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)

        kernel32.GetCurrentThreadId.argtypes = []
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD
        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE

        self._thread_id = int(kernel32.GetCurrentThreadId())
        self._icon_active = self._load_icon("icon_active.ico")
        self._icon_disabled = self._load_icon("icon_disabled.ico")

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
            wintypes.DWORD,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HWND,
            wintypes.HMENU,
            wintypes.HINSTANCE,
            wintypes.LPVOID,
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
        user32.PostQuitMessage.argtypes = [ctypes.c_int]
        user32.PostQuitMessage.restype = None
        user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
        user32.RegisterWindowMessageW.restype = wintypes.UINT
        shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(_NOTIFYICONDATAW)]
        shell32.Shell_NotifyIconW.restype = wintypes.BOOL

        wm_taskbar_created = int(user32.RegisterWindowMessageW("TaskbarCreated"))

        def _add_tray_icon() -> bool:
            tip = f"MSI Mystic Light Bridge — {self._controller.status_summary}"
            nid = self._make_nid(NIF_MESSAGE | NIF_ICON | NIF_TIP, tip=tip)
            ok = bool(shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)))
            if not ok:
                _LOGGER.error("Shell_NotifyIconW(NIM_ADD) failed (WinError %d)", ctypes.get_last_error())
            return ok

        @WNDPROC
        def wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            if msg == WM_TRAY:
                ev = lparam & 0xFFFF
                if ev == WM_RBUTTONUP:
                    self._show_context_menu()
                    return 0
                if ev == WM_LBUTTONDBLCLK:
                    self._on_open_settings()
                    return 0
            elif wm_taskbar_created and msg == wm_taskbar_created:
                _add_tray_icon()
                return 0
            elif msg == WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        self._wndproc_ref = wndproc
        hinst = kernel32.GetModuleHandleW(None)
        cls_name = f"MSIMysticLightTrayWnd_{self._thread_id}"
        wc = WNDCLASSW()
        wc.lpfnWndProc = wndproc
        wc.hInstance = hinst
        wc.lpszClassName = cls_name
        atom = user32.RegisterClassW(ctypes.byref(wc))
        if not atom:
            _LOGGER.error("RegisterClassW failed (WinError %d)", ctypes.get_last_error())
            self._ready.set()
            return

        self._hwnd = user32.CreateWindowExW(
            0, cls_name, "MSI Mystic Light Bridge", 0, 0, 0, 0, 0, None, None, hinst, None
        )
        if not self._hwnd:
            _LOGGER.error("CreateWindowExW failed (WinError %d)", ctypes.get_last_error())
            user32.UnregisterClassW(cls_name, hinst)
            self._ready.set()
            return

        ok_add = _add_tray_icon()
        _LOGGER.info(
            "Tray icon initialized (hwnd=0x%X, hicon=0x%X, added=%s)",
            self._hwnd,
            self._current_icon(),
            ok_add,
        )
        self._ready.set()

        msg = wintypes.MSG()
        try:
            while not self._stop:
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            try:
                self._remove_icon()
            except Exception:
                pass
            if self._hwnd:
                user32.DestroyWindow(self._hwnd)
            user32.UnregisterClassW(cls_name, hinst)


# ---------------------------------------------------------------------------
# Dark-Themed Tkinter Settings & API Keys Window
# ---------------------------------------------------------------------------


class SettingsWindow:
    """Interactive Settings, API Key Management, and MSI Center Toggles UI."""

    BG = "#12151e"
    CARD = "#1a1f2d"
    FG = "#eef1f7"
    MUTED = "#9aa3b2"
    ACCENT = "#ff2e4c"
    OK = "#2ecc71"

    def __init__(
        self,
        root: tk.Tk,
        controller: BridgeController,
        tray: Win32TrayIcon,
        on_restart_elevated: Callable[[], None],
    ) -> None:
        self._root = root
        self._controller = controller
        self._tray = tray
        self._on_restart_elevated = on_restart_elevated
        self._win: tk.Toplevel | None = None
        self._show_keys = False
        self._msi_vars: dict[str, tk.BooleanVar] = {}
        self._zone_vars: dict[str, tk.BooleanVar] = {}
        self._startup_rgb: list[int] = list(controller.config.startup_color or [255, 110, 84])

    def show(self) -> None:
        if self._win is not None and self._win.winfo_exists():
            self._win.deiconify()
            self._win.lift()
            self._win.focus_force()
            self._refresh_all()
            return

        win = tk.Toplevel(self._root)
        self._win = win
        win.title(f"MSI Mystic Light Bridge v{BRIDGE_VERSION}")
        win.geometry("740x620")
        win.minsize(680, 560)
        win.configure(bg=self.BG)
        ico = _asset_path("icon_active.ico")
        if ico.is_file():
            try:
                win.iconbitmap(str(ico))
            except Exception:
                pass
        win.protocol("WM_DELETE_WINDOW", win.withdraw)

        style = ttk.Style(win)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("TNotebook", background=self.BG, borderwidth=0)
        style.configure(
            "TNotebook.Tab",
            background=self.CARD,
            foreground=self.FG,
            padding=(12, 8),
            font=("Segoe UI", 9, "bold"),
        )
        style.map("TNotebook.Tab", background=[("selected", self.ACCENT)], foreground=[("selected", "#ffffff")])
        style.configure("Card.TFrame", background=self.CARD)
        style.configure("Bg.TFrame", background=self.BG)
        style.configure("TLabel", background=self.CARD, foreground=self.FG, font=("Segoe UI", 10))
        style.configure("Bold.TLabel", background=self.CARD, foreground=self.FG, font=("Segoe UI", 10, "bold"))
        style.configure("Muted.TLabel", background=self.CARD, foreground=self.MUTED, font=("Segoe UI", 9))
        style.configure("Header.TLabel", background=self.BG, foreground=self.FG, font=("Segoe UI", 13, "bold"))
        style.configure("TCheckbutton", background=self.CARD, foreground=self.FG, font=("Segoe UI", 10))
        style.map("TCheckbutton", background=[("active", self.CARD)])
        style.configure("TRadiobutton", background=self.CARD, foreground=self.FG, font=("Segoe UI", 10))
        style.map("TRadiobutton", background=[("active", self.CARD)])
        style.configure("TScale", background=self.CARD, troughcolor="#283044")
        style.configure("Accent.TButton", background=self.ACCENT, foreground="#ffffff", font=("Segoe UI", 9, "bold"), padding=(10, 6))
        style.map("Accent.TButton", background=[("active", "#e02440")])
        style.configure("TButton", background="#283044", foreground=self.FG, font=("Segoe UI", 9), padding=(10, 6))
        style.map("TButton", background=[("active", "#343f58")])
        style.configure(
            "Treeview",
            background="#141824",
            fieldbackground="#141824",
            foreground=self.FG,
            rowheight=26,
            font=("Consolas", 9),
        )
        style.configure("Treeview.Heading", background="#232a3c", foreground=self.FG, font=("Segoe UI", 9, "bold"))

        # Top status bar
        top = ttk.Frame(win, style="Bg.TFrame", padding=(16, 12, 16, 6))
        top.pack(fill="x")
        ttk.Label(top, text="MSI Mystic Light Bridge", style="Header.TLabel").pack(side="left")
        self._status_lbl = tk.Label(
            top, text="", bg=self.BG, fg=self.OK, font=("Segoe UI", 10, "bold")
        )
        self._status_lbl.pack(side="right")

        nb = ttk.Notebook(win)
        nb.pack(fill="both", expand=True, padx=14, pady=(6, 14))

        self._build_general_tab(nb)
        self._build_ha_tab(nb)
        self._build_lighting_tab(nb)
        self._build_api_keys_tab(nb)
        self._build_msi_center_tab(nb)
        self._refresh_all()

    def _build_general_tab(self, nb: ttk.Notebook) -> None:
        tab = ttk.Frame(nb, style="Card.TFrame", padding=16)
        nb.add(tab, text="General")

        cfg = self._controller.config
        self._var_enabled = tk.BooleanVar(value=cfg.enabled)
        self._var_host = tk.StringVar(value=cfg.host)
        self._var_port = tk.StringVar(value=str(cfg.port))
        self._var_backend = tk.StringVar(value=cfg.backend)
        self._var_flash = tk.BooleanVar(value=cfg.hid_persist_flash)
        self._var_zeroconf = tk.BooleanVar(value=cfg.zeroconf)
        self._var_startup = tk.BooleanVar(value=is_start_with_windows_enabled())
        self._var_log_level = tk.StringVar(value=cfg.log_level)

        # Master Bridge Enable / MSI Center Only Mode
        mode_box = tk.Frame(tab, bg="#141824", bd=1, relief="solid", padx=12, pady=10)
        mode_box.pack(fill="x", pady=(0, 12))
        tk.Checkbutton(
            mode_box,
            text="Enable Home Assistant Bridge (uncheck to disable & use MSI Center only)",
            variable=self._var_enabled,
            command=self._on_quick_toggle_enabled,
            bg="#141824",
            fg=self.FG,
            selectcolor="#232a3c",
            activebackground="#141824",
            activeforeground=self.FG,
            font=("Segoe UI", 10, "bold"),
        ).pack(anchor="w")
        tk.Label(
            mode_box,
            text="When disabled, the bridge stops its HTTP server, disables wake sync, and releases all HID/SDK handles so MSI Center has exclusive control.",
            bg="#141824",
            fg=self.MUTED,
            wraplength=640,
            justify="left",
            font=("Segoe UI", 9),
        ).pack(anchor="w", pady=(4, 0))

        # Connection Info Box
        info_box = tk.Frame(tab, bg="#141824", padx=12, pady=10)
        info_box.pack(fill="x", pady=(0, 12))
        self._ha_info_lbl = tk.Label(
            info_box,
            text="",
            bg="#141824",
            fg=self.FG,
            justify="left",
            font=("Consolas", 9),
        )
        self._ha_info_lbl.pack(side="left", anchor="w")
        ttk.Button(
            info_box,
            text="Open Web Dashboard",
            command=lambda: webbrowser.open(f"http://127.0.0.1:{self._controller.config.port}/"),
        ).pack(side="right")

        form = ttk.Frame(tab, style="Card.TFrame")
        form.pack(fill="x", pady=4)
        form.columnconfigure(1, weight=1)
        form.columnconfigure(3, weight=1)

        ttk.Label(form, text="Bind Address:").grid(row=0, column=0, sticky="w", pady=5, padx=(0, 8))
        ttk.Entry(form, textvariable=self._var_host, width=18).grid(row=0, column=1, sticky="w", pady=5, padx=(0, 18))

        ttk.Label(form, text="HTTP Port:").grid(row=0, column=2, sticky="w", pady=5, padx=(0, 8))
        ttk.Entry(form, textvariable=self._var_port, width=10).grid(row=0, column=3, sticky="w", pady=5)

        ttk.Label(form, text="Hardware Backend:").grid(row=1, column=0, sticky="w", pady=5, padx=(0, 8))
        ttk.Combobox(
            form,
            textvariable=self._var_backend,
            values=("auto", "hid", "pawnio_ram", "sdk", "openrgb", "mock"),
            state="readonly",
            width=15,
        ).grid(row=1, column=1, sticky="w", pady=5, padx=(0, 18))

        ttk.Label(form, text="Log Level:").grid(row=1, column=2, sticky="w", pady=5, padx=(0, 8))
        ttk.Combobox(
            form,
            textvariable=self._var_log_level,
            values=("INFO", "DEBUG", "WARNING"),
            state="readonly",
            width=10,
        ).grid(row=1, column=3, sticky="w", pady=5)

        ttk.Checkbutton(
            tab,
            text="Start tray app with Windows (current user login)",
            variable=self._var_startup,
        ).pack(anchor="w", pady=(10, 3))
        ttk.Checkbutton(
            tab,
            text="Advertise mDNS / Zeroconf for Home Assistant auto-discovery (if installed)",
            variable=self._var_zeroconf,
        ).pack(anchor="w", pady=3)
        ttk.Checkbutton(
            tab,
            text="Persist HID changes to motherboard NVRAM flash (off recommended to avoid flash wear)",
            variable=self._var_flash,
        ).pack(anchor="w", pady=3)

        btns = ttk.Frame(tab, style="Card.TFrame")
        btns.pack(fill="x", side="bottom", pady=(14, 0))
        ttk.Button(btns, text="Open Config / Logs Folder", command=self._open_data_folder).pack(side="left")
        ttk.Button(btns, text="Save & Apply", style="Accent.TButton", command=self._save_all_settings).pack(side="right")

    def _build_ha_tab(self, nb: ttk.Notebook) -> None:
        tab = ttk.Frame(nb, style="Card.TFrame", padding=16)
        nb.add(tab, text="Home Assistant")

        cfg = self._controller.config
        self._var_ha_mode = tk.StringVar(value=cfg.ha_exposure_mode)
        self._var_expose_speed = tk.BooleanVar(value=cfg.expose_speed_controls)
        self._var_expose_settings = tk.BooleanVar(value=cfg.expose_msi_settings)
        self._var_expose_diag = tk.BooleanVar(value=cfg.expose_diagnostics)
        self._var_all_sync_name = tk.StringVar(value=cfg.all_sync_name)

        ttk.Label(tab, text="Entities Presented to Home Assistant", style="Bold.TLabel").pack(anchor="w")
        ttk.Label(
            tab,
            text="Choose which lights appear in Home Assistant. RAM still stays synced automatically with All Sync when RAM Sync is enabled.",
            style="Muted.TLabel",
            wraplength=660,
        ).pack(anchor="w", pady=(2, 8))

        modes = [
            (
                "all_sync_only",
                "All Sync Only (Single Light) — exposes ONLY the single motherboard All Sync light",
            ),
            (
                "group_only",
                "Group Controls Only — exposes All Sync (motherboard) + All RAM (hides individual headers/sticks)",
            ),
            (
                "all",
                "All Devices & Zones — exposes every detected motherboard header and DDR5 RAM stick",
            ),
            (
                "custom",
                "Custom Selection — manually choose which zones to expose below",
            ),
        ]
        for val, label in modes:
            ttk.Radiobutton(
                tab,
                text=label,
                value=val,
                variable=self._var_ha_mode,
                command=self._on_ha_mode_changed,
            ).pack(anchor="w", pady=2)

        # Custom zone checklist container
        self._custom_zones_box = tk.Frame(tab, bg="#141824", bd=1, relief="solid", padx=10, pady=8)
        self._custom_zones_box.pack(fill="both", expand=True, pady=(8, 8))
        self._zones_canvas = tk.Canvas(self._custom_zones_box, bg="#141824", highlightthickness=0, height=96)
        self._zones_scroll = ttk.Scrollbar(self._custom_zones_box, orient="vertical", command=self._zones_canvas.yview)
        self._zones_inner = tk.Frame(self._zones_canvas, bg="#141824")
        self._zones_inner.bind(
            "<Configure>",
            lambda _e: self._zones_canvas.configure(scrollregion=self._zones_canvas.bbox("all")),
        )
        self._zones_canvas.create_window((0, 0), window=self._zones_inner, anchor="nw")
        self._zones_canvas.configure(yscrollcommand=self._zones_scroll.set)
        self._zones_canvas.pack(side="left", fill="both", expand=True)
        self._zones_scroll.pack(side="right", fill="y")

        # Extra HA entity toggles + custom name
        opts_row = ttk.Frame(tab, style="Card.TFrame")
        opts_row.pack(fill="x", pady=(4, 4))
        ttk.Checkbutton(
            opts_row,
            text="Expose Effect Speed sliders",
            variable=self._var_expose_speed,
        ).grid(row=0, column=0, sticky="w", padx=(0, 18), pady=2)
        ttk.Checkbutton(
            opts_row,
            text="Expose MSI Center & Bridge Settings switches",
            variable=self._var_expose_settings,
        ).grid(row=0, column=1, sticky="w", pady=2)
        ttk.Checkbutton(
            opts_row,
            text="Expose Diagnostic entities (Refresh button & Backend sensor)",
            variable=self._var_expose_diag,
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=2)

        name_row = ttk.Frame(tab, style="Card.TFrame")
        name_row.pack(fill="x", pady=(6, 4))
        ttk.Label(name_row, text="Custom 'All Sync' Light Name:").pack(side="left", padx=(0, 8))
        ttk.Entry(name_row, textvariable=self._var_all_sync_name, width=26).pack(side="left")
        ttk.Button(
            name_row,
            text="Single-Entity Preset",
            command=self._apply_single_entity_preset,
        ).pack(side="right")

        ttk.Label(
            tab,
            text="Tip: After changing exposure settings, reload the integration in Home Assistant (Settings → Devices & Services → MSI Mystic Light → ⋮ → Reload) to prune removed entities.",
            style="Muted.TLabel",
            wraplength=660,
        ).pack(anchor="w", pady=(4, 0))

        btns = ttk.Frame(tab, style="Card.TFrame")
        btns.pack(fill="x", side="bottom", pady=(10, 0))
        ttk.Button(btns, text="Save & Apply", style="Accent.TButton", command=self._save_all_settings).pack(side="right")

    def _build_lighting_tab(self, nb: ttk.Notebook) -> None:
        tab = ttk.Frame(nb, style="Card.TFrame", padding=16)
        nb.add(tab, text="Lighting")

        cfg = self._controller.config
        self._var_sync_ram = tk.BooleanVar(value=cfg.sync_ram_with_motherboard)
        self._var_screen_off = tk.BooleanVar(value=cfg.turn_off_on_screen_off)
        self._var_wake = tk.BooleanVar(value=cfg.restore_on_wake)
        self._var_shutdown_off = tk.BooleanVar(value=cfg.turn_off_on_shutdown)
        self._var_ram_scale = tk.IntVar(value=cfg.ram_brightness_scale)
        self._var_startup_action = tk.StringVar(value=cfg.startup_action)
        self._var_startup_bright = tk.IntVar(value=cfg.startup_brightness_pct)
        self._var_openrgb_host = tk.StringVar(value=cfg.openrgb_host)
        self._var_openrgb_port = tk.StringVar(value=str(cfg.openrgb_port))
        self._var_openrgb_only_msi = tk.BooleanVar(value=cfg.openrgb_only_msi)

        ttk.Label(tab, text="Sync & Power Behavior", style="Bold.TLabel").pack(anchor="w")
        ttk.Checkbutton(
            tab,
            text="Sync DDR5 RGB RAM with Motherboard All Sync automatically (including on startup)",
            variable=self._var_sync_ram,
        ).pack(anchor="w", pady=(6, 2))
        ttk.Checkbutton(
            tab,
            text="Turn off Motherboard + DDR5 RAM LEDs when monitor turns off (and restore on wake)",
            variable=self._var_screen_off,
        ).pack(anchor="w", pady=2)
        ttk.Checkbutton(
            tab,
            text="Re-apply last Home Assistant lighting state after PC wakes from sleep",
            variable=self._var_wake,
        ).pack(anchor="w", pady=2)
        ttk.Checkbutton(
            tab,
            text="Turn off all LEDs when Windows shuts down (volatile off via service)",
            variable=self._var_shutdown_off,
        ).pack(anchor="w", pady=2)

        # RAM Brightness Scale slider
        ram_row = ttk.Frame(tab, style="Card.TFrame")
        ram_row.pack(fill="x", pady=(8, 10))
        ttk.Label(ram_row, text="DDR5 RAM Brightness Scale:").pack(side="left", padx=(0, 8))
        self._ram_scale_lbl = ttk.Label(ram_row, text=f"{cfg.ram_brightness_scale}%", width=5)
        self._ram_scale_lbl.pack(side="right")
        ttk.Scale(
            ram_row,
            from_=10,
            to=100,
            variable=self._var_ram_scale,
            command=lambda v: self._ram_scale_lbl.configure(text=f"{round(float(v))}%"),
        ).pack(side="left", fill="x", expand=True, padx=(0, 8))

        # Startup lighting action
        ttk.Label(tab, text="On Bridge Startup", style="Bold.TLabel").pack(anchor="w", pady=(4, 4))
        st_row = ttk.Frame(tab, style="Card.TFrame")
        st_row.pack(fill="x", pady=2)
        ttk.Label(st_row, text="Action:").pack(side="left", padx=(0, 8))
        ttk.Combobox(
            st_row,
            textvariable=self._var_startup_action,
            values=("keep", "restore_last", "off", "color"),
            state="readonly",
            width=12,
        ).pack(side="left", padx=(0, 12))
        self._startup_swatch = tk.Label(st_row, text="   ", width=4, relief="solid", bd=1)
        self._startup_swatch.pack(side="left", padx=(0, 6))
        self._update_startup_swatch()
        ttk.Button(st_row, text="Pick Startup Color...", command=self._pick_startup_color).pack(side="left", padx=(0, 12))
        ttk.Label(st_row, text="Brightness %:").pack(side="left", padx=(0, 4))
        ttk.Spinbox(st_row, from_=10, to=100, increment=5, textvariable=self._var_startup_bright, width=5).pack(side="left")

        # Live Quick Control bar
        live_box = tk.Frame(tab, bg="#141824", padx=12, pady=10)
        live_box.pack(fill="x", pady=(12, 10))
        tk.Label(
            live_box,
            text="Live Hardware Control:",
            bg="#141824",
            fg=self.FG,
            font=("Segoe UI", 9, "bold"),
        ).pack(side="left", padx=(0, 10))
        ttk.Button(live_box, text="Pick Live Color...", style="Accent.TButton", command=self._pick_live_color).pack(side="left", padx=(0, 6))
        ttk.Button(live_box, text="Turn Lights Off", command=lambda: self._controller.quick_set_all(state="off")).pack(side="left")

        # Optional OpenRGB SDK settings
        ttk.Label(tab, text="OpenRGB SDK Server (Optional)", style="Bold.TLabel").pack(anchor="w", pady=(4, 4))
        orgb_row = ttk.Frame(tab, style="Card.TFrame")
        orgb_row.pack(fill="x", pady=2)
        ttk.Label(orgb_row, text="Host:").pack(side="left", padx=(0, 6))
        ttk.Entry(orgb_row, textvariable=self._var_openrgb_host, width=16).pack(side="left", padx=(0, 12))
        ttk.Label(orgb_row, text="Port:").pack(side="left", padx=(0, 6))
        ttk.Entry(orgb_row, textvariable=self._var_openrgb_port, width=8).pack(side="left", padx=(0, 14))
        ttk.Checkbutton(
            orgb_row,
            text="MSI devices only",
            variable=self._var_openrgb_only_msi,
        ).pack(side="left")

        btns = ttk.Frame(tab, style="Card.TFrame")
        btns.pack(fill="x", side="bottom", pady=(10, 0))
        ttk.Button(btns, text="Save & Apply", style="Accent.TButton", command=self._save_all_settings).pack(side="right")

    def _build_api_keys_tab(self, nb: ttk.Notebook) -> None:
        tab = ttk.Frame(nb, style="Card.TFrame", padding=16)
        nb.add(tab, text="API Keys")

        self._var_require_auth = tk.BooleanVar(value=self._controller.config.require_auth)
        ttk.Checkbutton(
            tab,
            text="Require API Key for all bridge API requests (recommended)",
            variable=self._var_require_auth,
            command=self._toggle_require_auth,
        ).pack(anchor="w", pady=(0, 10))

        cols = ("name", "key", "created")
        tree = ttk.Treeview(tab, columns=cols, show="headings", height=9, selectmode="browse")
        tree.heading("name", text="Label")
        tree.heading("key", text="API Key")
        tree.heading("created", text="Created")
        tree.column("name", width=150)
        tree.column("key", width=340)
        tree.column("created", width=150)
        tree.pack(fill="both", expand=True)
        self._keys_tree = tree

        bar = ttk.Frame(tab, style="Card.TFrame")
        bar.pack(fill="x", pady=(12, 0))
        ttk.Button(bar, text="+ New API Key", style="Accent.TButton", command=self._create_key).pack(side="left", padx=(0, 6))
        ttk.Button(bar, text="Copy Key", command=self._copy_selected_key).pack(side="left", padx=(0, 6))
        ttk.Button(bar, text="Rotate Key", command=self._rotate_selected_key).pack(side="left", padx=(0, 6))
        ttk.Button(bar, text="Revoke", command=self._revoke_selected_key).pack(side="left", padx=(0, 6))
        self._reveal_btn = ttk.Button(bar, text="Show Keys", command=self._toggle_reveal_keys)
        self._reveal_btn.pack(side="right")

        ttk.Label(
            tab,
            text="Paste any active API key into Home Assistant → MSI Mystic Light → API Token (sent as Authorization: Bearer <key>).",
            style="Muted.TLabel",
            wraplength=640,
        ).pack(anchor="w", pady=(10, 0))

    def _build_msi_center_tab(self, nb: ttk.Notebook) -> None:
        tab = ttk.Frame(nb, style="Card.TFrame", padding=16)
        nb.add(tab, text="MSI Center")

        self._msi_banner = tk.Frame(tab, bg="#141824", padx=12, pady=10)
        self._msi_banner.pack(fill="x", pady=(0, 12))
        self._msi_banner_lbl = tk.Label(
            self._msi_banner,
            text="",
            bg="#141824",
            fg=self.MUTED,
            justify="left",
            wraplength=480,
            font=("Segoe UI", 9),
        )
        self._msi_banner_lbl.pack(side="left", anchor="w")
        self._elevate_btn = ttk.Button(
            self._msi_banner,
            text="Restart as Admin",
            style="Accent.TButton",
            command=self._on_restart_elevated,
        )

        self._msi_list_frame = ttk.Frame(tab, style="Card.TFrame")
        self._msi_list_frame.pack(fill="both", expand=True)

        bottom = ttk.Frame(tab, style="Card.TFrame")
        bottom.pack(fill="x", pady=(10, 0))
        ttk.Button(bottom, text="Refresh MSI Center Settings", command=self._refresh_msi_tab).pack(side="right")

    def _update_startup_swatch(self) -> None:
        r, g, b = (int(self._startup_rgb[0]), int(self._startup_rgb[1]), int(self._startup_rgb[2]))
        hex_col = f"#{r:02x}{g:02x}{b:02x}"
        self._startup_swatch.configure(bg=hex_col)

    def _pick_startup_color(self) -> None:
        r, g, b = self._startup_rgb
        picked = colorchooser.askcolor(color=f"#{r:02x}{g:02x}{b:02x}", title="Choose Startup Color", parent=self._win)
        if picked and picked[0]:
            self._startup_rgb = [round(picked[0][0]), round(picked[0][1]), round(picked[0][2])]
            self._update_startup_swatch()
            self._var_startup_action.set("color")

    def _pick_live_color(self) -> None:
        picked = colorchooser.askcolor(title="Apply Live Color to All LEDs", parent=self._win)
        if picked and picked[0]:
            rgb = (round(picked[0][0]), round(picked[0][1]), round(picked[0][2]))
            self._controller.quick_set_all(state="on", rgb=rgb, style="Steady")

    def _apply_single_entity_preset(self) -> None:
        """One-click preset: expose ONLY the single All Sync light to Home Assistant."""
        self._var_ha_mode.set("all_sync_only")
        self._var_expose_speed.set(False)
        self._var_expose_settings.set(False)
        self._var_expose_diag.set(False)
        self._on_ha_mode_changed()

    def _open_data_folder(self) -> None:
        folder = (
            self._controller.config_path.parent
            if self._controller.config_path
            else default_config_path().parent
        )
        try:
            folder.mkdir(parents=True, exist_ok=True)
            if sys.platform == "win32":
                os.startfile(str(folder))  # type: ignore[attr-defined]
        except Exception as err:  # noqa: BLE001
            messagebox.showerror("Open Folder", str(err), parent=self._win)

    def _on_ha_mode_changed(self) -> None:
        is_custom = self._var_ha_mode.get() == "custom"
        state = "normal" if is_custom else "disabled"
        for child in self._zones_inner.winfo_children():
            if isinstance(child, tk.Checkbutton):
                child.configure(state=state)

    def _refresh_custom_zones(self) -> None:
        for child in self._zones_inner.winfo_children():
            child.destroy()
        self._zone_vars.clear()

        hidden = set(self._controller.config.hidden_zones or [])
        devices = self._controller.get_raw_devices()
        if not devices:
            tk.Label(
                self._zones_inner,
                text="Start the bridge to list detected motherboard & RAM zones.",
                bg="#141824",
                fg=self.MUTED,
                font=("Segoe UI", 9),
            ).pack(anchor="w", padx=4, pady=4)
            return

        is_custom = self._var_ha_mode.get() == "custom"
        cb_state = "normal" if is_custom else "disabled"
        for dev in devices:
            dev_id = str(dev.get("id") or "")
            dev_name = str(dev.get("name") or dev_id)
            for led in dev.get("leds") or []:
                idx = int(led.get("index", 0))
                zkey = f"{dev_id}:{idx}"
                var = tk.BooleanVar(value=(zkey not in hidden))
                self._zone_vars[zkey] = var
                tk.Checkbutton(
                    self._zones_inner,
                    text=f"{dev_name} — {led.get('name', f'LED {idx}')}  [{zkey}]",
                    variable=var,
                    state=cb_state,
                    bg="#141824",
                    fg=self.FG,
                    disabledforeground="#667085",
                    selectcolor="#232a3c",
                    activebackground="#141824",
                    activeforeground=self.FG,
                    font=("Segoe UI", 9),
                ).pack(anchor="w", pady=1)

    def _refresh_all(self) -> None:
        if self._win is None or not self._win.winfo_exists():
            return
        cfg = self._controller.config
        self._var_enabled.set(cfg.enabled)
        self._var_require_auth.set(cfg.require_auth)
        self._var_startup.set(is_start_with_windows_enabled())
        self._var_ha_mode.set(cfg.ha_exposure_mode)
        self._var_expose_speed.set(cfg.expose_speed_controls)
        self._var_expose_settings.set(cfg.expose_msi_settings)
        self._var_expose_diag.set(cfg.expose_diagnostics)
        self._var_all_sync_name.set(cfg.all_sync_name)
        self._var_sync_ram.set(cfg.sync_ram_with_motherboard)
        self._var_screen_off.set(cfg.turn_off_on_screen_off)
        self._var_wake.set(cfg.restore_on_wake)
        self._var_shutdown_off.set(cfg.turn_off_on_shutdown)
        self._var_ram_scale.set(cfg.ram_brightness_scale)
        self._ram_scale_lbl.configure(text=f"{cfg.ram_brightness_scale}%")
        self._var_startup_action.set(cfg.startup_action)
        self._var_startup_bright.set(cfg.startup_brightness_pct)
        self._startup_rgb = list(cfg.startup_color or [255, 110, 84])
        self._update_startup_swatch()
        self._var_openrgb_host.set(cfg.openrgb_host)
        self._var_openrgb_port.set(str(cfg.openrgb_port))
        self._var_openrgb_only_msi.set(cfg.openrgb_only_msi)
        self._var_log_level.set(cfg.log_level)

        summary = self._controller.status_summary
        color = self.OK if self._controller.is_running else (self.MUTED if not cfg.enabled else self.ACCENT)
        self._status_lbl.configure(text=summary, fg=color)

        ip = _get_local_ip()
        mode_tag = "Windows Service (LocalSystem · No Admin Needed)" if self._controller.is_remote_service else "Standalone User App"
        devices_text = self._controller.get_device_summary()
        exposure_tag = {
            "all_sync_only": "All Sync Only (Single Light)",
            "group_only": "Group Controls Only",
            "custom": "Custom Zone Selection",
        }.get(cfg.ha_exposure_mode, "All Devices & Zones")
        self._ha_info_lbl.configure(
            text=f"Home Assistant Host: {ip}   Port: {cfg.port}\nMode: {mode_tag}\nHA Entities: {exposure_tag}\nDevices: {devices_text}"
        )

        self._refresh_custom_zones()
        self._refresh_keys_tree()
        self._refresh_msi_tab()

    def _refresh_keys_tree(self) -> None:
        self._keys_tree.delete(*self._keys_tree.get_children())
        for entry in self._controller.config.api_keys:
            display_key = entry.key if self._show_keys else f"{entry.key[:8]}••••••••••••{entry.key[-4:]}"
            self._keys_tree.insert("", "end", iid=entry.id, values=(entry.name, display_key, entry.created_at))

    def _refresh_msi_tab(self) -> None:
        for child in self._msi_list_frame.winfo_children():
            child.destroy()
        self._msi_vars.clear()

        mgr = self._controller.settings_manager
        writable = mgr.is_msi_center_writable()
        if not mgr.is_msi_center_available():
            self._msi_banner_lbl.configure(
                text="MSI Center Mystic Light registry settings were not found on this PC."
            )
            self._elevate_btn.pack_forget()
        elif writable:
            self._msi_banner_lbl.configure(
                text="Running elevated — changes apply directly to MSI Center's built-in Mystic Light registry settings."
            )
            self._elevate_btn.pack_forget()
        else:
            self._msi_banner_lbl.configure(
                text="Viewing MSI Center settings (read-only). Restart as Administrator to toggle HKLM MSI Center settings."
            )
            self._elevate_btn.pack(side="right")

        for item in mgr.get_settings():
            if item.get("source") != "msi_center":
                continue
            key = item["key"]
            var = tk.BooleanVar(value=bool(item["value"]))
            self._msi_vars[key] = var
            row = ttk.Frame(self._msi_list_frame, style="Card.TFrame")
            row.pack(fill="x", pady=4)
            cb = ttk.Checkbutton(
                row,
                text=f"{item['name']}  ({item['raw_value']})",
                variable=var,
                command=lambda k=key, v=var: self._on_toggle_msi_setting(k, v),
            )
            if not item.get("writable"):
                cb.state(["disabled"])
            cb.pack(anchor="w")
            ttk.Label(row, text=item["description"], style="Muted.TLabel", wraplength=640).pack(
                anchor="w", padx=(24, 0)
            )

    def _on_toggle_msi_setting(self, key: str, var: tk.BooleanVar) -> None:
        try:
            self._controller.settings_manager.set_setting(key, bool(var.get()))
            self._refresh_msi_tab()
        except SettingsPermissionError as err:
            messagebox.showwarning("Administrator Required", str(err), parent=self._win)
            self._refresh_msi_tab()
        except Exception as err:  # noqa: BLE001
            messagebox.showerror("Error", str(err), parent=self._win)
            self._refresh_msi_tab()

    def _on_quick_toggle_enabled(self) -> None:
        enabled = bool(self._var_enabled.get())
        self._controller.set_enabled(enabled)
        self._tray.update_icon()
        self._refresh_all()

    def _save_all_settings(self) -> None:
        try:
            port = int(self._var_port.get().strip())
            if not (1 <= port <= 65535):
                raise ValueError("HTTP port must be between 1 and 65535")
            orgb_port = int(self._var_openrgb_port.get().strip())
            if not (1 <= orgb_port <= 65535):
                raise ValueError("OpenRGB port must be between 1 and 65535")
        except ValueError as err:
            messagebox.showerror("Invalid Port", str(err), parent=self._win)
            return

        cfg = self._controller.config
        prev_mode = cfg.ha_exposure_mode
        prev_speed = cfg.expose_speed_controls
        prev_settings = cfg.expose_msi_settings
        prev_diag = cfg.expose_diagnostics
        prev_hidden = list(cfg.hidden_zones)

        cfg.enabled = bool(self._var_enabled.get())
        cfg.host = self._var_host.get().strip() or "0.0.0.0"
        cfg.port = port
        cfg.backend = self._var_backend.get().strip() or "auto"
        cfg.restore_on_wake = bool(self._var_wake.get())
        cfg.turn_off_on_screen_off = bool(self._var_screen_off.get())
        cfg.sync_ram_with_motherboard = bool(self._var_sync_ram.get())
        cfg.turn_off_on_shutdown = bool(self._var_shutdown_off.get())
        cfg.ram_brightness_scale = max(10, min(100, int(round(float(self._var_ram_scale.get())))))
        cfg.startup_action = self._var_startup_action.get().strip().lower() or "keep"
        cfg.startup_color = list(self._startup_rgb)
        cfg.startup_brightness_pct = max(10, min(100, int(self._var_startup_bright.get())))
        cfg.hid_persist_flash = bool(self._var_flash.get())
        cfg.zeroconf = bool(self._var_zeroconf.get())
        cfg.start_with_windows = bool(self._var_startup.get())
        cfg.openrgb_host = self._var_openrgb_host.get().strip() or "127.0.0.1"
        cfg.openrgb_port = orgb_port
        cfg.openrgb_only_msi = bool(self._var_openrgb_only_msi.get())
        cfg.log_level = self._var_log_level.get().strip().upper() or "INFO"

        cfg.ha_exposure_mode = self._var_ha_mode.get().strip().lower() or "all"
        cfg.expose_speed_controls = bool(self._var_expose_speed.get())
        cfg.expose_msi_settings = bool(self._var_expose_settings.get())
        cfg.expose_diagnostics = bool(self._var_expose_diag.get())
        cfg.all_sync_name = self._var_all_sync_name.get().strip() or "All Sync"
        if self._zone_vars:
            cfg.hidden_zones = sorted(zkey for zkey, var in self._zone_vars.items() if not var.get())

        try:
            set_start_with_windows(cfg.start_with_windows)
        except Exception as err:  # noqa: BLE001
            messagebox.showwarning("Startup Entry", f"Could not update Start with Windows: {err}", parent=self._win)

        ok = self._controller.apply_config()
        if cfg.enabled and not ok:
            messagebox.showerror(
                "Bridge Start Failed",
                self._controller.last_error or "Unable to start bridge.",
                parent=self._win,
            )
        else:
            exposure_changed = (
                cfg.ha_exposure_mode != prev_mode
                or cfg.expose_speed_controls != prev_speed
                or cfg.expose_msi_settings != prev_settings
                or cfg.expose_diagnostics != prev_diag
                or cfg.hidden_zones != prev_hidden
            )
            if exposure_changed:
                self._tray.show_balloon(
                    "Home Assistant Entities Updated",
                    "Settings saved! Reload MSI Mystic Light in Home Assistant to update entities.",
                )
            else:
                self._tray.show_balloon("Settings Saved", "Bridge configuration applied.")
        self._tray.update_icon()
        self._refresh_all()

    def _toggle_require_auth(self) -> None:
        cfg = self._controller.config
        cfg.require_auth = bool(self._var_require_auth.get())
        if cfg.require_auth and not cfg.api_keys:
            cfg.add_api_key("Home Assistant")
        self._controller.sync_tokens()
        self._refresh_keys_tree()

    def _create_key(self) -> None:
        name = simpledialog.askstring(
            "New API Key",
            "Enter a label for this API key (e.g. Home Assistant, Phone):",
            initialvalue="Home Assistant",
            parent=self._win,
        )
        if not name:
            return
        entry = self._controller.config.add_api_key(name)
        self._controller.sync_tokens()
        self._refresh_keys_tree()
        self._keys_tree.selection_set(entry.id)
        _copy_to_clipboard(entry.key, self._root)
        messagebox.showinfo(
            "API Key Created",
            f"Created key '{entry.name}' and copied it to your clipboard:\n\n{entry.key}",
            parent=self._win,
        )

    def _selected_key_id(self) -> str | None:
        sel = self._keys_tree.selection()
        return str(sel[0]) if sel else None

    def _copy_selected_key(self) -> None:
        key_id = self._selected_key_id()
        if not key_id:
            key = self._controller.config.primary_api_key()
        else:
            entry = next((k for k in self._controller.config.api_keys if k.id == key_id), None)
            key = entry.key if entry else None
        if not key:
            messagebox.showinfo("No API Key", "Create an API key first.", parent=self._win)
            return
        _copy_to_clipboard(key, self._root)
        self._tray.show_balloon("API Key Copied", "Copied API key to clipboard.")

    def _rotate_selected_key(self) -> None:
        key_id = self._selected_key_id()
        if not key_id:
            messagebox.showinfo("Select Key", "Select an API key to rotate.", parent=self._win)
            return
        if not messagebox.askyesno(
            "Rotate API Key",
            "Generate a new secret for this key? Existing clients using the old key will need to be updated.",
            parent=self._win,
        ):
            return
        entry = self._controller.config.rotate_api_key(key_id)
        if entry:
            self._controller.sync_tokens()
            self._refresh_keys_tree()
            _copy_to_clipboard(entry.key, self._root)
            messagebox.showinfo(
                "API Key Rotated",
                f"New key for '{entry.name}' copied to clipboard:\n\n{entry.key}",
                parent=self._win,
            )

    def _revoke_selected_key(self) -> None:
        key_id = self._selected_key_id()
        if not key_id:
            messagebox.showinfo("Select Key", "Select an API key to revoke.", parent=self._win)
            return
        if self._controller.config.require_auth and len(self._controller.config.api_keys) <= 1:
            messagebox.showwarning(
                "Last Active Key",
                "Cannot revoke the last API key while authentication is required. Create another key or disable authentication first.",
                parent=self._win,
            )
            return
        if not messagebox.askyesno("Revoke API Key", "Revoke the selected API key?", parent=self._win):
            return
        self._controller.config.revoke_api_key(key_id)
        self._controller.sync_tokens()
        self._refresh_keys_tree()

    def _toggle_reveal_keys(self) -> None:
        self._show_keys = not self._show_keys
        self._reveal_btn.configure(text="Hide Keys" if self._show_keys else "Show Keys")
        self._refresh_keys_tree()


def _acquire_single_instance_mutex() -> Any:
    """Ensure only one tray instance runs per Windows user session."""
    if sys.platform != "win32":
        return None
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    handle = kernel32.CreateMutexW(None, False, "Local\\MSIMysticLightHABridgeTrayMutex")
    ERROR_ALREADY_EXISTS = 183
    if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
        return False
    return handle


def _restart_elevated(open_settings: bool = True) -> None:
    """Re-launch the tray app with a standard Windows UAC elevation prompt."""
    if sys.platform != "win32":
        return
    if getattr(sys, "frozen", False):
        exe = sys.executable
        params = "--open-settings" if open_settings else ""
    else:
        exe = sys.executable
        script = str(Path(__file__).resolve())
        params = f'"{script}"' + (" --open-settings" if open_settings else "")
    ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, None, 1)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MSI Mystic Light Bridge System Tray & Service")
    parser.add_argument("--config", type=Path, default=None, help="Path to config.json")
    parser.add_argument("--service", action="store_true", help="Run as a native Windows Service (invoked by SCM)")
    parser.add_argument("--open-settings", action="store_true", help="Open settings window on startup")
    parser.add_argument("--self-test", action="store_true", help="Verify initialization and exit cleanly")
    args = parser.parse_args(argv)

    cfg_path = args.config or default_config_path(for_service=args.service)
    log_dir = cfg_path.parent if args.service else user_config_path().parent
    log_file = "service.log" if args.service else "bridge.log"
    log_handlers: list[logging.Handler] = []
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        log_handlers.append(logging.FileHandler(log_dir / log_file, encoding="utf-8"))
    except OSError:
        pass
    if sys.stderr is not None:
        log_handlers.append(logging.StreamHandler(sys.stderr))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=log_handlers or None,
    )

    if args.service:
        return run_windows_service(
            controller_factory=lambda cfg, path: BridgeController(
                config=cfg, config_path=path, is_service=True
            ),
            config_path=args.config or service_config_path(),
        )

    if args.self_test:
        cfg = load_config(args.config)
        print(
            f"MSI Mystic Light Bridge v{BRIDGE_VERSION} self-test OK "
            f"(enabled={cfg.enabled}, port={cfg.port}, keys={len(cfg.api_keys)}, admin={is_windows_admin()})"
        )
        return 0

    mutex = _acquire_single_instance_mutex()
    if mutex is False:
        root_tmp = tk.Tk()
        root_tmp.withdraw()
        messagebox.showinfo(
            "MSI Mystic Light Bridge",
            "MSI Mystic Light Bridge is already running in your system tray.",
        )
        root_tmp.destroy()
        return 0

    config = load_config(args.config)
    root = tk.Tk()
    root.withdraw()

    tray_ref: list[Win32TrayIcon] = []
    settings_ref: list[SettingsWindow] = []

    def on_status_change() -> None:
        if tray_ref:
            tray_ref[0].update_icon()
        if settings_ref:
            root.after(0, settings_ref[0]._refresh_all)

    # Prefer connecting to the LocalSystem Windows Service if it is running!
    service_client = ServiceControlClient(config.control_port, config.control_token)
    if service_client.ping():
        _LOGGER.info("Detected running Windows Service on 127.0.0.1:%d; attaching Tray UI", config.control_port)
        controller: Any = RemoteServiceController(
            config=config,
            config_path=cfg_path,
            on_status_change=on_status_change,
        )
    else:
        controller = BridgeController(
            config=config,
            config_path=args.config,
            on_status_change=on_status_change,
        )

    def open_settings() -> None:
        root.after(0, settings_ref[0].show)

    def copy_primary_key() -> None:
        def _do() -> None:
            key = controller.config.primary_api_key()
            if key:
                _copy_to_clipboard(key, root)
                tray_ref[0].show_balloon("API Key Copied", "Copied primary API key to clipboard.")
            else:
                tray_ref[0].show_balloon("No API Key", "Open Settings to create an API key.")

        root.after(0, _do)

    def toggle_startup() -> None:
        def _do() -> None:
            new_val = not is_start_with_windows_enabled()
            set_start_with_windows(new_val)
            controller.config.start_with_windows = new_val
            save_config(controller.config, controller.config_path)
            tray_ref[0].show_balloon(
                "Start with Windows",
                "Enabled auto-start on Windows login." if new_val else "Disabled auto-start.",
            )
            settings_ref[0]._refresh_all()

        root.after(0, _do)

    def shutdown_and_exit() -> None:
        def _do() -> None:
            controller.stop()
            if tray_ref:
                tray_ref[0].stop()
            root.quit()

        root.after(0, _do)

    def restart_as_admin() -> None:
        controller.stop()
        if tray_ref:
            tray_ref[0].stop()
        if mutex:
            try:
                ctypes.windll.kernel32.CloseHandle(mutex)
            except Exception:
                pass
        _restart_elevated(open_settings=True)
        root.quit()

    tray = Win32TrayIcon(
        controller=controller,
        on_open_settings=open_settings,
        on_copy_key=copy_primary_key,
        on_toggle_startup=toggle_startup,
        on_exit=shutdown_and_exit,
    )
    tray_ref.append(tray)
    settings_win = SettingsWindow(
        root=root,
        controller=controller,
        tray=tray,
        on_restart_elevated=restart_as_admin,
    )
    settings_ref.append(settings_win)

    if not controller.is_remote_service and config.enabled:
        controller.start()

    tray.start()
    tray.update_icon()

    if args.open_settings or not config.api_keys:
        root.after(150, settings_win.show)
    else:
        tray.show_balloon(
            "MSI Mystic Light Bridge",
            f"{controller.status_summary}. Right-click the tray icon for Settings & API Keys.",
        )

    try:
        root.mainloop()
    finally:
        controller.stop()
        tray.stop()
        if mutex:
            try:
                ctypes.windll.kernel32.CloseHandle(mutex)
            except Exception:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
